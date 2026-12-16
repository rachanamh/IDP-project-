"""WeatherGPT v2 (FastAPI + Open-Meteo + optional Gemini).
Run:  py -3.13 -m uvicorn backend:app --reload"""
import os, re, json, sqlite3, difflib, asyncio, datetime as dt
import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.0-flash")  # change if Google renames it
app = FastAPI(title="WeatherGPT")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

db = sqlite3.connect("weathergpt.db", check_same_thread=False)
db.execute("CREATE TABLE IF NOT EXISTS places(name TEXT PRIMARY KEY)")
db.execute("CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY, q TEXT, a TEXT, t TEXT)")
db.commit()

# ================= data (Open-Meteo, no key needed) =================
async def get_json(url, **params):
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get(url, params=params)
        r.raise_for_status()
        return r.json()

GEO = "https://geocoding-api.open-meteo.com/v1/search"

async def search_places(name, count=5):
    for cc in ("IN", None):  # India first, then the world
        p = {"name": name, "count": count}
        if cc: p["country_code"] = cc
        try:
            res = (await get_json(GEO, **p)).get("results") or []
        except Exception:
            res = []
        if res: return res
    return []

def pick(r):
    return {"name": r["name"], "lat": r["latitude"], "lon": r["longitude"], "admin1": r.get("admin1", "")}

async def resolve(city):
    """(place, corrected_name, suggestions) - survives spelling mistakes."""
    res = await search_places(city, 5)
    if res: return pick(res[0]), None, []
    found = []
    for n in range(len(city) - 1, max(2, len(city) - 6), -1):
        found = await search_places(city[:n], 8)
        if found: break
    if not found: return None, None, []
    score = lambda r: difflib.SequenceMatcher(None, city.lower(), r["name"].lower()).ratio()
    found.sort(key=score, reverse=True)
    if score(found[0]) >= 0.8: return pick(found[0]), found[0]["name"], []
    seen, sugg = set(), []
    for r in found:
        k = (r["name"], r.get("admin1"))
        if k in seen: continue
        seen.add(k)
        sugg.append({"city": r["name"], "label": "📍 " + ", ".join(x for x in (r["name"], r.get("admin1"), r.get("country")) if x)})
    return None, None, sugg[:5]

async def forecast(lat, lon):
    return await get_json(
        "https://api.open-meteo.com/v1/forecast", latitude=lat, longitude=lon, timezone="auto", forecast_days=7,
        current="temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,wind_gusts_10m,weather_code,visibility,cloud_cover",
        daily="weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_probability_max,wind_speed_10m_max,uv_index_max",
        hourly="precipitation_probability,soil_moisture_3_to_9cm")

async def marine(lat, lon):
    try:
        return await get_json("https://marine-api.open-meteo.com/v1/marine", latitude=lat, longitude=lon,
                              timezone="auto", current="wave_height,wave_period", daily="wave_height_max")
    except Exception:
        return None

async def air(lat, lon):
    try:
        return await get_json("https://air-quality-api.open-meteo.com/v1/air-quality", latitude=lat, longitude=lon, current="us_aqi,pm2_5")
    except Exception:
        return None

async def diary(lat, lon, day):
    out = []
    for y in range(day.year - 5, day.year):
        d = dt.date(y, day.month, min(day.day, 28)).isoformat()
        try:
            h = await get_json("https://archive-api.open-meteo.com/v1/archive", latitude=lat, longitude=lon,
                               start_date=d, end_date=d, daily="temperature_2m_mean,precipitation_sum", timezone="auto")
            out.append({"year": y, "temp": h["daily"]["temperature_2m_mean"][0], "rain": h["daily"]["precipitation_sum"][0]})
        except Exception:
            pass
    return out

# ================= helpers =================
def wcode(c):
    c = c or 0
    if c == 0: return "☀️", "clear sky"
    if c in (1, 2): return "⛅", "partly cloudy"
    if c == 3: return "☁️", "overcast"
    if c in (45, 48): return "🌫️", "foggy"
    if 51 <= c <= 57: return "🌦️", "drizzle"
    if 61 <= c <= 67: return "🌧️", "rain"
    if 71 <= c <= 77: return "❄️", "snow"
    if 80 <= c <= 82: return "🌦️", "rain showers"
    if c >= 95: return "⛈️", "thunderstorm"
    return "🌡️", "mixed weather"

