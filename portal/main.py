import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv
from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from portal import db, ingest
from portal.device_types import DEVICE_TYPES
from portal.security import (
    DUMMY_HASH,
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    Throttle,
    hash_password,
    hash_session_token,
    new_device_token,
    new_session_token,
    normalize_email,
    verify_password,
)
from portal.stats import (
    daily_consumption,
    downsample,
    hourly_consumption,
    probe_difference,
    probe_stats,
    temperature_trend,
)


load_dotenv()

# Za Cloudflare Tunnel (HTTPS) ciasteczko ma być Secure.
# Do testów lokalnych po http ustaw PORTAL_COOKIE_SECURE=0.
COOKIE_SECURE = os.getenv("PORTAL_COOKIE_SECURE", "1") != "0"
COOKIE_NAME = "portal_session"
CSRF_HEADER_VALUE = "warcgr-portal"

MAX_DEVICES_PER_USER = 10

# Granice dni w podsumowaniach licznika liczymy w czasie polskim
try:
    LOCAL_TZ = ZoneInfo("Europe/Warsaw")
except ZoneInfoNotFoundError:
    LOCAL_TZ = timezone.utc

SUMMARY_DAYS = 7

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"

login_ip_throttle = Throttle(limit=20, window_seconds=300)
login_email_throttle = Throttle(limit=8, window_seconds=300)
register_throttle = Throttle(limit=5, window_seconds=3600)


async def cleanup_loop():
    while True:
        await asyncio.sleep(3600)

        try:
            await db.cleanup()
        except Exception as error:
            print("Portal cleanup error:", error)

        for throttle in (login_ip_throttle, login_email_throttle, register_throttle):
            throttle.prune()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init_db()
    await db.cleanup()

    ingest.set_known_tokens(await db.load_all_tokens())
    ingest.last_seen.update(await db.load_last_seen())
    ingest.start_mqtt_thread(asyncio.get_running_loop())

    task = asyncio.create_task(cleanup_loop())

    yield

    task.cancel()


# Serwis publiczny – bez /docs i /openapi.json
app = FastAPI(
    title="warcgr-portal",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)

    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'none'; "
        "form-action 'self'"
    )

    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"

    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"

    return response


app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


@app.get("/")
async def root():
    version = int(max(p.stat().st_mtime for p in WEB_DIR.iterdir()))
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")

    return HTMLResponse(html.replace("__V__", str(version)))


# ---------- Pomocnicze ----------

def client_ip(request: Request) -> str:
    # Serwis stoi za Cloudflare Tunnel, który ustawia ten nagłówek
    return (
        request.headers.get("cf-connecting-ip")
        or (request.client.host if request.client else "unknown")
    )


def require_csrf(x_requested_with: str = Header(default="")):
    # Dodatkowa ochrona przed CSRF obok SameSite=Lax: żądania zmieniające stan
    # muszą mieć własny nagłówek, którego nie wyślą formularze z obcych stron.
    if x_requested_with != CSRF_HEADER_VALUE:
        raise HTTPException(status_code=403, detail="Brak nagłówka zabezpieczającego")


async def current_user(
    session: Optional[str] = Cookie(default=None, alias=COOKIE_NAME),
):
    if not session:
        raise HTTPException(status_code=401, detail="Wymagane logowanie")

    user = await db.get_session_user(hash_session_token(session))

    if user is None:
        raise HTTPException(status_code=401, detail="Sesja wygasła")

    return user


async def start_session(response: Response, user_id: int):
    token = new_session_token()

    await db.create_session(user_id, hash_session_token(token))

    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=db.SESSION_DAYS * 86400,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
        path="/",
    )


def device_view(device: dict) -> dict:
    token = device["token"]
    type_config = DEVICE_TYPES.get(device["device_type"], {})

    return {
        **device,
        "online": ingest.is_online(token),
        "last_seen": ingest.last_seen.get(token),
        "latest": ingest.latest.get(token, {}),
        # ile sekund temu przyszedł każdy odczyt (liczone na serwerze – niezależne od zegara przeglądarki)
        "latest_age_s": ingest.latest_age(token),
        "online_timeout_s": ingest.online_timeout(device["device_type"]),
        # nazwy czujników mają sens tylko przy więcej niż jednym czujniku
        "sensor_defaults": type_config.get("sensors", {}) if device.get("sensor_count", 1) > 1 else {},
        "type_label": type_config.get("label", device["device_type"]),
    }


