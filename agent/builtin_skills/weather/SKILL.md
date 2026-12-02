---
name: weather
description: the weather now and the forecast for a city (up to 7 days), from Open-Meteo
network: [geocoding-api.open-meteo.com, api.open-meteo.com]
timeout: 30
---
Use it for "what's the weather in Haifa", "will it rain tomorrow in Tel Aviv".
Input: {"city": "<city name, Hebrew or English>", "days": <1-7, default 3>}.
If the owner gave no city, use the one in the memory, if there is one; otherwise ask.
Output: {"place", "country", "now": {"temp_c", "sky"}, "days": [{"date", "sky", "max_c",
"min_c", "rain_chance"}]}. Report it briefly, in the owner's language.
