"""Konfiguracja obsługiwanych typów czujników portalu.

Dodanie nowego typu czujnika = dopisanie wpisu tutaj: temat MQTT, dozwolone
metryki, które z nich zapisujemy do historii i jakie zakresy czasu pokazujemy
na wykresach. Reszta modułów (`ingest.py`, `main.py`, frontend) czyta te dane
stąd, więc nic więcej nie trzeba synchronizować ręcznie.
"""

DEFAULT_DEVICE_TYPE = "prad"

DEVICE_TYPES = {
    "prad": {
        "label": "Zużycie prądu",
        # Topic: <token>/zurzycie_pradu[/<metryka>]
        "topic": "zurzycie_pradu",
        "default_metric": "kwh",
        "metrics": {
            "kwh",
            "power_w",
            "kwh_last_1h",
            "kwh_last_3h",
            "kwh_last_24h",
            "cost_last_24h",
            "pulses",
            "history_hours",
            "pulse_width_ms",
            "rejected_flashes",
        },
        # Do historii zapisujemy tylko to, z czego rysujemy wykresy
        "stored_metrics": {"kwh", "power_w"},
        "history_metrics": {"kwh", "power_w"},
        # Licznik narastający w kWh -> zużycie godzinowe liczone z różnic
        "hourly_metric": "kwh",
        "ranges_hours": [6, 24, 72, 168],
    },
    "woda": {
        "label": "Temperatura wody",
        # Topic: <token>/temperatura_wody            - 1 sonda (metryka "temperatura")
        #        <token>/temperatura_wody/temp1|temp2 - 2 sondy (kolumna devices.sensor_count)
        "topic": "temperatura_wody",
        "default_metric": "temperatura",
        "metrics": {"temperatura", "temp1", "temp2"},
        "stored_metrics": {"temperatura", "temp1", "temp2"},
        "history_metrics": {"temperatura", "temp1", "temp2"},
        "hourly_metric": None,
        "ranges_hours": [1, 3, 24, 72],
        # Odczyty spoza zakresu są odrzucane (°C)
        "value_range": (-10.0, 150.0),
        # urządzenie publikuje co ~15 s – po minucie ciszy jest offline
        "online_timeout_s": 60,
        # Firmware publikuje z retain=true, więc retained trzeba przyjmować
        # (inaczej urządzenie wygląda na offline); świeżość pilnuje online_timeout_s
        # metryka -> domyślna nazwa sondy (użytkownik może ją zmienić);
        # używane tylko dla urządzeń z dwiema sondami
        "sensors": {"temp1": "Sonda 1", "temp2": "Sonda 2"},
        "max_sensors": 2,
    },
}
