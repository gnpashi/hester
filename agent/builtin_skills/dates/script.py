import json
import sys
from datetime import date, timedelta


def day(x, field):
    try:
        return date.fromisoformat(str(x)[:10])
    except ValueError:
        sys.exit(f"{field} must be an ISO date like 2026-12-02, not {x!r}")


data = json.load(sys.stdin)
if not isinstance(data, dict):
    sys.exit('input: {"from": "2026-12-02", "to": "2027-03-15"} or {"date": "2026-12-02", "add_days": 45}')
out = {}
if "from" in data and "to" in data:
    a, b = day(data["from"], "from"), day(data["to"], "to")
    n = (b - a).days
    out = {"from": a.isoformat(), "to": b.isoformat(), "days": n, "weeks": round(n / 7, 1),
           "weekday": b.strftime("%A")}
elif "date" in data:
    d = day(data["date"], "date")
    if "add_days" in data:
        try:
            d += timedelta(days=int(data["add_days"]))
        except (TypeError, ValueError, OverflowError):
            sys.exit("add_days must be a whole number")
    out = {"date": d.isoformat(), "weekday": d.strftime("%A")}
else:
    sys.exit('input: {"from": ..., "to": ...} or {"date": ..., "add_days": n}')
print(json.dumps(out))
