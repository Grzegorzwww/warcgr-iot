from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import aiosqlite

from portal.device_types import DEFAULT_DEVICE_TYPE


BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"

# Osobna baza – nie dotyka data/iot.db używanej przez iot.warcgr.pl
DB_PATH = DATA_DIR / "portal.db"

SESSION_DAYS = 30
READINGS_RETENTION_DAYS = 7


def _now() -> datetime:
    return datetime.now(timezone.utc)


@asynccontextmanager
async def _db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        yield db


async def _ensure_column(db, table: str, column: str, ddl: str):
    cursor = await db.execute(f"PRAGMA table_info({table})")
    columns = [row[1] for row in await cursor.fetchall()]
    await cursor.close()

    if column not in columns:
        await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


async def _migrate_probe_devices(db):
    """Dawne typy "solar"/"sondy" (2 czujniki temp.) -> "woda" z sensor_count = 2.

    Metryki (temp1/temp2) i nazwy sond zostają bez zmian.
    """
    await db.execute(
        "UPDATE devices SET device_type = 'woda', sensor_count = 2 "
        "WHERE device_type IN ('solar', 'sondy')"
    )


async def init_db():
    async with _db() as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_hash TEXT NOT NULL UNIQUE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at TEXT NOT NULL
            )
        """)

        await db.execute(f"""
            CREATE TABLE IF NOT EXISTS devices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                token TEXT NOT NULL UNIQUE,
                device_type TEXT NOT NULL DEFAULT '{DEFAULT_DEVICE_TYPE}',
                created_at TEXT NOT NULL
            )
        """)

        # Migracja: baza założona przed wprowadzeniem typów czujników nie ma
        # jeszcze tej kolumny – dogrywamy ją, żeby nie zepsuć istniejących danych.
        await _ensure_column(db, "devices", "device_type", f"TEXT NOT NULL DEFAULT '{DEFAULT_DEVICE_TYPE}'")
        # Cena za kWh ustawiana przez użytkownika (NULL = nie podano)
        await _ensure_column(db, "devices", "price_per_kwh", "REAL")
        # Własne nazwy czujników jako JSON {metryka: nazwa} (NULL = nazwy domyślne)
        await _ensure_column(db, "devices", "sensor_names", "TEXT")
        # Liczba czujników temperatury w urządzeniu (1 lub 2; tylko typ "woda")
        await _ensure_column(db, "devices", "sensor_count", "INTEGER NOT NULL DEFAULT 1")


        await db.execute("""
            CREATE TABLE IF NOT EXISTS readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                timestamp TEXT NOT NULL,
                metric TEXT NOT NULL,
                value REAL NOT NULL
            )
        """)

        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_readings_device_metric_ts
            ON readings(device_id, metric, timestamp)
        """)

        await _migrate_probe_devices(db)

        await db.commit()


# ---------- Użytkownicy i sesje ----------

async def create_user(email: str, password_hash: str):
    """Zwraca id nowego użytkownika albo None, gdy e-mail jest już zajęty."""
    try:
        async with _db() as db:
            cursor = await db.execute(
                "INSERT INTO users (email, password_hash, created_at) VALUES (?, ?, ?)",
                (email, password_hash, _now().isoformat()),
            )
            await db.commit()

            return cursor.lastrowid
    except aiosqlite.IntegrityError:
        return None


async def get_user_by_email(email: str):
    async with _db() as db:
        cursor = await db.execute(
            "SELECT id, email, password_hash FROM users WHERE email = ?",
            (email,),
        )
        row = await cursor.fetchone()
        await cursor.close()

    if row is None:
        return None

    return {"id": row[0], "email": row[1], "password_hash": row[2]}


async def create_session(user_id: int, token_hash: str):
    expires = _now() + timedelta(days=SESSION_DAYS)

    async with _db() as db:
        await db.execute(
            "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
            (token_hash, user_id, expires.isoformat()),
        )
        await db.commit()


async def get_session_user(token_hash: str):
    async with _db() as db:
        cursor = await db.execute(
            """
            SELECT users.id, users.email
            FROM sessions
            JOIN users ON users.id = sessions.user_id
            WHERE sessions.token_hash = ?
              AND sessions.expires_at > ?
            """,
            (token_hash, _now().isoformat()),
        )
        row = await cursor.fetchone()
        await cursor.close()

    if row is None:
        return None

    return {"id": row[0], "email": row[1]}


async def delete_session(token_hash: str):
    async with _db() as db:
        await db.execute(
            "DELETE FROM sessions WHERE token_hash = ?",
            (token_hash,),
        )
        await db.commit()


# ---------- Urządzenia ----------

_DEVICE_COLUMNS = "id, name, token, device_type, created_at, price_per_kwh, sensor_names, sensor_count"


def _load_sensor_names(raw) -> dict:
    if not raw:
        return {}

    try:
        names = json.loads(raw)
    except ValueError:
        return {}

    if not isinstance(names, dict):
        return {}

    return {str(k): str(v) for k, v in names.items()}


def _device_row(row) -> dict:
    return {
        "id": row[0],
        "name": row[1],
        "token": row[2],
        "device_type": row[3],
        "created_at": row[4],
        "price_per_kwh": row[5],
        "sensor_names": _load_sensor_names(row[6]),
        "sensor_count": row[7],
    }


async def list_devices(user_id: int):
    async with _db() as db:
        cursor = await db.execute(
            f"""
            SELECT {_DEVICE_COLUMNS}
            FROM devices
            WHERE user_id = ?
            ORDER BY id
            """,
            (user_id,),
        )
        rows = await cursor.fetchall()
        await cursor.close()

    return [_device_row(r) for r in rows]