def hour_label(h): return f"{h % 12 or 12} {'AM' if h % 24 < 12 else 'PM'}"

def rain_windows(fc, day):
    p = [x or 0 for x in fc["hourly"]["precipitation_probability"][day * 24:(day + 1) * 24]]
    out, start = [], None
    for h, v in enumerate(p + [0]):
        if v >= 50 and start is None: start = h
        if v < 50 and start is not None:
            out.append(f"{hour_label(start)} to {hour_label(h)}"); start = None
    return out

def make_alerts(fc, mar, aq, day):
    a, d = [], fc["daily"]
    rain, wind = d["precipitation_sum"][day] or 0, d["wind_speed_10m_max"][day] or 0
    tmax, uv, code = d["temperature_2m_max"][day], d["uv_index_max"][day] or 0, d["weather_code"][day] or 0
    if rain >= 64.5: a.append(("danger", f"Heavy rainfall expected ({rain} mm). Avoid low-lying areas."))
    elif rain >= 15: a.append(("warn", f"Moderate to heavy rain expected ({rain} mm)."))
    if wind >= 62: a.append(("danger", f"Storm-force winds up to {wind} km/h."))
    elif wind >= 40: a.append(("warn", f"Strong winds up to {wind} km/h."))
    if code >= 95: a.append(("danger", "Thunderstorm likely. Avoid open areas and tall trees."))
    if tmax >= 40: a.append(("danger", f"Heat wave risk: {tmax} °C."))
    elif tmax >= 36: a.append(("warn", f"Very hot day: {tmax} °C."))
    if uv >= 8: a.append(("warn", f"Very high UV index ({uv})."))
    if day == 0 and (fc["current"].get("visibility") or 99999) < 1000: a.append(("warn", "Low visibility (fog or haze). Drive carefully."))
    if aq and (aq["current"].get("us_aqi") or 0) >= 150: a.append(("warn", f"Unhealthy air quality (AQI {aq['current']['us_aqi']})."))
    if mar and (mar["daily"]["wave_height_max"][day] or 0) >= 2.5:
        a.append(("danger", f"High waves up to {mar['daily']['wave_height_max'][day]} m. Not safe for boats."))
    return [{"level": l, "text": t} for l, t in a]

def safety_steps(alerts):
    if not any(x["level"] == "danger" for x in alerts): return []
    t = " ".join(x["text"].lower() for x in alerts)
    s = []
    if "rain" in t: s += ["Avoid low-lying areas and flooded roads.", "Keep your phone charged and documents in a waterproof cover."]
    if "wind" in t or "thunder" in t: s += ["Stay indoors, away from windows.", "Secure loose objects outside."]
    if "heat" in t: s += ["Drink water often and avoid going out between 12 and 4 PM."]
    if "waves" in t: s += ["Do not go to sea. Follow your local fisheries department warnings."]
    return s + ["Emergency: call 112. NDMA helpline: 1078."]

def tips_for(f):
    t = []
    if f["rain_chance_pct"] >= 50: t.append("Carry an umbrella.")
    if f["max_temp_C"] >= 35: t.append("Stay hydrated and avoid the afternoon sun.")
    if f["uv"] >= 6: t.append("Use sunscreen or a cap.")
    if f["max_wind_kmh"] >= 40: t.append("Secure loose items; avoid two-wheeler rides if possible.")
    if f["min_temp_C"] <= 14: t.append("Carry a light jacket.")
    if not t: t.append("Good day to be outdoors." if f["rain_chance_pct"] < 30 else "Plan flexible outdoor activities.")
    return t[:3]

