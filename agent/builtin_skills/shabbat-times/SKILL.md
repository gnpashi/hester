---
name: shabbat-times
description: candle lighting and havdalah times, the weekly parasha and holidays this week, from Hebcal
network: [geocoding-api.open-meteo.com, www.hebcal.com]
timeout: 30
---
Use it for "when does Shabbat start", "what's the parasha", "when is havdalah in Haifa".
Input: {"city": "<city, Hebrew or English>"}. If the owner gave no city, use the one in the
memory, if there is one; otherwise Jerusalem.
Output: {"place", "candles": [{"date", "time"}], "havdalah": [...], "parasha", "holidays": [...]}.
