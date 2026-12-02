import json
import sys
import urllib.parse
import urllib.request


def get(url, params):
    req = urllib.request.Request(url + "?" + urllib.parse.urlencode(params), headers={"User-Agent": "Hester"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


data = json.load(sys.stdin)
city = (data.get("city") if isinstance(data, dict) else data) or "Jerusalem"
if not isinstance(city, str) or len(city) > 100:
    sys.exit('input: {"city": "Haifa"}')
lang = "he" if any("֐" <= c <= "׿" for c in city) else "en"
found = get("https://geocoding-api.open-meteo.com/v1/search",
            {"name": city.strip(), "count": 1, "language": lang}).get("results") or []
if not found:
    sys.exit(f"no place called {city!r}")
# Open-Meteo's place ids are GeoNames ids, which Hebcal takes.
cal = get("https://www.hebcal.com/shabbat", {"cfg": "json", "geonameid": found[0]["id"], "M": "on", "lg": "he"})
out = {"place": found[0].get("name"), "candles": [], "havdalah": [], "parasha": None, "holidays": []}
for item in cal.get("items", []):
    when = item.get("date", "")
    entry = {"date": when[:10], "time": when[11:16]} if "T" in when else {"date": when[:10]}
    kind = item.get("category")
    if kind == "candles":
        out["candles"].append(entry)
    elif kind == "havdalah":
        out["havdalah"].append(entry)
    elif kind == "parashat":
        out["parasha"] = item.get("hebrew") or item.get("title")
    elif kind in ("holiday", "roshchodesh", "fast"):
        out["holidays"].append({**entry, "name": item.get("hebrew") or item.get("title")})
print(json.dumps(out, ensure_ascii=False))