def verdict(msg, f):
    m = msg.lower()
    if not re.match(r"\s*(will|is|are|does|do|should|can|could|would|shall)\b", m): return None
    if any(w in m for w in ("rain", "umbrella", "shower", "drizzle")):
        y = f["rain_chance_pct"] >= 50 or f["rain_mm"] >= 2
        return ("Yes, rain is likely" if y else "No, rain is unlikely") + f" ({f['rain_chance_pct']}% chance, {f['rain_mm']} mm)."
    if any(w in m for w in ("wind", "storm", "cyclone")):
        y = f["max_wind_kmh"] >= 40
        return ("Yes, it will be windy" if y else "No, strong wind is not expected") + f" (up to {f['max_wind_kmh']} km/h)."
    if any(w in m for w in ("hot", "heat", "sunny", "warm")):
        y = f["max_temp_C"] >= 33
        return ("Yes, it will be hot" if y else "No, it will not be very hot") + f" (high {f['max_temp_C']} °C)."
    if any(w in m for w in ("cold", "chill", "cool", "jacket", "sweater")):
        y = f["min_temp_C"] <= 16
        return ("Yes, it will be cold" if y else "No, it will not be very cold") + f" (low {f['min_temp_C']} °C)."
    if any(w in m for w in ("irrigat", "water the")):
        y = f["rain_mm"] < 2
        return ("Yes, irrigate, little rain is expected" if y else "No, skip irrigation, rain is expected") + f" ({f['rain_mm']} mm)."
    if any(w in m for w in ("safe", "boat", "fishing", "sail")) and isinstance(f.get("waves_m"), (int, float)):
        y = f["waves_m"] < 2.5 and f["max_wind_kmh"] < 40
        return ("Yes, conditions look okay" if y else "No, it is not safe") + f" (waves {f['waves_m']} m, wind {f['max_wind_kmh']} km/h)."
    return None

# ================= understanding the question =================
WORDS = ["weather", "rain", "temperature", "temp", "hot", "cold", "wind", "forecast", "humid", "storm", "cyclone", "umbrella",
         "sunny", "cloud", "fog", "uv", "aqi", "air quality", "wave", "sea", "soil", "irrigat", "crop", "harvest", "spray", "flight",
         "visibility", "climate", "snow", "heat", "alert", "warning", "tomorrow", "today", "tonight", "week", "flood", "monsoon",
         "drizzle", "jacket", "boat", "fishing", "advice", "last year", "history", "diary", "what should i do", "outside", "walk"]
KEYS = {"farm": ["irrigat", "crop", "sow", "harvest", "soil", "spray"], "sea": ["wave", "sea", "boat", "fishing", "ship"],
        "air": ["flight", "visibility", "fly", "aviation"], "health": ["uv", "air quality", "aqi", "asthma"],
        "history": ["last year", "past", "history", "previous", "same day", "diary"], "rain": ["rain", "umbrella", "storm"],
        "todo": ["what should i do", "activity", "suggest"]}
GREET = re.compile(r"^\s*(hi+|hello+|hey+|namaste|good (morning|afternoon|evening)|thanks?( you)?|bye|ok(ay)?)\b[\s!.?]*$", re.I)
COMPARE = re.compile(r"compare\s+(.+?)\s+(?:and|vs\.?|with|&)\s+(.+?)\s*(?:[?.!]|$)", re.I)
PROMPTS = [{"label": t, "send": t} for t in ("Weather in Bengaluru", "Will it rain tomorrow in Mysuru?", "Weather in South India",
                                              "Compare Delhi and Mumbai", "When will it rain today in Mumbai?")]
OFFTOPIC = "I am WeatherGPT, so I can only help with weather, forecasts, alerts and climate. Try one of these:"

def parse_basic(msg):
    m = msg.lower()
    g = re.search(r"\b(?:in|at|for|near)\s+([A-Za-z][A-Za-z ]{1,30}?)(?:\s+(?:today|tomorrow|tonight|now|this|next|please)\b|[?.!,]|$)", msg, re.I)
    city = g.group(1).strip() if g else None
    day = 1 if "tomorrow" in m else 2 if "day after" in m else 0
    intent = next((k for k, w in KEYS.items() if any(x in m for x in w)), "general")
    return {"city": city, "day": day, "intent": intent,
            "when": bool(re.search(r"\b(when|what time|which time)\b", m)), "week": bool(re.search(r"\b(week|7 day|seven day|next days)\b", m))}

