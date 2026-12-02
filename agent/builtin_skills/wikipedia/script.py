import json
import sys
import urllib.parse
import urllib.request

UA = {"User-Agent": "Hester/1.0 (personal assistant; https://github.com/gnpashi/hester)"}


def get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=15) as r:
        return json.load(r)


data = json.load(sys.stdin)
query = data.get("query") if isinstance(data, dict) else data
if not isinstance(query, str) or not query.strip() or len(query) > 300:
    sys.exit('input: {"query": "Golda Meir", "lang": "en"}')
hebrew = any("֐" <= c <= "׿" for c in query)
lang = data.get("lang") if isinstance(data, dict) and data.get("lang") in ("he", "en") else ("he" if hebrew else "en")
base = f"https://{lang}.wikipedia.org"
pages = get(f"{base}/w/rest.php/v1/search/page?" + urllib.parse.urlencode({"q": query.strip(), "limit": 1}))["pages"]
if not pages:
    sys.exit(f"nothing on {lang}.wikipedia.org for {query!r}")
key = pages[0]["key"]
s = get(f"{base}/api/rest_v1/page/summary/" + urllib.parse.quote(key, safe=""))
print(json.dumps({"title": s.get("title"), "summary": (s.get("extract") or "")[:2000],
                  "url": (s.get("content_urls") or {}).get("desktop", {}).get("page")
                  or f"{base}/wiki/{urllib.parse.quote(key)}"}, ensure_ascii=False))
