from fastapi import FastAPI
from fastapi.responses import JSONResponse
from datetime import datetime, timezone
import socket
from pydantic import BaseModel
import json
import os
import httpx
from redis.asyncio import Redis
from app.database import get_connection, init_db

app = FastAPI(title="Personal Assistant")

OWNER = os.getenv("APP_OWNER", "anonymous")
SECRET_KEY = os.getenv("APP_SECRET", "default_secret")


REDIS_URL = os.getenv("REDIS_URL")
CACHE_TTL = int(os.getenv("CACHE_TTL", "120"))
redis_client = Redis.from_url(REDIS_URL, decode_responses=True) if REDIS_URL else None


@app.on_event("shutdown")
async def close_cache():
    if redis_client is not None:
        await redis_client.aclose()


class Note(BaseModel):
    text: str


@app.on_event("startup")
def startup():
    init_db()


@app.get("/")
async def root():
    return {
        "message": f"👋 Привет, {OWNER}!",
        "hostname": socket.gethostname(),
        "server_time": datetime.now(timezone.utc).isoformat(),
        "service": "personal-assistant",
        "version": "1.1",
        "endpoints": ["/me", "/notes", "/weather/{city}", "/secret/{key}"],
    }


@app.get("/health")
async def health():
    db_ok = False
    redis_ok = False

    try:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                db_ok = cur.fetchone()[0] == 1
        finally:
            conn.close()
    except Exception:
        pass

    try:
        if redis_client is not None:
            redis_ok = bool(await redis_client.ping())
    except Exception:
        pass

    healthy = db_ok and redis_ok
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={
            "status": "healthy" if healthy else "unhealthy",
            "owner": OWNER,
            "hostname": socket.gethostname(),
            "database": db_ok,
            "redis": redis_ok,
        },
    )


@app.get("/me")
async def me():
    return {
        "owner": OWNER,
        "secret_prefix": SECRET_KEY[:6]
        if SECRET_KEY != "default_secret"
        else "NOT_SET",
    }


@app.get("/secret/{key}")
async def secret(key: str):
    """Secret endpoint - checking environment variables"""
    if key == SECRET_KEY:
        return {
            "flag": f"LAB2_SUCCESS_{OWNER.upper()}",
            "message": "The secret key is correct!",
        }
    return {
        "error": "The secret key is incorrect",
        "hint": "Check the APP_SECRET environment variable",
    }


WEATHER_CODES: dict[int, str] = {
    0: "☀️ Ясно", 1: "🌤 Малооблачно", 2: "⛅ Переменная облачность",
    3: "☁️ Пасмурно", 45: "🌫 Туман", 48: "🌫 Изморозь",
    51: "🌦 Лёгкая морось", 53: "🌦 Морось", 55: "🌧 Сильная морось",
    61: "🌧 Небольшой дождь", 63: "🌧 Дождь", 65: "🌧 Сильный дождь",
    71: "🌨 Небольшой снег", 73: "🌨 Снег", 75: "❄️ Сильный снег",
    80: "🌦 Ливень", 81: "🌧 Сильный ливень", 82: "⛈ Штормовой ливень",
    95: "⛈ Гроза", 96: "⛈ Гроза с градом", 99: "⛈ Сильная гроза с градом",
}


@app.get("/weather/{city}")
async def weather(city: str):
    cache_key = f"weather:{OWNER}:{city.lower()}"
    try:
        if redis_client is not None:
            cached = await redis_client.get(cache_key)
            if cached is not None:
                result = json.loads(cached)
                result["source"] = "cache"
                return result

        async with httpx.AsyncClient(timeout=5.0) as client:
            geo_resp = await client.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": city, "count": 1, "language": "ru"},
            )
            geo_data = geo_resp.json()

            if not geo_data.get("results"):
                return {"error": f"City «{city}» not found"}

            location = geo_data["results"][0]
            lat = location["latitude"]
            lon = location["longitude"]
            city_name = location.get("name", city)
            country = location.get("country", "")

            weather_resp = await client.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "current": "temperature_2m,relative_humidity_2m,wind_speed_10m,weather_code",
                },
            )
            weather_data = weather_resp.json()["current"]

            code = weather_data.get("weather_code", -1)

            result = {
                "city": city_name,
                "country": country,
                "coordinates": {"lat": lat, "lon": lon},
                "temperature_c": weather_data["temperature_2m"],
                "humidity_pct": weather_data["relative_humidity_2m"],
                "wind_km_h": weather_data["wind_speed_10m"],
                "condition": WEATHER_CODES.get(code, f"Code {code}"),
            }
            result["source"] = "api"
            if redis_client is not None:
                await redis_client.setex(cache_key, CACHE_TTL, json.dumps(result))
            return result
    except Exception as e:
        return {"error": f"Failed to get weather: {type(e).__name__}: {e}"}


@app.get("/cache/stats")
async def cache_stats():
    prefix = f"weather:{OWNER}:"
    keys = await redis_client.keys(f"{prefix}*") if redis_client is not None else []
    return {
        "owner": OWNER,
        "ttl_seconds": CACHE_TTL,
        "cached_count": len(keys),
        "cached_cities": sorted(key.removeprefix(prefix) for key in keys),
    }


@app.post("/notes")
async def create_note(note: Note):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO notes (text) VALUES (%s) RETURNING id",
                (note.text,)
            )
            note_id = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM notes")
            total = cur.fetchone()[0]
    return {"status": "saved", "note_id": note_id, "total": total}


@app.get("/notes")
async def list_notes():
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT text FROM notes ORDER BY id")
            notes = [row[0] for row in cur.fetchall()]
    return {"notes": notes, "count": len(notes)}