async def gemini(prompt):
    if not GEMINI_KEY: return None
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(url, params={"key": GEMINI_KEY}, json={"contents": [{"parts": [{"text": prompt}]}]})
            r.raise_for_status()
            return r.json()["candidates"][0]["content"]["parts"][0]["text"]
    except Exception:
        return None

async def understand(msg):
    base = parse_basic(msg)
    out = await gemini('Extract from this weather question. Reply ONLY JSON: {"city": string|null, "day": 0 today/1 tomorrow/2 day after, '
                       '"intent": one of general|rain|farm|sea|air|health|history|todo}. Question: ' + msg)
    if out:
        try:
            j = json.loads(re.search(r"\{.*\}", out, re.S).group(0))
            base.update({k: v for k, v in j.items() if v not in (None, "") and k in ("city", "day", "intent")})
        except Exception:
            pass
    try: base["day"] = max(0, min(int(base.get("day") or 0), 6))
    except Exception: base["day"] = 0
    return base

REGIONS = {"south": ["Bengaluru", "Chennai", "Hyderabad", "Kochi", "Thiruvananthapuram"], "north": ["Delhi", "Chandigarh", "Jaipur", "Lucknow", "Srinagar"],
           "east": ["Kolkata", "Bhubaneswar", "Patna", "Ranchi"], "west": ["Mumbai", "Pune", "Ahmedabad", "Surat", "Panaji"],
           "central": ["Bhopal", "Nagpur", "Raipur", "Indore"], "northeast": ["Guwahati", "Shillong", "Imphal", "Agartala"]}

def find_region(msg):
    g = re.search(r"\b(south|north|east|west|central|north\s*east)(?:ern)?\s+india\b", msg, re.I)
    return re.sub(r"\s", "", g.group(1).lower()) if g else None

# ================= building answers =================
class Chat(BaseModel):
    message: str
    profession: str = "everyday"
    lang: str = "English"
    city: str | None = None
    city_override: str | None = None
    lat: float | None = None
    lon: float | None = None

def facts_for(u, prof, fc, mar, aq, hist, day):
    d, c = fc["daily"], fc["current"]
    emoji, cond = wcode(d["weather_code"][day])
    f = {"date": d["time"][day], "condition": cond, "emoji": emoji, "max_temp_C": d["temperature_2m_max"][day],
         "min_temp_C": d["temperature_2m_min"][day], "rain_mm": d["precipitation_sum"][day] or 0,
         "rain_chance_pct": d["precipitation_probability_max"][day] or 0, "max_wind_kmh": d["wind_speed_10m_max"][day] or 0,
         "uv": d["uv_index_max"][day] or 0, "now_temp_C": c["temperature_2m"], "feels_like_C": c.get("apparent_temperature"),
         "now_humidity_pct": c["relative_humidity_2m"], "rain_windows": rain_windows(fc, day)}
    focus = u["intent"]
    if prof == "farmer" or focus == "farm": f["soil_moisture"] = fc["hourly"]["soil_moisture_3_to_9cm"][0]
    if prof in ("fisherman", "navy") or focus == "sea":
        f["waves_m"] = mar["daily"]["wave_height_max"][day] if mar else "no marine data (inland)"
    if prof == "aviation" or focus == "air":
        f.update({"visibility_m": c.get("visibility"), "cloud_cover_pct": c.get("cloud_cover"), "gusts_kmh": c.get("wind_gusts_10m")})
    if prof == "traveler" or focus == "health":
        f["air_quality_aqi"] = aq["current"].get("us_aqi") if aq else None
    if hist: f["same_date_past_years"] = hist
    return f

def week_cards(fc):
    d = fc["daily"]
    return [{"day": dt.date.fromisoformat(d["time"][i]).strftime("%a"), "emoji": wcode(d["weather_code"][i])[0],
             "max": round(d["temperature_2m_max"][i]), "min": round(d["temperature_2m_min"][i]),
             "rain": d["precipitation_probability_max"][i] or 0} for i in range(len(d["time"]))]

