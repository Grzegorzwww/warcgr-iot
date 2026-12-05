import asyncio
import math
import os
import threading
import time
from typing import Optional

import paho.mqtt.client as mqtt
from dotenv import load_dotenv

from portal import db
from portal.device_types import DEVICE_TYPES


load_dotenv()


# Portal może używać własnych danych logowania do brokera; domyślnie te same co iot.
MQTT_HOST = os.getenv("PORTAL_MQTT_HOST", os.getenv("MQTT_HOST", "127.0.0.1"))
MQTT_PORT = int(os.getenv("PORTAL_MQTT_PORT", os.getenv("MQTT_PORT", "1883")))
MQTT_USER = os.getenv("PORTAL_MQTT_USER", os.getenv("MQTT_USER"))
MQTT_PASSWORD = os.getenv("PORTAL_MQTT_PASSWORD", os.getenv("MQTT_PASSWORD"))

# Topic urządzenia:  <token>/<topic typu>[/<metryka>]  (patrz portal/device_types.py)
# np. <token>/zurzycie_pradu/kwh  albo  <token>/temperatura_wody
SUBSCRIPTIONS = []

for _config in DEVICE_TYPES.values():
    SUBSCRIPTIONS.append((f"+/{_config['topic']}", 0))
    SUBSCRIPTIONS.append((f"+/{_config['topic']}/#", 0))

# Urządzenie raportuje przynajmniej raz na kilka minut – po 3 minutach ciszy uznajemy je za offline
ONLINE_TIMEOUT_S = 180

MAX_PAYLOAD_LENGTH = 32


# token -> {"device_id":, "device_type":} (tylko zarejestrowane; reszta jest ignorowana)
known_tokens = {}

# token -> {metryka: ostatnia wartość (tekst)}
latest = {}

# token -> czas ostatniej wiadomości (time.time())
last_seen = {}

# token -> {metryka: czas ostatniego odczytu (time.time())}
latest_at = {}

_loop = None
_client = None


def set_known_tokens(tokens: dict):
    known_tokens.clear()
    known_tokens.update(tokens)


def register_token(token: str, device_id: int, device_type: str):
    known_tokens[token] = {"device_id": device_id, "device_type": device_type}


def forget_token(token: str):
    known_tokens.pop(token, None)
    latest.pop(token, None)
    last_seen.pop(token, None)
    latest_at.pop(token, None)


def online_timeout(device_type: Optional[str]) -> int:
    return DEVICE_TYPES.get(device_type, {}).get("online_timeout_s", ONLINE_TIMEOUT_S)


def is_online(token: str) -> bool:
    seen = last_seen.get(token)
    device_type = known_tokens.get(token, {}).get("device_type")

    return seen is not None and time.time() - seen <= online_timeout(device_type)


def latest_age(token: str) -> dict:
    """{metryka: ile sekund temu przyszedł ostatni odczyt} – liczone po stronie serwera."""
    now = time.time()

    return {
        metric: round(max(0.0, now - ts), 1)
        for metric, ts in latest_at.get(token, {}).items()
    }


def parse_topic(topic: str, device_type: str) -> Optional[str]:
    """`<token>/<topic typu>[/<metryka>]` -> nazwa metryki albo None.

    Zakłada, że `topic` zaczyna się tokenem urządzenia o podanym `device_type`
    (dopasowanie tokenu robi `process_message`); tutaj sprawdzamy tylko, czy
    drugi człon zgadza się z topikiem danego typu czujnika i czy metryka jest
    dla niego dozwolona.
    """
    config = DEVICE_TYPES.get(device_type)

    if config is None:
        return None

    parts = topic.split("/")

    if len(parts) not in (2, 3) or not parts[0] or parts[1] != config["topic"]:
        return None

    if len(parts) == 2:
        return config["default_metric"]

    metric = parts[2]

    return metric if metric in config["metrics"] else None