async def get_device(user_id: int, device_id: int):
    async with _db() as db:
        cursor = await db.execute(
            f"""
            SELECT {_DEVICE_COLUMNS}
            FROM devices
            WHERE id = ? AND user_id = ?
            """,
            (device_id, user_id),
        )
        row = await cursor.fetchone()
        await cursor.close()

    if row is None:
        return None

    return _device_row(row)


async def update_device(user_id: int, device_id: int, changes: dict):
    """Zmienia nazwę, cenę i/lub nazwy czujników. Zwraca zaktualizowane urządzenie albo None."""
    allowed = {"name", "price_per_kwh", "sensor_names", "sensor_count"}
    fields = [key for key in changes if key in allowed]

    def stored(key):
        value = changes[key]

        if key == "sensor_names":
            return json.dumps(value, ensure_ascii=False) if value else None

        return value

    if fields:
        assignments = ", ".join(f"{key} = ?" for key in fields)

        async with _db() as db:
            await db.execute(
                f"UPDATE devices SET {assignments} WHERE id = ? AND user_id = ?",
                (*[stored(key) for key in fields], device_id, user_id),
            )
            await db.commit()

    return await get_device(user_id, device_id)


async def update_device_sensor_count(device_id: int, sensor_count: int):
    async with _db() as db:
        await db.execute(
            "UPDATE devices SET sensor_count = ? WHERE id = ?",
            (sensor_count, device_id),
        )
        await db.commit()


async def count_devices(user_id: int) -> int:
    async with _db() as db:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM devices WHERE user_id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()

    return row[0]


async def create_device(user_id: int, name: str, token: str, device_type: str, sensor_count: int = 1):
    created_at = _now().isoformat()

    async with _db() as db:
        cursor = await db.execute(
            "INSERT INTO devices (user_id, name, token, device_type, created_at, sensor_count) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, name, token, device_type, created_at, sensor_count),
        )
        await db.commit()

        device_id = cursor.lastrowid

    return {
        "id": device_id,
        "name": name,
        "token": token,
        "device_type": device_type,
        "created_at": created_at,
        "price_per_kwh": None,
        "sensor_names": {},
        "sensor_count": sensor_count,
    }


async def delete_device(user_id: int, device_id: int):
    """Zwraca token usuniętego urządzenia albo None, gdy nie należy do użytkownika."""
    device = await get_device(user_id, device_id)

    if device is None:
        return None

    async with _db() as db:
        await db.execute(
            "DELETE FROM devices WHERE id = ? AND user_id = ?",
            (device_id, user_id),
        )
        await db.commit()

    return device["token"]


async def load_all_tokens():
    async with _db() as db:
        cursor = await db.execute("SELECT token, id, device_type FROM devices")
        rows = await cursor.fetchall()
        await cursor.close()

    return {
        token: {"device_id": device_id, "device_type": device_type}
        for token, device_id, device_type in rows
    }


async def load_last_seen():
    """token -> czas ostatniego zapisanego odczytu (epoch s); odtwarza stan po restarcie."""
    async with _db() as db:
        cursor = await db.execute(
            """
            SELECT token, (SELECT MAX(timestamp) FROM readings WHERE device_id = devices.id)
            FROM devices
            """
        )
        rows = await cursor.fetchall()
        await cursor.close()

    return {
        token: datetime.fromisoformat(ts).timestamp()
        for token, ts in rows
        if ts is not None
    }


# ---------- Pomiary ----------

async def save_reading(device_id: int, metric: str, value: float):
    async with _db() as db:
        await db.execute(
            "INSERT INTO readings (device_id, timestamp, metric, value) VALUES (?, ?, ?, ?)",
            (device_id, _now().isoformat(), metric, value),
        )
        await db.commit()


async def get_readings(device_id: int, metric: str, since: datetime):
    async with _db() as db:
        cursor = await db.execute(
            """
            SELECT timestamp, value
            FROM readings
            WHERE device_id = ?
              AND metric = ?
              AND timestamp >= ?
            ORDER BY timestamp ASC
            """,
            (device_id, metric, since.isoformat()),
        )
        rows = await cursor.fetchall()
        await cursor.close()

    return [{"timestamp": ts, "value": value} for ts, value in rows]


async def get_hourly_last(device_id: int, metric: str, since: datetime):
    """Ostatni odczyt z każdej godziny (UTC) – wystarcza do liczenia zużycia z licznika."""
    async with _db() as db:
        # SQLite: przy MAX() pozostałe kolumny pochodzą z wiersza z maksimum
        cursor = await db.execute(
            """
            SELECT MAX(timestamp), value
            FROM readings
            WHERE device_id = ?
              AND metric = ?
              AND timestamp >= ?
            GROUP BY substr(timestamp, 1, 13)
            ORDER BY 1
            """,
            (device_id, metric, since.isoformat()),
        )
        rows = await cursor.fetchall()
        await cursor.close()

    return [{"timestamp": ts, "value": value} for ts, value in rows]


async def get_stats(device_id: int, metric: str, since: datetime):
    async with _db() as db:
        cursor = await db.execute(
            """
            SELECT COUNT(*), MIN(value), AVG(value), MAX(value)
            FROM readings
            WHERE device_id = ?
              AND metric = ?
              AND timestamp >= ?
            """,
            (device_id, metric, since.isoformat()),
        )
        row = await cursor.fetchone()
        await cursor.close()

    return {"count": row[0], "min": row[1], "avg": row[2], "max": row[3]}


async def cleanup():
    now = _now()
    cutoff = now - timedelta(days=READINGS_RETENTION_DAYS)

    async with _db() as db:
        await db.execute(
            "DELETE FROM readings WHERE timestamp < ?",
            (cutoff.isoformat(),),
        )
        await db.execute(
            "DELETE FROM sessions WHERE expires_at < ?",
            (now.isoformat(),),
        )
        await db.commit()