async def weather_for(place, u, req, msg, corrected=None, asked=None):
    day, lat, lon = u["day"], place["lat"], place["lon"]
    need_sea = req.profession in ("fisherman", "navy") or u["intent"] == "sea"
    need_air = req.profession == "traveler" or u["intent"] == "health"
    fc, mar, aq = await asyncio.gather(forecast(lat, lon), marine(lat, lon) if need_sea else asyncio.sleep(0),
                                       air(lat, lon) if need_air else asyncio.sleep(0))
    mar, aq = mar or None, aq or None
    hist = await diary(lat, lon, dt.date.today() + dt.timedelta(days=day)) if u["intent"] == "history" else None
    alerts = make_alerts(fc, mar, aq, day)
    f = facts_for(u, req.profession, fc, mar, aq, hist, day)
    v = verdict(msg, f)
    tips = tips_for(f)
    prompt = (f"You are WeatherGPT. User profile: {req.profession}. Question: {msg}\nPlace: {place['name']}. "
              f"Use ONLY these facts (never invent numbers): {json.dumps(f)}\nAlerts: {json.dumps(alerts)}\n"
              + (f"Start with exactly this verdict: {v}\n" if v else "")
              + f"Answer in {req.lang} in 3-4 short simple sentences, tailored to the profile but still answering the actual question. "
                f"If asked when, use rain_windows. Mention alerts.")
    reply = await gemini(prompt)
    if not reply:
        L = [v] if v else []
        L.append(f"{f['emoji']} {place['name']}: {f['condition']}. High {f['max_temp_C']}°C, low {f['min_temp_C']}°C "
                 f"(feels like {f['feels_like_C']}°C now). Rain {f['rain_mm']} mm ({f['rain_chance_pct']}% chance), wind up to {f['max_wind_kmh']} km/h.")
        if u["when"] or f["rain_windows"]:
            L.append("Rain is likely around: " + ", ".join(f["rain_windows"]) + "." if f["rain_windows"] else "No rain expected at any time of the day.")
        if "waves_m" in f: L.append(f"Waves up to {f['waves_m']} m.")
        if "soil_moisture" in f: L.append(f"Soil moisture: {f['soil_moisture']}.")
        if "visibility_m" in f: L.append(f"Visibility {f['visibility_m']} m, cloud cover {f['cloud_cover_pct']}%.")
        if "air_quality_aqi" in f and f["air_quality_aqi"] is not None: L.append(f"Air quality index: {f['air_quality_aqi']}.")
        if hist: L.append("Same date in past years: " + ", ".join(f"{h['year']}: {h['temp']}°C / {h['rain']} mm" for h in hist))
        reply = "\n".join(L)
    if corrected: reply = f"Showing results for {place['name']} (you typed '{asked}').\n" + reply
    db.execute("INSERT INTO history(q,a,t) VALUES(?,?,?)", (msg, reply, dt.datetime.now().isoformat())); db.commit()
    return {"reply": reply, "alerts": alerts, "safety": safety_steps(alerts), "tips": tips, "place": place["name"],
            "forecast": week_cards(fc), "emoji": f["emoji"]}

async def region_reply(region, u, req):
    day = u["day"]
    async def one(c):
        p, _, _ = await resolve(c)
        return p["name"], await forecast(p["lat"], p["lon"])
    rows = await asyncio.gather(*[one(c) for c in REGIONS[region]])
    lines, alerts = [], []
    for name, fc in rows:
        d = fc["daily"]
        lines.append(f"{wcode(d['weather_code'][day])[0]} {name}: {d['temperature_2m_min'][day]}-{d['temperature_2m_max'][day]} °C, rain {d['precipitation_sum'][day]} mm, wind {d['wind_speed_10m_max'][day]} km/h")
        alerts += [{"level": a["level"], "text": f"{name}: {a['text']}"} for a in make_alerts(fc, None, None, day)]
    reply = await gemini(f"Question: {req.message}. Region: {region} India. Use only: {json.dumps(lines, ensure_ascii=False)}. Alerts: {json.dumps(alerts)}. "
                         f"Answer in {req.lang}, 3-4 sentences, Yes/No first if it is a yes/no question.") if GEMINI_KEY else None
    reply = reply or (f"{region.title()} India, {'today' if day == 0 else 'tomorrow' if day == 1 else 'soon'}:\n" + "\n".join(lines))
    return {"reply": reply, "alerts": alerts, "safety": safety_steps(alerts), "tips": []}

