import json
import sys
import urllib.parse
import urllib.request

SKY = {0: "clear", 1: "mainly clear", 2: "partly cloudy", 3: "cloudy", 45: "fog", 48: "fog",
       51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle", 57: "freezing drizzle",
       61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "freezing rain",
       71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
       80: "light showers", 81: "showers", 82: "heavy showers", 85: "snow showers", 86: "snow showers",
       95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with hail"}


def get(url, params):
    req = urllib.request.Request(url + "?" + urllib.parse.urlencode(params), headers={"User-Agent": "Hester"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


data = json.load(sys.stdin)
city = data.get("city") if isinstance(data, dict) else data
if not isinstance(city, str) or not city.strip():
    sys.exit('input: {"city": "Haifa", "days": 3}')
try:
    days = max(1, min(7, int(data.get("days", 3)))) if isinstance(data, dict) else 3
except (TypeError, ValueError):
    days = 3
lang = "he" if any("֐" <= c <= "׿" for c in city) else "en"
found = get("https://geocoding-api.open-meteo.com/v1/search",
            {"name": city.strip(), "count": 1, "language": lang}).get("results") or []
if not found:
    sys.exit(f"no place called {city!r}")
place = found[0]
w = get("https://api.open-meteo.com/v1/forecast", {
    "latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto", "forecast_days": days,
    "current": "temperature_2m,weather_code",
    "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"})
d = w["daily"]
print(json.dumps({
    "place": place.get("name"), "country": place.get("country"),
    "now": {"temp_c": w["current"]["temperature_2m"], "sky": SKY.get(w["current"]["weather_code"], "?")},
    "days": [{"date": d["time"][i], "sky": SKY.get(d["weather_code"][i], "?"), "max_c": d["temperature_2m_max"][i],
              "min_c": d["temperature_2m_min"][i], "rain_chance": d["precipitation_probability_max"][i]}
             for i in range(len(d["time"]))],
}, ensure_ascii=False))
