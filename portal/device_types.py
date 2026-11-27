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
        # Topic: <token>/temperatura_wody[/<metryka>]  (bez metryki = "temperatura")
        "topic": "temperatura_wody",
        "default_metric": "temperatura",
        "metrics": {"temperatura"},
        "stored_metrics": {"temperatura"},
        "history_metrics": {"temperatura"},
        "hourly_metric": None,
        "ranges_hours": [1, 3, 24, 72],
    },
    "solar": {
        "label": "Panele solarne",
        # Topic: <token>/panele_solarne/<temp1|temp2>; na samym temacie bazowym
        # urządzenie nic nie publikuje, więc nie ma metryki domyślnej.
        "topic": "panele_solarne",
        "default_metric": None,
        "metrics": {"temp1", "temp2"},
        "stored_metrics": {"temp1", "temp2"},
        "history_metrics": {"temp1", "temp2"},
        "hourly_metric": None,
        "ranges_hours": [1, 24, 168],
        # Opcjonalne pola (inne typy ich nie mają i działają jak dotąd):
        # odczyty spoza zakresu są odrzucane (LM35, °C)
        "value_range": (-10.0, 150.0),
        # urządzenie publikuje co ~15 s – po minucie ciszy jest offline
        "online_timeout_s": 60,
        # wiadomości retained to stare odczyty z brokera, nie bieżące dane
        "ignore_retained": True,
        # metryka -> domyślna nazwa czujnika (użytkownik może ją zmienić)
        "sensors": {"temp1": "Czujnik 1", "temp2": "Czujnik 2"},
    },
}