async def compare_reply(a, b, u, req):
    (pa, _, _), (pb, _, _) = await asyncio.gather(resolve(a), resolve(b))
    if not pa or not pb:
        return {"reply": f"I could not find '{a if not pa else b}'. Please check the spelling.", "alerts": []}
    day = u["day"]
    fa, fb = await asyncio.gather(forecast(pa["lat"], pa["lon"]), forecast(pb["lat"], pb["lon"]))
    def s(p, fc):
        d = fc["daily"]
        return {"city": p["name"], "e": wcode(d["weather_code"][day])[0], "max": d["temperature_2m_max"][day], "min": d["temperature_2m_min"][day],
                "rain": d["precipitation_sum"][day] or 0, "wind": d["wind_speed_10m_max"][day]}
    A, B = s(pa, fa), s(pb, fb)
    lines = [f"{x['e']} {x['city']}: high {x['max']}°C, low {x['min']}°C, rain {x['rain']} mm, wind {x['wind']} km/h" for x in (A, B)]
    hot, wet = (A if A["max"] >= B["max"] else B), (A if A["rain"] >= B["rain"] else B)
    verdict_line = f"Warmer: {hot['city']}. " + (f"Wetter: {wet['city']}." if wet["rain"] > 0 else "No rain in either city.")
    alerts = []
    for p, fc in ((pa, fa), (pb, fb)):
        alerts += [{"level": x["level"], "text": f"{p['name']}: {x['text']}"} for x in make_alerts(fc, None, None, day)]
    reply = "\n".join(lines) + "\n" + verdict_line
    return {"reply": reply, "alerts": alerts, "safety": safety_steps(alerts), "tips": []}

@app.post("/api/chat")
async def chat(req: Chat):
    m = req.message.strip()
    if GREET.match(m):
        return {"reply": "Hi! I am WeatherGPT. Ask me about weather, rain timings, alerts, farming, sea or flight conditions.", "alerts": [], "chips": PROMPTS}
    u = await understand(m)
    if not req.city_override:
        region = find_region(m)
        if region: return await region_reply(region, u, req)
        cm = COMPARE.search(m)
        if cm: return await compare_reply(cm.group(1).strip(), cm.group(2).strip(), u, req)
    city = req.city_override or u.get("city")
    if not (req.city_override or city or any(w in m.lower() for w in WORDS)):
        res = await search_places(m, 1) if len(m.split()) <= 3 else []
        if res and difflib.SequenceMatcher(None, m.lower(), res[0]["name"].lower()).ratio() > 0.85: city = m
        else: return {"reply": OFFTOPIC, "alerts": [], "chips": PROMPTS}
    place, corrected, sugg = None, None, []
    if city: place, corrected, sugg = await resolve(city)
    elif req.lat is not None and req.lon is not None: place = {"name": "Your location", "lat": req.lat, "lon": req.lon, "admin1": ""}
    elif req.city: place, _, _ = await resolve(req.city)
    else: return {"reply": "Which city do you want the weather for?", "alerts": []}
    if not place:
        if sugg: return {"reply": f"I could not find '{city}'. Did you mean one of these?", "alerts": [], "chips": sugg}
        return {"reply": f"I could not find '{city}'. Please check the spelling.", "alerts": []}
    return await weather_for(place, u, req, m, corrected, city)

@app.get("/api/places")
def places(): return [r[0] for r in db.execute("SELECT name FROM places")]

@app.post("/api/places/{name}")
def add_place(name: str):
    db.execute("INSERT OR IGNORE INTO places VALUES(?)", (name,)); db.commit(); return places()

@app.delete("/api/places/{name}")
def del_place(name: str):
    db.execute("DELETE FROM places WHERE name=?", (name,)); db.commit(); return places()

app.mount("/static", StaticFiles(directory="frontend"), name="static")

@app.get("/")
def home(): return FileResponse("frontend/index.html")
