"""WeatherGPT backend (FastAPI). Run: uvicorn backend:app --reload"""
import os, re, json, sqlite3, datetime as dt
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

# ---------- database ----------
db = sqlite3.connect("weathergpt.db", check_same_thread=False)
db.execute("CREATE TABLE IF NOT EXISTS places(name TEXT PRIMARY KEY)")
db.execute("CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY, q TEXT, a TEXT, t TEXT)")
db.commit()

# ---------- weather data (Open-Meteo, no key needed) ----------
async def get_json(url, **params):
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get(url, params=params)
        r.raise_for_status()
        return r.json()

async def geocode(city):
    d = await get_json("https://geocoding-api.open-meteo.com/v1/search", name=city, count=1)
    if not d.get("results"):
        return None
    r = d["results"][0]
    return {"name": r["name"], "lat": r["latitude"], "lon": r["longitude"]}

async def forecast(lat, lon):
    return await get_json(
        "https://api.open-meteo.com/v1/forecast", latitude=lat, longitude=lon, timezone="auto", forecast_days=7,
        current="temperature_2m,relative_humidity_2m,wind_speed_10m,wind_gusts_10m,precipitation,visibility,cloud_cover",
        daily="temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_probability_max,wind_speed_10m_max,uv_index_max",
        hourly="soil_moisture_3_to_9cm")

async def marine(lat, lon):
    try:
        return await get_json("https://marine-api.open-meteo.com/v1/marine", latitude=lat, longitude=lon,
                              timezone="auto", current="wave_height,wave_period", daily="wave_height_max")
    except Exception:
        return None  # inland places have no marine data

async def air(lat, lon):
    try:
        return await get_json("https://air-quality-api.open-meteo.com/v1/air-quality", latitude=lat, longitude=lon,
                              current="us_aqi,pm2_5")
    except Exception:
        return None

async def diary(lat, lon, day):
    """Same date in past 5 years (weather diary / climate comparison)."""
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

# ---------- alerts (rule based) ----------
def make_alerts(fc, mar, aq, day):
    a = []
    d = fc["daily"]
    rain, wind = d["precipitation_sum"][day], d["wind_speed_10m_max"][day]
    tmax, uv = d["temperature_2m_max"][day], d["uv_index_max"][day]
    if rain >= 64.5: a.append(("danger", f"Heavy rainfall expected ({rain} mm). Avoid low-lying areas."))
    elif rain >= 15: a.append(("warn", f"Moderate to heavy rain expected ({rain} mm)."))
    if wind >= 62: a.append(("danger", f"Storm-force winds up to {wind} km/h. Stay indoors."))
    elif wind >= 40: a.append(("warn", f"Strong winds up to {wind} km/h."))
    if tmax >= 40: a.append(("danger", f"Heat wave risk: {tmax} C. Drink water, avoid midday sun."))
    if uv >= 8: a.append(("warn", f"Very high UV index ({uv}). Use sun protection."))
    if aq and aq["current"].get("us_aqi", 0) >= 150: a.append(("warn", f"Unhealthy air quality (AQI {aq['current']['us_aqi']})."))
    if mar and (mar["daily"]["wave_height_max"][day] or 0) >= 2.5:
        a.append(("danger", f"High waves up to {mar['daily']['wave_height_max'][day]} m. Not safe for boats."))
    return [{"level": l, "text": t} for l, t in a]

# ---------- understanding the question ----------
KEYS = {"farm": ["irrigat", "crop", "sow", "harvest", "soil", "spray"], "sea": ["wave", "sea", "boat", "fishing", "ship"],
        "air": ["flight", "visibility", "fly", "aviation"], "health": ["uv", "air quality", "aqi", "heat", "asthma"],
        "history": ["last year", "past", "history", "previous", "same day", "diary"], "rain": ["rain", "umbrella", "storm"],
        "todo": ["what should i do", "activity", "run", "walk", "trip"]}

