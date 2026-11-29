name: Hamta jobbannonser

on:
  schedule:
    - cron: "15 4 * * *"
    - cron: "15 15 * * *"
  workflow_dispatch:

permissions:
  contents: write

jobs:
  hamta:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Hamta annonser fran Platsbanken (JobTech)
        run: |
          python3 - <<'PY'
          import json, os, time, urllib.parse, urllib.request
          from datetime import datetime, timedelta, timezone

          API = os.environ.get("JOBTECH_API", "https://jobsearch.api.jobtechdev.se/search")
          OUT = os.environ.get("OUT", "latest.json")
          KEYWORDS = [
              "kvalitetssamordnare", "kvalitetsutvecklare", "verksamhetsutvecklare", "utvecklingsledare",
              "välfärdsteknik", "systemförvaltare", "verksamhetsrepresentant", "processledare",
              "inköpssamordnare", "stödpedagog", "samordnare LSS", "teamledare daglig verksamhet",
              "arbetsledare LSS", "gruppledare LSS", "arbetskonsulent", "arbetsspecialist",
              "IPS", "jobbcoach", "jobbmatchare", '"Rusta och Matcha"',
              "arbetsmarknadskonsulent", "arbetslivskonsulent", "karriärcoach", "APL-samordnare",
              "rekryterare", "arbetsgivarkontakter",
          ]
          now = datetime.now(timezone.utc)
          since = (now - timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%S")
          today = now.strftime("%Y-%m-%d")


          def get(params):
              url = API + "?" + urllib.parse.urlencode(params, doseq=True)
              req = urllib.request.Request(url, headers={"accept": "application/json", "user-agent": "jobbflode"})
              for attempt in range(3):
                  try:
                      with urllib.request.urlopen(req, timeout=30) as r:
                          return json.load(r)
                  except Exception as e:
                      print("fel", params.get("q"), e)
                      time.sleep(3 * (attempt + 1))
              return {"hits": []}


          def slim(h, kw):
              emp = h.get("employer") or {}
              addr = h.get("workplace_address") or {}
              app = h.get("application_details") or {}
              desc = (h.get("description") or {}).get("text") or ""
              return {
                  "id": str(h.get("id")),
                  "title": h.get("headline"),
                  "employer": emp.get("name") or emp.get("workplace"),
                  "employer_url": emp.get("url"),
                  "municipality": addr.get("municipality"),
                  "region": addr.get("region"),
                  "published": h.get("publication_date"),
                  "deadline": (h.get("application_deadline") or "")[:10],
                  "driving_license_required": h.get("driving_license_required"),
                  "scope": ((h.get("working_hours_type") or {}).get("label")),
                  "employment_type": ((h.get("employment_type") or {}).get("label")),
                  "salary": ((h.get("salary_type") or {}).get("label")),
                  "salary_description": h.get("salary_description"),
                  "occupation_group": h.get("occupation_group"),
                  "scope_of_work": h.get("scope_of_work"),
                  "experience_required": h.get("experience_required"),
                  "access_to_own_car": h.get("access_to_own_car"),
                  "must_have": h.get("must_have"),
                  "contacts": h.get("application_contacts"),
                  "apply_url": app.get("url"),
                  "apply_email": app.get("email"),
                  "url": "https://arbetsformedlingen.se/platsbanken/annonser/%s" % h.get("id"),
                  "keywords": [kw],
                  "description": desc[:6000],
              }


          ads = {}
          try:
              with open(OUT, encoding="utf-8") as f:
                  for a in json.load(f).get("ads", []):
                      ads[a["id"]] = a
          except Exception:
              pass

          for kw in KEYWORDS:
              data = get({"q": kw, "region": ["01", "03"], "published-after": since, "limit": 100})
              for h in data.get("hits", []):
                  if h.get("removed"):
                      continue
                  a = slim(h, kw)
                  if a["id"] in ads:
                      a["keywords"] = sorted(set(ads[a["id"]].get("keywords", [])) | {kw})
                  ads[a["id"]] = a
              time.sleep(0.5)

          cutoff = (now - timedelta(days=10)).strftime("%Y-%m-%d")
          keep = [a for a in ads.values()
                  if (not a.get("deadline") or a["deadline"] >= today) and (a.get("published") or "")[:10] >= cutoff]
          keep.sort(key=lambda a: a.get("published") or "", reverse=True)
          with open(OUT, "w", encoding="utf-8") as f:
              json.dump({"updated": now.isoformat(timespec="seconds"), "count": len(keep), "ads": keep}, f, ensure_ascii=False, indent=1)
          print("sparade", len(keep), "annonser")
          PY
      - name: Lagg till SCB-lon
        run: python3 scb_lon.py latest.json
        continue-on-error: true
      - name: Spara
        run: |
          git config user.name "github-actions"
          git config user.email "github-actions@users.noreply.github.com"
          git add latest.json
          git add scb_cache.json 2>/dev/null || true
          git diff --cached --quiet || git commit -m "Nya annonser"
          git push