MAX_SENSOR_NAME_LENGTH = 24


def clean_sensor_names(device_type: str, current: dict, updates: dict) -> dict:
    """Scala własne nazwy czujników. Pusta nazwa = powrót do domyślnej. Błąd -> ValueError."""
    sensors = DEVICE_TYPES.get(device_type, {}).get("sensors", {})

    if not sensors:
        raise ValueError("Ten typ urządzenia nie ma nazwanych czujników")

    names = {k: v for k, v in current.items() if k in sensors}

    for metric, name in updates.items():
        if metric not in sensors:
            raise ValueError("Nieznany czujnik")

        name = (name or "").strip()

        if len(name) > MAX_SENSOR_NAME_LENGTH:
            raise ValueError(f"Nazwa czujnika jest za długa (limit: {MAX_SENSOR_NAME_LENGTH} znaki)")

        if name and name != sensors[metric]:
            names[metric] = name
        else:
            names.pop(metric, None)

    return names


# ---------- Konta ----------

class Credentials(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=MAX_PASSWORD_LENGTH)


@app.post("/api/register", dependencies=[Depends(require_csrf)])
async def register(creds: Credentials, request: Request, response: Response):
    if not register_throttle.allow(client_ip(request)):
        raise HTTPException(status_code=429, detail="Zbyt wiele prób, spróbuj później")

    email = normalize_email(creds.email)

    if email is None:
        raise HTTPException(status_code=400, detail="Nieprawidłowy adres e-mail")

    if len(creds.password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Hasło musi mieć co najmniej {MIN_PASSWORD_LENGTH} znaków",
        )

    password_hash = await asyncio.to_thread(hash_password, creds.password)
    user_id = await db.create_user(email, password_hash)

    if user_id is None:
        raise HTTPException(status_code=409, detail="Konto z tym adresem już istnieje")

    await start_session(response, user_id)

    return {"email": email}


@app.post("/api/login", dependencies=[Depends(require_csrf)])
async def login(creds: Credentials, request: Request, response: Response):
    email = normalize_email(creds.email)

    if (
        not login_ip_throttle.allow(client_ip(request))
        or not login_email_throttle.allow(email or creds.email.strip().lower())
    ):
        raise HTTPException(status_code=429, detail="Zbyt wiele prób, spróbuj później")

    user = await db.get_user_by_email(email) if email else None

    # Weryfikujemy zawsze (także dla nieistniejącego konta), żeby czas odpowiedzi
    # nie zdradzał, czy taki e-mail jest zarejestrowany
    stored = user["password_hash"] if user else DUMMY_HASH
    valid = await asyncio.to_thread(verify_password, creds.password, stored)

    if user is None or not valid:
        raise HTTPException(status_code=401, detail="Nieprawidłowy e-mail lub hasło")

    await start_session(response, user["id"])

    return {"email": user["email"]}


@app.post("/api/logout", dependencies=[Depends(require_csrf)])
async def logout(
    response: Response,
    session: Optional[str] = Cookie(default=None, alias=COOKIE_NAME),
):
    if session:
        await db.delete_session(hash_session_token(session))

    response.delete_cookie(COOKIE_NAME, path="/")

    return {"ok": True}


@app.get("/api/me")
async def me(user: dict = Depends(current_user)):
    return {"email": user["email"]}


# ---------- Urządzenia ----------

class DeviceCreate(BaseModel):
    name: str = Field(max_length=40)
    # Wymagane celowo: brak pola nie może po cichu oznaczać typu "prad"
    # (np. stary, zbuforowany frontend sprzed dodania wyboru typu).
    device_type: str = Field(max_length=20)
    # Liczba czujników temperatury (tylko typ "woda": 1 lub 2)
    sensor_count: int = Field(default=1, ge=1, le=2)


class DeviceUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=40)
    # null = usuń cenę
    price_per_kwh: Optional[float] = Field(default=None, ge=0, le=100)
    # {metryka: nazwa}; pusta nazwa = nazwa domyślna ("Czujnik 1" itd.)
    sensor_names: Optional[dict[str, Optional[str]]] = Field(default=None, max_length=10)
    sensor_count: Optional[int] = Field(default=None, ge=1, le=2)


