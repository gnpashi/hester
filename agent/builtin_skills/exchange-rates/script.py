import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

ALIASES = {"NIS": "ILS", "SHEKEL": "ILS", "SHEKELS": "ILS", "DOLLAR": "USD", "DOLLARS": "USD", "EURO": "EUR",
           "EUROS": "EUR", "POUND": "GBP", "POUNDS": "GBP"}


def code(x):
    c = ALIASES.get(str(x).strip().upper(), str(x).strip().upper())
    if not re.fullmatch(r"[A-Z]{3}", c):
        sys.exit(f"not a currency code: {x!r} (use USD, EUR, ILS, ...)")
    return c


data = json.load(sys.stdin)
if not isinstance(data, dict) or "from" not in data:
    sys.exit('input: {"from": "USD", "to": "ILS", "amount": 100}')
src = code(data["from"])
to = data.get("to") or ["ILS", "USD", "EUR"]
to = [code(t) for t in (to if isinstance(to, list) else [to])][:10]
to = [t for t in to if t != src]
try:
    amount = float(data.get("amount", 1))
except (TypeError, ValueError):
    sys.exit("amount must be a number")
url = "https://api.frankfurter.dev/v1/latest?" + urllib.parse.urlencode({"base": src, "symbols": ",".join(to)})
try:
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Hester"}), timeout=15) as r:
        got = json.load(r)
except urllib.error.HTTPError as e:
    sys.exit(f"no rates for {src} -> {', '.join(to)} (HTTP {e.code})")
print(json.dumps({"date": got.get("date"), "from": src, "amount": amount,
                  "rates": {k: round(v * amount, 4) for k, v in got.get("rates", {}).items()}}))
