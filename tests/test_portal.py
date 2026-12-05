import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from portal import db, ingest
from portal.main import DeviceCreate, clean_sensor_names
from pydantic import ValidationError
from portal.device_types import DEVICE_TYPES
from portal.security import (
    Throttle,
    hash_password,
    hash_session_token,
    new_device_token,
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


class SecurityTests(unittest.TestCase):
    def test_password_roundtrip(self):
        stored = hash_password("tajne-haslo-123")

        self.assertTrue(verify_password("tajne-haslo-123", stored))
        self.assertFalse(verify_password("inne-haslo", stored))
        self.assertNotIn("tajne-haslo-123", stored)

    def test_password_hashes_are_salted(self):
        self.assertNotEqual(hash_password("abc12345"), hash_password("abc12345"))

    def test_verify_rejects_malformed_hash(self):
        self.assertFalse(verify_password("x", "nie-hash"))
        self.assertFalse(verify_password("x", "bcrypt$1$2$3$aa$bb"))
        self.assertFalse(verify_password("x", "scrypt$a$b$c$zz$yy"))

    def test_normalize_email(self):
        self.assertEqual(normalize_email("  Jan.Kowalski@Gmail.com "), "jan.kowalski@gmail.com")
        self.assertIsNone(normalize_email("bez-malpy"))
        self.assertIsNone(normalize_email("a@b"))
        self.assertIsNone(normalize_email("a b@c.pl"))
        self.assertIsNone(normalize_email("a@" + "b" * 300 + ".pl"))

    def test_device_token_is_long_unique_and_mqtt_safe(self):
        tokens = {new_device_token() for _ in range(200)}

        self.assertEqual(len(tokens), 200)

        for token in tokens:
            self.assertGreaterEqual(len(token), 32)
            self.assertTrue(set(token) <= set(
                "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
            ))

    def test_session_token_hash_is_stable_and_hides_token(self):
        self.assertEqual(hash_session_token("abc"), hash_session_token("abc"))
        self.assertNotIn("abc", hash_session_token("abc"))

    def test_throttle_blocks_after_limit(self):
        throttle = Throttle(limit=3, window_seconds=60)

        self.assertTrue(all(throttle.allow("k") for _ in range(3)))
        self.assertFalse(throttle.allow("k"))
        self.assertTrue(throttle.allow("inny"))


class DeviceCreateTests(unittest.TestCase):
    def test_device_type_is_required(self):
        # Brak typu nie może po cichu dać "prad" (tak powstały błędne urządzenia)
        with self.assertRaises(ValidationError):
            DeviceCreate(name="temp")

    def test_device_type_is_kept(self):
        self.assertEqual(DeviceCreate(name="temp", device_type="woda").device_type, "woda")


class IngestTests(unittest.TestCase):
    def setUp(self):
        ingest.set_known_tokens({
            "tok123": {"device_id": 7, "device_type": "prad"},
            "tokw1": {"device_id": 9, "device_type": "woda"},
            "toks1": {"device_id": 11, "device_type": "woda"},
        })
        ingest.latest.clear()
        ingest.last_seen.clear()
        ingest.latest_at.clear()

    def test_parse_topic(self):
        self.assertEqual(ingest.parse_topic("tok123/zurzycie_pradu", "prad"), "kwh")
        self.assertEqual(ingest.parse_topic("tok123/zurzycie_pradu/kwh", "prad"), "kwh")
        self.assertEqual(ingest.parse_topic("tok123/zurzycie_pradu/power_w", "prad"), "power_w")
        self.assertIsNone(ingest.parse_topic("tok123/zurzycie_pradu/set", "prad"))
        self.assertIsNone(ingest.parse_topic("tok123/zurzycie_pradu/nieznana", "prad"))
        self.assertIsNone(ingest.parse_topic("tok123/inny/kwh", "prad"))
        self.assertIsNone(ingest.parse_topic("zurzycie_pradu", "prad"))
        self.assertIsNone(ingest.parse_topic("/zurzycie_pradu/kwh", "prad"))
        self.assertIsNone(ingest.parse_topic("a/b/zurzycie_pradu/kwh", "prad"))

        # topic należący do innego typu czujnika -> ignorowany
        self.assertIsNone(ingest.parse_topic("tokw1/zurzycie_pradu/kwh", "woda"))

    def test_parse_topic_water_sensor(self):
        self.assertEqual(ingest.parse_topic("tokw1/temperatura_wody", "woda"), "temperatura")
        self.assertEqual(ingest.parse_topic("tokw1/temperatura_wody/temperatura", "woda"), "temperatura")
        self.assertIsNone(ingest.parse_topic("tokw1/temperatura_wody/inna", "woda"))
        self.assertIsNone(ingest.parse_topic("tokw1/zurzycie_pradu", "woda"))

    def test_known_token_updates_state(self):
        result = ingest.process_message("tok123/zurzycie_pradu/power_w", " 250.5 ")

        self.assertEqual(result, (7, "prad", "power_w", 250.5))
        self.assertEqual(ingest.latest["tok123"]["power_w"], "250.5")
        self.assertTrue(ingest.is_online("tok123"))

    def test_water_sensor_updates_state(self):
        result = ingest.process_message("tokw1/temperatura_wody", "42.3")

        self.assertEqual(result, (9, "woda", "temperatura", 42.3))
        self.assertEqual(ingest.latest["tokw1"]["temperatura"], "42.3")
        self.assertTrue(ingest.is_online("tokw1"))

    def test_topic_mismatched_with_device_type_is_ignored(self):
        # Token zarejestrowany jako czujnik wody, ale publikuje na topicu prądu
        self.assertIsNone(ingest.process_message("tokw1/zurzycie_pradu/kwh", "1"))
        # i odwrotnie
        self.assertIsNone(ingest.process_message("tok123/temperatura_wody", "20"))

    def test_unknown_token_is_ignored(self):
        # W tym także własne urządzenie z iot.warcgr.pl (wesola88/zurzycie_pradu/...)
        self.assertIsNone(ingest.process_message("wesola88/zurzycie_pradu/kwh", "100"))
        self.assertIsNone(ingest.process_message("obcy/zurzycie_pradu/kwh", "100"))
        self.assertEqual(ingest.latest, {})

    def test_invalid_payloads_are_ignored(self):
        for payload in ["", "abc", "nan", "inf", "1" * 40]:
            self.assertIsNone(
                ingest.process_message("tok123/zurzycie_pradu/kwh", payload),
                payload,
            )

    def test_forget_token(self):
        ingest.process_message("tok123/zurzycie_pradu/kwh", "1")
        ingest.forget_token("tok123")

        self.assertIsNone(ingest.process_message("tok123/zurzycie_pradu/kwh", "2"))
        self.assertFalse(ingest.is_online("tok123"))

    def test_stored_metrics_match_declared_history_metrics(self):
        # Spojność konfiguracji: wszystko czego używamy do wykresów musi być zapisywane
        for config in DEVICE_TYPES.values():
            self.assertTrue(config["history_metrics"] <= config["stored_metrics"])

    def test_water_is_subscribed_with_subtopics(self):
        self.assertIn(("+/temperatura_wody", 0), ingest.SUBSCRIPTIONS)
        self.assertIn(("+/temperatura_wody/#", 0), ingest.SUBSCRIPTIONS)

    def test_parse_topic_two_probes(self):
        self.assertEqual(ingest.parse_topic("toks1/temperatura_wody/temp1", "woda"), "temp1")
        self.assertEqual(ingest.parse_topic("toks1/temperatura_wody/temp2", "woda"), "temp2")
        self.assertIsNone(ingest.parse_topic("toks1/temperatura_wody/temp3", "woda"))
        self.assertIsNone(ingest.parse_topic("toks1/zurzycie_pradu/kwh", "woda"))
        self.assertIsNone(ingest.parse_topic("tok123/temperatura_wody/temp1", "prad"))

    def test_two_probes_update_state_per_sensor(self):
        self.assertEqual(
            ingest.process_message("toks1/temperatura_wody/temp1", "47.3"),
            (11, "woda", "temp1", 47.3),
        )
        self.assertEqual(ingest.latest["toks1"], {"temp1": "47.3"})
        self.assertIn("temp1", ingest.latest_at["toks1"])
        self.assertNotIn("temp2", ingest.latest_age("toks1"))
        self.assertLess(ingest.latest_age("toks1")["temp1"], 5)
        self.assertTrue(ingest.is_online("toks1"))

        ingest.forget_token("toks1")
        self.assertNotIn("toks1", ingest.latest_at)

    def test_water_value_range(self):
        for payload in ["-10", "0", "47.3", "150", "150.0"]:
            self.assertIsNotNone(ingest.process_message("toks1/temperatura_wody/temp1", payload), payload)

        for payload in ["-10.1", "150.1", "-127", "85000", "abc", "", "nan", "inf", "47,3"]:
            self.assertIsNone(ingest.process_message("toks1/temperatura_wody/temp2", payload), payload)

        self.assertNotIn("temp2", ingest.latest["toks1"])

    def test_observed_sensor_count(self):
        self.assertEqual(ingest.observed_sensor_count("woda", "temp1"), 2)
        self.assertEqual(ingest.observed_sensor_count("woda", "temp2"), 2)
        self.assertEqual(ingest.observed_sensor_count("woda", "temperatura"), 1)
        self.assertIsNone(ingest.observed_sensor_count("prad", "kwh"))

    def test_value_range_does_not_affect_other_types(self):
        self.assertIsNotNone(ingest.process_message("tok123/zurzycie_pradu/power_w", "3500"))

    def test_retained_is_accepted(self):
        # Firmware publikuje z retain=true – takie odczyty muszą ustawiać status online
        self.assertIsNotNone(ingest.process_message("toks1/temperatura_wody/temp1", "40", retained=True))
        self.assertTrue(ingest.is_online("toks1"))
        self.assertIsNotNone(ingest.process_message("tok123/zurzycie_pradu/kwh", "1", retained=True))

    def test_online_timeout_per_type(self):
        ingest.last_seen["toks1"] = time.time() - 90
        ingest.last_seen["tok123"] = time.time() - 90

        self.assertFalse(ingest.is_online("toks1"))
        self.assertTrue(ingest.is_online("tok123"))
        self.assertEqual(ingest.online_timeout("woda"), 60)
        self.assertEqual(ingest.online_timeout("prad"), ingest.ONLINE_TIMEOUT_S)


class SensorNamesTests(unittest.TestCase):
    def test_custom_names_are_merged_and_trimmed(self):
        names = clean_sensor_names("woda", {"temp2": "Stara"}, {"temp1": "  Wejście "})

        self.assertEqual(names, {"temp1": "Wejście", "temp2": "Stara"})

    def test_empty_or_default_name_restores_default(self):
        names = clean_sensor_names("woda", {"temp1": "Wejście", "temp2": "Wyjście"},
                                   {"temp1": "", "temp2": "Sonda 2"})

        self.assertEqual(names, {})

    def test_invalid_input_is_rejected(self):
        with self.assertRaises(ValueError):
            clean_sensor_names("woda", {}, {"temp3": "x"})

        with self.assertRaises(ValueError):
            clean_sensor_names("woda", {}, {"temp1": "x" * 25})

        # licznik prądu nie ma nazwanych czujników
        with self.assertRaises(ValueError):
            clean_sensor_names("prad", {}, {"temp1": "x"})


class StatsTests(unittest.TestCase):
    def test_hourly_consumption_from_differences(self):
        rows = [
            {"timestamp": "2026-10-16T10:05:00+00:00", "value": 100.0},
            {"timestamp": "2026-10-16T10:55:00+00:00", "value": 100.5},
            {"timestamp": "2026-10-16T11:30:00+00:00", "value": 101.2},
            {"timestamp": "2026-10-16T12:10:00+00:00", "value": 101.7},
        ]

        result = hourly_consumption(rows, 24)

        self.assertEqual([r["kwh"] for r in result], [0.7, 0.5])

    def test_hourly_consumption_skips_gaps_and_resets(self):
        rows = [
            {"timestamp": "2026-10-16T08:00:00+00:00", "value": 100.0},
            {"timestamp": "2026-10-16T11:00:00+00:00", "value": 103.0},
            {"timestamp": "2026-10-16T12:00:00+00:00", "value": 0.0},
        ]

        result = hourly_consumption(rows, 24)

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["kwh"], 0.0)

    def test_downsample(self):
        data = [{"timestamp": str(i), "value": float(i)} for i in range(1000)]

        self.assertLessEqual(len(downsample(data, 100)), 100)
        self.assertEqual(downsample(data[:5], 100), data[:5])

    def test_daily_consumption_sums_per_local_day(self):
        tz = ZoneInfo("Europe/Warsaw")
        now = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)
        rows = [
            # 14.10 23:30 czasu polskiego (21:30 UTC) – odczyt bazowy
            {"timestamp": "2026-10-14T21:30:00+00:00", "value": 100.0},
            # 15.10 00:30 czasu polskiego – już 15.10
            {"timestamp": "2026-10-14T22:30:00+00:00", "value": 100.5},
            {"timestamp": "2026-10-15T20:00:00+00:00", "value": 104.0},
            # przerwa w danych – energia nie może zginąć
            {"timestamp": "2026-10-16T06:00:00+00:00", "value": 105.0},
            # ręczna zmiana stanu licznika – pomijana
            {"timestamp": "2026-10-16T07:00:00+00:00", "value": 9000.0},
            {"timestamp": "2026-10-16T08:00:00+00:00", "value": 9000.4},
        ]

        days = daily_consumption(rows, tz, 3, now)

        self.assertEqual([d["date"] for d in days], ["2026-10-14", "2026-10-15", "2026-10-16"])
        self.assertIsNone(days[0]["kwh"])
        self.assertEqual(days[1]["kwh"], 4.0)
        self.assertEqual(days[2]["kwh"], 1.4)
        self.assertTrue(days[1]["complete"])
        self.assertFalse(days[2]["complete"])

    def test_daily_consumption_ignores_counter_decrease(self):
        now = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)
        rows = [
            {"timestamp": "2026-10-16T08:00:00+00:00", "value": 50.0},
            {"timestamp": "2026-10-16T09:00:00+00:00", "value": 10.0},
            {"timestamp": "2026-10-16T10:00:00+00:00", "value": 10.5},
        ]

        days = daily_consumption(rows, timezone.utc, 1, now)

        self.assertEqual(days[0]["kwh"], 0.5)

    def test_temperature_trend(self):
        now = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)
        rows = [
            {"timestamp": (now - timedelta(minutes=m)).isoformat(), "value": 50.0 - m / 10}
            for m in (60, 20, 15, 10, 5, 0)
        ]

        # 0,1 °C na minutę = 6 °C/h; odczyt sprzed godziny jest poza oknem
        self.assertEqual(temperature_trend(rows, now), 6.0)
        self.assertIsNone(temperature_trend(rows[:2], now))

    def test_probe_stats(self):
        now = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
        rows = [
            {"timestamp": "2026-05-01T08:00:00+00:00", "value": 20.0},
            {"timestamp": "2026-05-01T10:00:00+00:00", "value": 41.26},
            {"timestamp": "2026-05-01T11:00:00+00:00", "value": 30.0},
        ]
        stats = probe_stats(rows, now)

        self.assertEqual(stats["count"], 3)
        self.assertEqual(stats["min"], 20.0)
        self.assertEqual(stats["min_at"], "2026-05-01T08:00:00+00:00")
        self.assertEqual(stats["max"], 41.3)
        self.assertEqual(stats["max_at"], "2026-05-01T10:00:00+00:00")
        self.assertEqual(stats["avg"], 30.4)
        self.assertIsNone(probe_stats([], now)["max"])

    def test_probe_difference_pairs_by_minute(self):
        a = [
            {"timestamp": "2026-05-01T10:00:01+00:00", "value": 50.0},
            {"timestamp": "2026-05-01T10:01:01+00:00", "value": 60.0},
            {"timestamp": "2026-05-01T10:02:01+00:00", "value": 99.0},
        ]
        b = [
            {"timestamp": "2026-05-01T10:00:02+00:00", "value": 40.0},
            {"timestamp": "2026-05-01T10:01:02+00:00", "value": 65.0},
        ]
        diff = probe_difference(a, b)

        self.assertEqual(diff["count"], 2)
        self.assertEqual(diff["avg"], 2.5)
        self.assertEqual(diff["max_abs"], 10.0)
        self.assertEqual(diff["max_abs_at"], "2026-05-01T10:00")
        self.assertIsNone(probe_difference(a, [])["avg"])


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.original_path = db.DB_PATH
        db.DB_PATH = Path(self.tmp.name) / "portal.db"

        await db.init_db()

    async def asyncTearDown(self):
        db.DB_PATH = self.original_path
        self.tmp.cleanup()

    async def test_duplicate_email_is_rejected(self):
        self.assertIsNotNone(await db.create_user("a@b.pl", "hash"))
        self.assertIsNone(await db.create_user("a@b.pl", "hash2"))

    async def test_session_lifecycle(self):
        user_id = await db.create_user("a@b.pl", "hash")
        token_hash = hash_session_token("sekret")

        await db.create_session(user_id, token_hash)

        user = await db.get_session_user(token_hash)
        self.assertEqual(user["email"], "a@b.pl")
        self.assertIsNone(await db.get_session_user(hash_session_token("zly")))

        await db.delete_session(token_hash)
        self.assertIsNone(await db.get_session_user(token_hash))

    async def test_users_cannot_access_foreign_devices(self):
        alice = await db.create_user("alice@x.pl", "h")
        bob = await db.create_user("bob@x.pl", "h")
        device = await db.create_device(alice, "Garaż", "tok-alice", "prad")

        self.assertIsNotNone(await db.get_device(alice, device["id"]))
        self.assertIsNone(await db.get_device(bob, device["id"]))
        self.assertIsNone(await db.delete_device(bob, device["id"]))
        self.assertEqual(await db.list_devices(bob), [])
        self.assertEqual(await db.count_devices(alice), 1)

    async def test_delete_device_removes_readings(self):
        user = await db.create_user("a@b.pl", "h")
        device = await db.create_device(user, "Licznik", "tok1", "prad")

        await db.save_reading(device["id"], "kwh", 12.5)
        since = datetime.now(timezone.utc) - timedelta(hours=1)
        self.assertEqual(len(await db.get_readings(device["id"], "kwh", since)), 1)

        self.assertEqual(await db.delete_device(user, device["id"]), "tok1")
        self.assertEqual(await db.get_readings(device["id"], "kwh", since), [])
        self.assertEqual(await db.load_all_tokens(), {})

    async def test_cleanup_removes_old_readings(self):
        user = await db.create_user("a@b.pl", "h")
        device = await db.create_device(user, "Licznik", "tok1", "prad")

        async with db._db() as conn:
            old = datetime.now(timezone.utc) - timedelta(days=30)
            await conn.execute(
                "INSERT INTO readings (device_id, timestamp, metric, value) VALUES (?, ?, 'kwh', 1)",
                (device["id"], old.isoformat()),
            )
            await conn.commit()

        await db.save_reading(device["id"], "kwh", 2.0)
        await db.cleanup()

        since = datetime.now(timezone.utc) - timedelta(days=60)
        rows = await db.get_readings(device["id"], "kwh", since)

        self.assertEqual([r["value"] for r in rows], [2.0])

    async def test_create_device_stores_device_type(self):
        user = await db.create_user("a@b.pl", "h")
        device = await db.create_device(user, "Czujnik wody", "tokw", "woda")

        self.assertEqual(device["device_type"], "woda")

        stored = await db.get_device(user, device["id"])
        self.assertEqual(stored["device_type"], "woda")

        listed = await db.list_devices(user)
        self.assertEqual(listed[0]["device_type"], "woda")

        tokens = await db.load_all_tokens()
        self.assertEqual(tokens["tokw"], {"device_id": device["id"], "device_type": "woda"})

    async def test_init_db_migrates_devices_table_missing_device_type(self):
        # Symulujemy bazę założoną przed wprowadzeniem typów czujników (bez kolumny device_type)
        async with db._db() as conn:
            await conn.execute("DROP TABLE devices")
            await conn.execute("""
                CREATE TABLE devices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    token TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL
                )
            """)
            await conn.commit()

        await db.init_db()

        user = await db.create_user("stary@x.pl", "h")
        device = await db.create_device(user, "Stare urządzenie", "tok-stary", "prad")

        self.assertEqual(device["device_type"], "prad")

    async def test_update_device_name_and_price(self):
        alice = await db.create_user("alice@x.pl", "h")
        bob = await db.create_user("bob@x.pl", "h")
        device = await db.create_device(alice, "Licznik", "tok1", "prad")

        self.assertIsNone(device["price_per_kwh"])

        updated = await db.update_device(alice, device["id"], {"name": "Dom", "price_per_kwh": 1.1})
        self.assertEqual(updated["name"], "Dom")
        self.assertEqual(updated["price_per_kwh"], 1.1)

        # cudze urządzenie: brak zmian i brak dostępu
        self.assertIsNone(await db.update_device(bob, device["id"], {"name": "Hack"}))
        self.assertEqual((await db.get_device(alice, device["id"]))["name"], "Dom")

        # nieznane pola są ignorowane, cenę można wyczyścić
        updated = await db.update_device(alice, device["id"], {"token": "x", "price_per_kwh": None})
        self.assertEqual(updated["token"], "tok1")
        self.assertIsNone(updated["price_per_kwh"])

    async def test_hourly_last_stats_and_last_seen(self):
        user = await db.create_user("a@b.pl", "h")
        device = await db.create_device(user, "Licznik", "tok1", "prad")
        base = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)

        async with db._db() as conn:
            for minutes, value in ((5, 1.0), (40, 2.0), (65, 3.0), (90, 4.0)):
                await conn.execute(
                    "INSERT INTO readings (device_id, timestamp, metric, value) VALUES (?, ?, 'kwh', ?)",
                    (device["id"], (base + timedelta(minutes=minutes)).isoformat(), value),
                )
            await conn.commit()

        rows = await db.get_hourly_last(device["id"], "kwh", base - timedelta(hours=1))
        self.assertEqual([r["value"] for r in rows], [2.0, 4.0])

        stats = await db.get_stats(device["id"], "kwh", base - timedelta(hours=1))
        self.assertEqual((stats["count"], stats["min"], stats["max"]), (4, 1.0, 4.0))
        self.assertEqual(stats["avg"], 2.5)

        last_seen = await db.load_last_seen()
        expected = (base + timedelta(minutes=90)).timestamp()
        self.assertAlmostEqual(last_seen["tok1"], expected, places=3)

    async def test_init_db_adds_price_column_to_old_database(self):
        async with db._db() as conn:
            await conn.execute("DROP TABLE devices")
            await conn.execute("""
                CREATE TABLE devices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    token TEXT NOT NULL UNIQUE,
                    device_type TEXT NOT NULL DEFAULT 'prad',
                    created_at TEXT NOT NULL
                )
            """)
            await conn.execute(
                "INSERT INTO users (email, password_hash, created_at) VALUES ('s@x.pl', 'h', '2026-01-01')"
            )
            await conn.execute(
                "INSERT INTO devices (user_id, name, token, created_at) VALUES (1, 'Stary', 'tok-old', '2026-01-01')"
            )
            await conn.commit()

        await db.init_db()

        devices = await db.list_devices(1)
        self.assertEqual(devices[0]["name"], "Stary")
        self.assertIsNone(devices[0]["price_per_kwh"])
        self.assertEqual(devices[0]["sensor_names"], {})

    async def test_init_db_migrates_probe_devices_to_water_with_two_sensors(self):
        user = await db.create_user("m@x.pl", "h")
        legacy = await db.create_device(user, "Stary", "tok-leg", "sondy")
        water = await db.create_device(user, "Woda", "tok-w", "woda")

        await db.init_db()

        migrated = await db.get_device(user, legacy["id"])
        self.assertEqual((migrated["device_type"], migrated["sensor_count"]), ("woda", 2))
        self.assertEqual((await db.get_device(user, water["id"]))["sensor_count"], 1)

    async def test_update_sensor_names(self):
        user = await db.create_user("s@x.pl", "h")
        device = await db.create_device(user, "Basen", "toks", "woda", 2)

        self.assertEqual(device["sensor_names"], {})

        updated = await db.update_device(user, device["id"], {"sensor_names": {"temp1": "Wejście"}})
        self.assertEqual(updated["sensor_names"], {"temp1": "Wejście"})

        updated = await db.update_device(user, device["id"], {"sensor_names": {}})
        self.assertEqual(updated["sensor_names"], {})


if __name__ == "__main__":
    unittest.main()