@app.get("/api/devices")
async def list_devices(user: dict = Depends(current_user)):
    devices = await db.list_devices(user["id"])

    return [device_view(d) for d in devices]


@app.post("/api/devices", dependencies=[Depends(require_csrf)])
async def add_device(body: DeviceCreate, user: dict = Depends(current_user)):
    name = body.name.strip()

    if not name:
        raise HTTPException(status_code=400, detail="Podaj nazwę urządzenia")

    if body.device_type not in DEVICE_TYPES:
        raise HTTPException(status_code=400, detail="Nieznany typ czujnika")

    if body.sensor_count > DEVICE_TYPES[body.device_type].get("max_sensors", 1):
        raise HTTPException(status_code=400, detail="Ten typ urządzenia ma tylko jeden czujnik")

    if await db.count_devices(user["id"]) >= MAX_DEVICES_PER_USER:
        raise HTTPException(
            status_code=400,
            detail=f"Maksymalna liczba urządzeń: {MAX_DEVICES_PER_USER}",
        )

    device = await db.create_device(
        user["id"], name, new_device_token(), body.device_type, body.sensor_count,
    )
    ingest.register_token(device["token"], device["id"], device["device_type"])

    return device_view(device)


@app.delete("/api/devices/{device_id}", dependencies=[Depends(require_csrf)])
async def remove_device(device_id: int, user: dict = Depends(current_user)):
    token = await db.delete_device(user["id"], device_id)

    if token is None:
        raise HTTPException(status_code=404, detail="Nie znaleziono urządzenia")

    ingest.forget_token(token)

    return {"ok": True}


async def owned_device(device_id: int, user: dict) -> dict:
    device = await db.get_device(user["id"], device_id)

    if device is None:
        raise HTTPException(status_code=404, detail="Nie znaleziono urządzenia")

    return device


@app.patch("/api/devices/{device_id}", dependencies=[Depends(require_csrf)])
async def update_device(device_id: int, body: DeviceUpdate, user: dict = Depends(current_user)):
    current = await owned_device(device_id, user)

    changes = {}

    if "name" in body.model_fields_set:
        name = (body.name or "").strip()

        if not name:
            raise HTTPException(status_code=400, detail="Podaj nazwę urządzenia")

        changes["name"] = name

    if "price_per_kwh" in body.model_fields_set:
        changes["price_per_kwh"] = body.price_per_kwh

    if "sensor_count" in body.model_fields_set and body.sensor_count is not None:
        max_sensors = DEVICE_TYPES.get(current["device_type"], {}).get("max_sensors", 1)

        if body.sensor_count > max_sensors:
            raise HTTPException(status_code=400, detail="Ten typ urządzenia ma tylko jeden czujnik")

        changes["sensor_count"] = body.sensor_count

    if "sensor_names" in body.model_fields_set and body.sensor_names is not None:
        try:
            changes["sensor_names"] = clean_sensor_names(
                current["device_type"], current.get("sensor_names") or {}, body.sensor_names,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error))

    device = await db.update_device(user["id"], device_id, changes)

    if device is None:
        raise HTTPException(status_code=404, detail="Nie znaleziono urządzenia")

    return device_view(device)


@app.get("/api/devices/{device_id}/history")
async def history(
    device_id: int,
    metric: str,
    hours: int = 24,
    max_points: int = 300,
    user: dict = Depends(current_user),
):
    device = await owned_device(device_id, user)
    type_config = DEVICE_TYPES.get(device["device_type"])

    if type_config is None or metric not in type_config["history_metrics"]:
        raise HTTPException(status_code=400, detail="Nieznana metryka")

    if hours < 1 or hours > 168:
        raise HTTPException(status_code=400, detail="hours must be between 1 and 168")

    if max_points < 10 or max_points > 2000:
        raise HTTPException(status_code=400, detail="max_points must be between 10 and 2000")

    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    data = await db.get_readings(device_id, metric, since)

    return {"metric": metric, "hours": hours, "data": downsample(data, max_points)}


