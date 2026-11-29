#!/usr/bin/env python3
"""
scb_lon.py – lägger till jämförelselön från SCB i varje annons i latest.json.

Körs EFTER skriptet som skriver latest.json, t.ex. i GitHub Actions:
    python scb_lon.py latest.json

För varje annons:
  1. Yrkeskod (SSYK 2012, 4 siffror) tas från annonsens fält occupation_group
     om det finns, annars från JobTech JobSearch /ad/<id>.
  2. Sektor gissas från arbetsgivarens namn (kommun/region/stat/privat).
  3. Månadslön (median, 10:e och 90:e percentil, medel) hämtas från SCB:s
     lönestrukturstatistik (tabell AM0110A, lön per yrke och sektor).
Resultatet skrivs som fältet "scb_salary" i annonsen, t.ex.
  {"ssyk": "3412", "occupation": "Behandlingsassistenter och socialpedagoger",
   "sector": "kommunal", "sector_label": "kommunal sektor", "year": "2024",
   "median": 35000, "p10": 31600, "p90": 40300, "mean": 35600,
   "source": "SCB AM0110A"}
eller {"ssyk": "...", "error": "..."} om något saknas.

Skriptet får ALDRIG förstöra latest.json: alla fel fångas, och filen skrivs
bara om den fortfarande går att läsa som JSON. Svar cachas i scb_cache.json
(yrkeskod per annons i 30 dagar, löner per yrke+sektor i 30 dagar).
Bara standardbiblioteket används.
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

UA = {"User-Agent": "jobbflode-scb-lon/1.0", "Accept": "application/json"}
JOBTECH_AD = "https://jobsearch.api.jobtechdev.se/ad/{id}"
SCB_V2 = "https://statistikdatabasen.scb.se/api/v2"
SCB_V1_TABLE = ("https://api.scb.se/OV0104/v1/doris/sv/ssd/AM/AM0110/AM0110A/"
                "LoneSpridSektYrk4AN")
CACHE_FILE = "scb_cache.json"
CACHE_DAYS = 30
DEBUG = os.environ.get("SCB_DEBUG") == "1"


def log(*a):
    print("[scb_lon]", *a, file=sys.stderr)


def http_json(url, data=None, timeout=30):
    body = json.dumps(data).encode() if data is not None else None
    headers = dict(UA)
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8-sig")
    return json.loads(raw)


# ---------------------------------------------------------------- cache
def load_cache():
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            c = json.load(f)
    except Exception:
        c = {}
    c.setdefault("ssyk", {})
    c.setdefault("salary", {})
    c.setdefault("table", {})
    now = time.time()
    for k in ("ssyk", "salary"):
        c[k] = {key: v for key, v in c[k].items()
                if now - v.get("t", 0) < CACHE_DAYS * 86400}
    return c


def save_cache(c):
    tmp = CACHE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CACHE_FILE)


# ---------------------------------------------------------------- SSYK
def ssyk_from_obj(og):
    """occupation_group från JobTech: legacy_ams_taxonomy_id = SSYK 2012 (4 siffror)."""
    if not isinstance(og, dict):
        return None, None
    code = str(og.get("legacy_ams_taxonomy_id") or og.get("ssyk") or "").strip()
    if re.fullmatch(r"\d{4}", code):
        return code, og.get("label")
    return None, og.get("label")


def get_ssyk(ad, cache):
    ad_id = str(ad.get("id"))
    code, label = ssyk_from_obj(ad.get("occupation_group"))
    if code:
        return code, label
    if ad.get("ssyk") and re.fullmatch(r"\d{4}", str(ad["ssyk"])):
        return str(ad["ssyk"]), ad.get("occupation_group_label")
    hit = cache["ssyk"].get(ad_id)
    if hit:
        return hit.get("code"), hit.get("label")
    try:
        full = http_json(JOBTECH_AD.format(id=urllib.parse.quote(ad_id)))
        code, label = ssyk_from_obj(full.get("occupation_group"))
    except Exception as e:
        log("JobTech /ad misslyckades för", ad_id, e)
        return None, None
    cache["ssyk"][ad_id] = {"code": code, "label": label, "t": time.time()}
    time.sleep(0.2)
    return code, label


# ---------------------------------------------------------------- sektor
def guess_sector(employer):
    e = (employer or "").lower()
    if re.search(r"\bregion\b|regionen|landsting", e):
        return "region"
    if re.search(r"riksdag|regering|myndighet|verket|universitet|högskola|polis|domstol|"
                 r"kriminalvård|försäkringskassan|arbetsförmedlingen|skatteverket", e):
        return "statlig"
    if re.search(r"kommun|\bstad\b|stads", e):
        return "kommunal"
    if re.search(r"myndighet|verket|\bverk\b|universitet|högskola|försäkringskassan|"
                 r"arbetsförmedlingen|polis|domstol|kriminalvård|skatteverket", e):
        return "statlig"
    return "privat"


SECTOR_PATTERNS = {
    # mönster mot SCB:s värdetexter för sektor, i prioritetsordning
    "kommunal": [r"kommunal", r"kommuner"],
    "region": [r"region", r"landsting"],
    "statlig": [r"statlig"],
    "privat": [r"privat"],
    "alla": [r"samtliga", r"totalt", r"alla sektorer"],
}


# ---------------------------------------------------------------- SCB-metadata
class Table:
    """Normaliserad tabellbeskrivning: variabler med code, text, values, texts."""

    def __init__(self, api, ref, variables):
        self.api, self.ref, self.vars = api, ref, variables

    def var(self, *patterns):
        for v in self.vars:
            hay = (v["code"] + " " + v["text"]).lower()
            if any(re.search(p, hay) for p in patterns):
                return v
        return None


def v2_find_table(cache):
    if cache["table"].get("v2"):
        return cache["table"]["v2"]
    for q in ("LoneSpridSektYrk4AN", "månadslön yrke SSYK 2012 sektor percentil"):
        try:
            res = http_json(f"{SCB_V2}/tables?query={urllib.parse.quote(q)}&lang=sv&pageSize=50")
        except Exception as e:
            log("SCB v2 tabellsök misslyckades:", e)
            return None
        cands = []
        for t in res.get("tables", []):
            label = (t.get("label") or t.get("description") or "").lower()
            if "yrke" in label and "sektor" in label and ("lön" in label):
                score = ("percentil" in label) * 2 + ("månadslön" in label) + ("2012" in label)
                cands.append((score, t.get("id")))
        if cands:
            cands.sort(reverse=True)
            cache["table"]["v2"] = cands[0][1]
            return cands[0][1]
    return None


def v2_table(cache):
    tid = v2_find_table(cache)
    if not tid:
        return None
    meta = http_json(f"{SCB_V2}/tables/{tid}/metadata?lang=sv&outputFormat=json-stat2")
    variables = []
    for code in meta.get("id", []):
        dim = meta["dimension"][code]
        idx = dim["category"]["index"]
        order = sorted(idx, key=lambda k: idx[k]) if isinstance(idx, dict) else list(idx)
        labels = dim["category"].get("label", {})
        variables.append({"code": code, "text": dim.get("label", code),
                          "values": order, "texts": [labels.get(k, k) for k in order]})
    return Table("v2", tid, variables)


def v1_table():
    meta = http_json(SCB_V1_TABLE)
    variables = [{"code": v["code"], "text": v.get("text", v["code"]),
                  "values": v["values"], "texts": v["valueTexts"]}
                 for v in meta["variables"]]
    return Table("v1", SCB_V1_TABLE, variables)


def get_table(cache):
    for fn in (lambda: v2_table(cache), v1_table):
        try:
            t = fn()
            if t and t.var(r"yrke", r"ssyk"):
                return t
        except Exception as e:
            log("SCB-metadata misslyckades:", e)
    return None


# ---------------------------------------------------------------- SCB-data
def pick_value(var, patterns):
    for p in patterns:
        for code, text in zip(var["values"], var["texts"]):
            if re.search(p, text.lower()):
                return code, text
    return None, None


TABLE_INFO = {}


def choose_contents(var):
    """Välj innehållskoder: median, percentiler och medel – aldrig konfidensintervall."""
    wanted = {
        "median": [r"^medianlön$", r"median"],
        "p10": [r"^10:e percentil", r"10:e percentil", r"\bp10\b"],
        "p25": [r"^25:e percentil", r"25:e percentil", r"\bp25\b"],
        "p75": [r"^75:e percentil", r"75:e percentil", r"\bp75\b"],
        "p90": [r"^90:e percentil", r"90:e percentil", r"\bp90\b"],
        "mean": [r"^månadslön$", r"genomsnittlig månadslön", r"medellön"],
    }
    out = {}
    for key, pats in wanted.items():
        for p in pats:
            hit = None
            for code, text in zip(var["values"], var["texts"]):
                t = text.lower().strip()
                if "konfidens" in t or "grundlön" in t or "kvinnor" in t:
                    continue
                if re.search(p, t):
                    hit = code
                    break
            if hit:
                out[key] = hit
                break
    return out


def fetch_values(table, selection):
    """selection: {varcode: [valuecodes]} -> (ordning, {tuple(värde per variabel i ordning): tal})"""
    order = list(selection.keys())
    cont = _contents_code(table)
    out = {}
    if table.api == "v2":
        params = [("lang", "sv"), ("outputFormat", "json-stat2")]
        for code, vals in selection.items():
            params.append((f"valueCodes[{code}]", ",".join(vals)))
        url = f"{SCB_V2}/tables/{table.ref}/data?" + urllib.parse.urlencode(params)
        js = http_json(url)
        ids, sizes = js["id"], js["size"]
        cats = []
        for code in ids:
            idx = js["dimension"][code]["category"]["index"]
            cats.append(sorted(idx, key=lambda k: idx[k]) if isinstance(idx, dict) else list(idx))
        vals = js.get("value") or []
        if isinstance(vals, dict):
            vals = [vals.get(str(i)) for i in range(_prod(sizes))]
        for i, v in enumerate(vals):
            key, rem = {}, i
            for d in reversed(range(len(ids))):
                key[ids[d]] = cats[d][rem % sizes[d]]
                rem //= sizes[d]
            out[tuple(key.get(c) for c in order)] = v
        return order, out
    # v1 (äldre PxWeb-API)
    q = {"query": [{"code": c, "selection": {"filter": "item", "values": v}}
                   for c, v in selection.items()],
         "response": {"format": "json"}}
    js = http_json(table.ref, q)
    key_cols = [c["code"] for c in js["columns"] if c.get("type") != "c"]
    content_cols = [c["code"] for c in js["columns"] if c.get("type") == "c"]
    for row in js["data"]:
        base = dict(zip(key_cols, row["key"]))
        for cc, val in zip(content_cols, row["values"]):
            k = dict(base)
            k[cont] = cc
            out[tuple(k.get(c) for c in order)] = val
    return order, out


def _prod(xs):
    p = 1
    for x in xs:
        p *= x
    return p


def _contents_code(table):
    v = table.var(r"contents", r"tabellinnehåll")
    return v["code"] if v else "ContentsCode"


def to_num(v):
    try:
        f = float(str(v).replace(" ", "").replace(",", "."))
        return int(round(f / 100.0) * 100)
    except Exception:
        return None


def scb_salary(table, ssyk, sector, cache):
    key = f"v3|{ssyk}|{sector}"  # v3: rätt percentiler
    hit = cache["salary"].get(key)
    if hit:
        return {k: v for k, v in hit.items() if k != "t"}

    v_yrke = table.var(r"yrke", r"ssyk")
    v_sekt = table.var(r"sektor")
    v_kon = table.var(r"kön", r"\bkon\b", r"sex")
    v_cont = table.var(r"contents", r"tabellinnehåll")
    v_tid = table.var(r"\btid\b", r"år")
    if not (v_yrke and v_cont and v_tid):
        return {"ssyk": ssyk, "error": "tabellen saknar väntade variabler"}
    if ssyk not in v_yrke["values"]:
        return {"ssyk": ssyk, "error": "yrkeskoden finns inte i SCB-tabellen"}
    occupation = v_yrke["texts"][v_yrke["values"].index(ssyk)]
    occupation = re.sub(r"^\d{4}\s*", "", occupation)

    contents = choose_contents(v_cont)
    TABLE_INFO["contents"] = {k: v_cont["texts"][v_cont["values"].index(c)]
                              for k, c in contents.items()}
    TABLE_INFO["all_contents"] = v_cont["texts"]
    if "median" not in contents:
        return {"ssyk": ssyk, "error": "hittade ingen median i tabellen"}

    sel = {v_yrke["code"]: [ssyk], v_cont["code"]: list(contents.values())}
    sector_codes = []
    if v_sekt:
        for s in (sector, "alla"):
            c, t = pick_value(v_sekt, SECTOR_PATTERNS.get(s, []))
            if c and c not in [x[0] for x in sector_codes]:
                sector_codes.append((c, t, s))
        if sector_codes:
            sel[v_sekt["code"]] = [c for c, _, _ in sector_codes]
    if v_kon:
        c, _ = pick_value(v_kon, [r"totalt", r"samtliga", r"män och kvinnor", r"båda"])
        if c:
            sel[v_kon["code"]] = [c]
    years = sorted(v_tid["values"])
    sel[v_tid["code"]] = years[-2:]  # två senaste åren, ifall det senaste saknar värde

    order, data = fetch_values(table, sel)
    pos = {code: i for i, code in enumerate(order)}

    def val(content, sector_code, year):
        for k, v in data.items():
            if k[pos[v_cont["code"]]] != content or k[pos[v_tid["code"]]] != year:
                continue
            if v_sekt and v_sekt["code"] in pos and k[pos[v_sekt["code"]]] != sector_code:
                continue
            return to_num(v)
        return None

    result = None
    for sc, st, sname in (sector_codes or [(None, "samtliga sektorer", "alla")]):
        for year in reversed(sel[v_tid["code"]]):
            med = val(contents["median"], sc, year)
            if med:
                result = {"ssyk": ssyk, "occupation": occupation, "sector": sname,
                          "sector_label": st.lower(), "year": year, "median": med,
                          "source": f"SCB {('AM0110A' if table.api == 'v1' else table.ref)}"}
                for k in ("p10", "p25", "p75", "p90", "mean"):
                    if k in contents:
                        result[k] = val(contents[k], sc, year)
                # rimlighetskontroll: percentiler måste ligga runt medianen
                for lo, hi, f_lo, f_hi in (("p10", "p90", 0.5, 2.5), ("p25", "p75", 0.6, 2.0)):
                    a_, b_ = result.get(lo), result.get(hi)
                    if not (a_ and b_ and f_lo * med <= a_ <= med <= b_ <= f_hi * med):
                        result.pop(lo, None)
                        result.pop(hi, None)
                m = result.get("mean")
                if not (m and 0.6 * med <= m <= 1.6 * med):
                    result.pop("mean", None)
                break
        if result:
            break
    if not result:
        result = {"ssyk": ssyk, "occupation": occupation,
                  "error": "SCB redovisar inget värde (för få individer)"}
    cache["salary"][key] = dict(result, t=time.time())
    time.sleep(0.3)
    return result


# ---------------------------------------------------------------- huvudprogram
def main(path):
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    ads = doc.get("ads") or []
    cache = load_cache()
    table = get_table(cache)
    if not table:
        log("Kunde inte läsa SCB-tabellen – latest.json lämnas orörd.")
        save_cache(cache)
        return 0
    if DEBUG:
        for v in table.vars:
            log(table.api, v["code"], "|", v["text"], "|", list(zip(v["values"], v["texts"]))[:6])

    done = 0
    for ad in ads:
        try:
            ssyk, label = get_ssyk(ad, cache)
            if not ssyk:
                ad["scb_salary"] = {"error": "ingen yrkeskod"}
                continue
            sector = guess_sector(ad.get("employer"))
            ad["scb_salary"] = scb_salary(table, ssyk, sector, cache)
            if label and "occupation" not in ad["scb_salary"]:
                ad["scb_salary"]["occupation"] = label
            done += 1
        except Exception as e:
            ad["scb_salary"] = {"error": f"{type(e).__name__}: {e}"[:200]}
            log("fel för annons", ad.get("id"), e)
    doc["scb_table"] = dict(TABLE_INFO, table=table.ref, api=table.api)
    doc["scb_salary_note"] = ("Jämförelselön från SCB:s lönestrukturstatistik per yrke "
                              "(SSYK 2012) och sektor, månadslön heltid. Sektor gissad "
                              "från arbetsgivarens namn.")
    save_cache(cache)

    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    with open(tmp, encoding="utf-8") as f:
        json.load(f)  # kontroll innan ersättning
    os.replace(tmp, path)
    log(f"klart: {done}/{len(ads)} annonser fick SCB-lön")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "latest.json"))
    except Exception as e:  # stoppa aldrig arbetsflödet
        log("avbröt utan att ändra latest.json:", e)
        sys.exit(0)