def process_message(topic: str, payload: str, retained: bool = False) -> Optional[tuple]:
    """Aktualizuje stan w pamięci. Zwraca (device_id, device_type, metryka, wartość) lub None."""
    token = topic.split("/", 1)[0]
    info = known_tokens.get(token)

    if info is None:
        return None

    device_type = info["device_type"]
    config = DEVICE_TYPES.get(device_type, {})
    metric = parse_topic(topic, device_type)

    if metric is None:
        return None

    # Retained = ostatnia wartość trzymana przez broker (np. po restarcie portalu);
    # dla takich typów nie może udawać świeżego odczytu
    if retained and config.get("ignore_retained"):
        return None

    payload = payload.strip()

    if not payload or len(payload) > MAX_PAYLOAD_LENGTH:
        return None

    try:
        value = float(payload)
    except ValueError:
        return None

    if not math.isfinite(value):
        return None

    value_range = config.get("value_range")

    if value_range is not None and not value_range[0] <= value <= value_range[1]:
        return None

    now = time.time()

    latest.setdefault(token, {})[metric] = payload
    latest_at.setdefault(token, {})[metric] = now
    last_seen[token] = now

    return info["device_id"], device_type, metric, value


# device_id -> liczba sond ostatnio zsynchronizowana z bazą (żeby nie pisać przy każdym odczycie)
_synced_sensor_count = {}


def observed_sensor_count(device_type: str, metric: str) -> Optional[int]:
    """Temat temp1/temp2 = urządzenie z dwiema sondami; sam `temperatura` = z jedną."""
    if device_type != "woda":
        return None

    if metric in ("temp1", "temp2"):
        return 2

    if metric == "temperatura":
        return 1

    return None


def on_connect(client, userdata, flags, reason_code, properties):
    print("Portal MQTT connected:", reason_code)

    for topic, qos in SUBSCRIPTIONS:
        client.subscribe(topic, qos)


def on_subscribe(client, userdata, mid, reason_codes, properties):
    # Kod błędu (np. 128 = odmowa przez ACL brokera) widoczny w journalctl
    print("Portal MQTT subscribe:", [str(code) for code in reason_codes])


_logged_drops = set()


def log_drop(topic: str, retained: bool):
    """Jednorazowo loguje temat, którego portal nie przyjął (z powodem) – ułatwia diagnozę."""
    if topic in _logged_drops or len(_logged_drops) > 200:
        return

    _logged_drops.add(topic)
    token = topic.split("/", 1)[0]
    info = known_tokens.get(token)

    if info is None:
        reason = "nieznany token (brak urządzenia o takim tokenie w portalu)"
    else:
        reason = f"temat/wartość odrzucone dla typu {info['device_type']} (retained={retained})"

    print(f"Portal MQTT ignored {topic}: {reason}", flush=True)


def on_message(client, userdata, msg):
    try:
        payload = msg.payload.decode()
    except UnicodeDecodeError:
        return

    result = process_message(msg.topic, payload, retained=bool(msg.retain))

    if result is None:
        log_drop(msg.topic, bool(msg.retain))

    if result is None or _loop is None:
        return

    device_id, device_type, metric, value = result
    stored_metrics = DEVICE_TYPES.get(device_type, {}).get("stored_metrics", set())

    if metric in stored_metrics:
        asyncio.run_coroutine_threadsafe(
            db.save_reading(device_id, metric, value),
            _loop,
        )

    count = observed_sensor_count(device_type, metric)

    if count is not None and _synced_sensor_count.get(device_id) != count:
        _synced_sensor_count[device_id] = count
        asyncio.run_coroutine_threadsafe(
            db.update_device_sensor_count(device_id, count),
            _loop,
        )


def start_mqtt(loop):
    global _loop, _client

    _loop = loop

    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id="warcgr-portal",
    )

    if MQTT_USER:
        client.username_pw_set(MQTT_USER, MQTT_PASSWORD)

    client.on_connect = on_connect
    client.on_subscribe = on_subscribe
    client.on_message = on_message

    _client = client

    client.connect_async(MQTT_HOST, MQTT_PORT, 60)
    client.loop_forever(retry_first_connection=True)


def start_mqtt_thread(loop):
    thread = threading.Thread(target=start_mqtt, args=(loop,), daemon=True)
    thread.start()

    return thread