@app.get("/api/devices/{device_id}/hourly")
async def hourly(
    device_id: int,
    hours: int = 24,
    user: dict = Depends(current_user),
):
    device = await owned_device(device_id, user)
    type_config = DEVICE_TYPES.get(device["device_type"])
    hourly_metric = type_config.get("hourly_metric") if type_config else None

    if hourly_metric is None:
        raise HTTPException(status_code=400, detail="Niedostępne dla tego typu czujnika")

    if hours < 1 or hours > 168:
        raise HTTPException(status_code=400, detail="hours must be between 1 and 168")

    # +2h zapasu: potrzebny ostatni odczyt sprzed pierwszej godziny okna
    since = datetime.now(timezone.utc) - timedelta(hours=hours + 2)
    rows = await db.get_readings(device_id, hourly_metric, since)

    return {"hours": hours, "data": hourly_consumption(rows, hours)}


def _rounded(value, digits: int):
    return round(value, digits) if value is not None else None


async def energy_summary(device: dict, now: datetime) -> dict:
    today = now.astimezone(LOCAL_TZ).date()
    first_day = today - timedelta(days=SUMMARY_DAYS - 1)
    # Godzina zapasu: potrzebny ostatni odczyt sprzed północy pierwszego dnia
    since = datetime.combine(first_day, time(0), tzinfo=LOCAL_TZ) - timedelta(hours=1)

    rows = await db.get_hourly_last(device["id"], "kwh", since)
    days = daily_consumption(rows, LOCAL_TZ, SUMMARY_DAYS, now)

    full_days = [d["kwh"] for d in days if d["complete"]]
    avg_daily = sum(full_days) / len(full_days) if full_days else None

    # Pobór w tle: średni pobór w najspokojniejszej godzinie ostatniej doby
    recent = [r for r in rows if datetime.fromisoformat(r["timestamp"]) >= now - timedelta(hours=26)]
    hourly = hourly_consumption(recent, 24)
    base_load_w = min(h["kwh"] for h in hourly) * 1000 if len(hourly) >= 6 else None

    power = await db.get_stats(device["id"], "power_w", now - timedelta(hours=24))

    return {
        "device_type": "prad",
        "days": days,
        "today_kwh": days[-1]["kwh"],
        "yesterday_kwh": days[-2]["kwh"],
        "avg_daily_kwh": _rounded(avg_daily, 3),
        "month_forecast_kwh": _rounded(avg_daily * 30 if avg_daily is not None else None, 1),
        "base_load_w": _rounded(base_load_w, 0),
        "power_max_24h": _rounded(power["max"], 0),
        "power_avg_24h": _rounded(power["avg"], 0),
        "price_per_kwh": device.get("price_per_kwh"),
    }


async def probes_summary(device: dict, now: datetime, hours: int) -> dict:
    since = now - timedelta(hours=hours)
    rows = {
        metric: await db.get_readings(device["id"], metric, since)
        for metric in ("temp1", "temp2")
    }

    return {
        "device_type": "woda",
        "sensor_count": 2,
        "hours": hours,
        "probes": {metric: probe_stats(rows[metric], now) for metric in rows},
        "diff": probe_difference(rows["temp1"], rows["temp2"]),
    }


async def water_summary(device: dict, now: datetime, hours: int) -> dict:
    stats = await db.get_stats(device["id"], "temperatura", now - timedelta(hours=hours))
    recent = await db.get_readings(device["id"], "temperatura", now - timedelta(minutes=30))

    return {
        "device_type": "woda",
        "hours": hours,
        "min": _rounded(stats["min"], 1),
        "avg": _rounded(stats["avg"], 1),
        "max": _rounded(stats["max"], 1),
        "count": stats["count"],
        "trend_per_hour": temperature_trend(recent, now),
    }


@app.get("/api/devices/{device_id}/summary")
async def summary(
    device_id: int,
    hours: int = 24,
    user: dict = Depends(current_user),
):
    device = await owned_device(device_id, user)

    if hours < 1 or hours > 168:
        raise HTTPException(status_code=400, detail="hours must be between 1 and 168")

    now = datetime.now(timezone.utc)

    if device["device_type"] == "prad":
        return await energy_summary(device, now)

    if device["device_type"] == "woda":
        if device.get("sensor_count") == 2:
            return await probes_summary(device, now, hours)

        return await water_summary(device, now, hours)

    raise HTTPException(status_code=400, detail="Niedostępne dla tego typu czujnika")