def parse_basic(msg):
    m = msg.lower()
    city = None
    g = re.search(r"\b(?:in|at|for|near)\s+([A-Za-z][A-Za-z ]{1,30}?)(?:\s+(?:today|tomorrow|tonight|now|this|next)\b|[?.!,]|$)", msg, re.I)
    if g: city = g.group(1).strip()
    day = 1 if "tomorrow" in m else 2 if "day after" in m else 0
    intent = next((k for k, w in KEYS.items() if any(x in m for x in w)), "general")
    return {"city": city, "day": day, "intent": intent}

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
    out = await gemini(
        "Extract from this weather question. Reply ONLY JSON: "
        '{"city": string|null, "day": 0 for today/1 tomorrow/2 day after, '
        '"intent": one of general|rain|farm|sea|air|health|history|todo}. Question: ' + msg)
    if out:
        try:
            j = json.loads(re.search(r"\{.*\}", out, re.S).group(0))
            base.update({k: v for k, v in j.items() if v not in (None, "")})
        except Exception:
            pass
    base["day"] = max(0, min(int(base.get("day") or 0), 6))
    return base

# ---------- chat ----------
class Chat(BaseModel):
    message: str
    profession: str = "everyday"   # everyday|farmer|traveler|fisherman|navy|aviation
    lang: str = "English"
    city: str | None = None        # fallback / saved place

def facts_for(u, prof, fc, mar, aq, hist, day):
    d, c = fc["daily"], fc["current"]
    f = {"date": d["time"][day] if "time" in d else None, "max_temp_C": d["temperature_2m_max"][day],
         "min_temp_C": d["temperature_2m_min"][day], "rain_mm": d["precipitation_sum"][day],
         "rain_chance_pct": d["precipitation_probability_max"][day], "max_wind_kmh": d["wind_speed_10m_max"][day],
         "uv": d["uv_index_max"][day], "now_temp_C": c["temperature_2m"], "now_humidity_pct": c["relative_humidity_2m"]}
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

@app.post("/api/chat")
async def chat(req: Chat):
    u = await understand(req.message)
    city = u.get("city") or req.city
    if not city:
        return {"reply": "Which city do you want the weather for?", "alerts": []}
    place = await geocode(city)
    if not place:
        return {"reply": f"I could not find '{city}'. Please check the spelling.", "alerts": []}
    day = u["day"]
    fc = await forecast(place["lat"], place["lon"])
    need_sea = req.profession in ("fisherman", "navy") or u["intent"] == "sea"
    mar = await marine(place["lat"], place["lon"]) if need_sea else None
    aq = await air(place["lat"], place["lon"]) if (req.profession == "traveler" or u["intent"] == "health") else None
    hist = await diary(place["lat"], place["lon"], dt.date.today() + dt.timedelta(days=day)) if u["intent"] == "history" else None
    alerts = make_alerts(fc, mar, aq, day)
    f = facts_for(u, req.profession, fc, mar, aq, hist, day)
    prompt = (f"You are WeatherGPT. User profile: {req.profession}. Question: {req.message}\n"
              f"Place: {place['name']}. Use ONLY these facts (do not invent numbers): {json.dumps(f)}\n"
              f"Alerts: {json.dumps(alerts)}\nAnswer in {req.lang}, in 3-4 short simple sentences, "
              f"tailored to the profile (but still answer the actual question). Mention alerts if any.")
    reply = await gemini(prompt)
    if not reply:  # works even without an API key
        reply = (f"{place['name']}: high {f['max_temp_C']}C, low {f['min_temp_C']}C, rain {f['rain_mm']} mm "
                 f"({f['rain_chance_pct']}% chance), wind up to {f['max_wind_kmh']} km/h.")
        if "waves_m" in f: reply += f" Waves up to {f['waves_m']} m."
        if "soil_moisture" in f: reply += f" Soil moisture {f['soil_moisture']}."
        if hist: reply += " Past years: " + ", ".join(f"{h['year']}: {h['temp']}C/{h['rain']}mm" for h in hist)
    db.execute("INSERT INTO history(q,a,t) VALUES(?,?,?)", (req.message, reply, dt.datetime.now().isoformat())); db.commit()
    return {"reply": reply, "alerts": alerts, "place": place["name"]}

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
