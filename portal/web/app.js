"use strict";

const $ = id => document.getElementById(id);

const REFRESH_MS = 10000;
const CHART_REFRESH_MS = 60000;

const TILES = {
    power_w: ["m-power", 0],
    kwh: ["m-kwh", 3]
};

const WATER_TILES = {
    temperatura: ["m-temp", 1]
};

// Temperatura wody z dwiema sondami: <token>/temperatura_wody/temp1|temp2 (portal/device_types.py)
const WATER_PROBES = ["temp1", "temp2"];
const PROBE_COLORS = { temp1: "#f97316", temp2: "#38bdf8" };

// Typ urządzenia -> klasa CSS koloru (ikony, karty)
const TYPE_CLASSES = { prad: "energy", woda: "water" };

// Nazwa nadawana, gdy użytkownik jej nie wpisze
const DEFAULT_NAMES = { prad: "Licznik prądu", woda: "Temperatura wody" };

const RANGE_SELECTORS = {
    prad: "#range-buttons button",
    woda: "#range-buttons-woda button"
};

// Dane z firmware (patrz licznik_gazu_esp32: Configuration.hpp)
const SETUP_AP_SSID = "ESP32Config";
const SETUP_AP_PASS = "22446688";
const SETUP_ADDRESS = "192.168.4.1";

let devices = [];
let selectedId = null;
let rangeHours = { prad: 24, woda: 24 };
let listSignature = "";
let authMode = "login";
let currentUserKey = "anonymous";
let statusTimer = null;
let chartTimer = null;
let toastTimer = null;

const charts = {};
// id urządzenia -> otwarty panel na liście: "wizard" | "edit"
const openPanels = new Map();
const openQr = new Set();
// id urządzenia -> ostatnie podsumowanie z /summary
const summaries = new Map();


/* ---------- Pomocnicze ---------- */

function el(tag, className, text) {
    const node = document.createElement(tag);

    if (className) {
        node.className = className;
    }

    if (text !== undefined) {
        node.textContent = text;
    }

    return node;
}


function toast(message, isError = false) {
    const node = $("toast");

    node.textContent = message;
    node.className = "toast" + (isError ? " error" : "");
    node.hidden = false;

    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { node.hidden = true; }, 3000);
}


async function api(path, options = {}) {
    const response = await fetch(path, {
        credentials: "same-origin",
        ...options,
        headers: {
            "Content-Type": "application/json",
            "X-Requested-With": "warcgr-portal",
            ...(options.headers || {})
        }
    });

    let data = null;

    try {
        data = await response.json();
    } catch (error) {
        data = null;
    }

    if (!response.ok) {
        const message = typeof data?.detail === "string" ? data.detail : "Nieprawidłowe dane";
        const err = new Error(message);

        err.status = response.status;
        throw err;
    }

    return data;
}


function parseTime(ts) {
    // Safari nie parsuje mikrosekund – obcinamy do milisekund
    return Date.parse(String(ts).replace(/(\.\d{3})\d+/, "$1"));
}


function fmt(value, digits) {
    const n = Number(value);

    if (value === undefined || value === null || value === "" || !isFinite(n)) {
        return "--";
    }

    return n.toLocaleString("pl-PL", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

function isNumber(value) {
    return value !== undefined && value !== null && value !== "" && isFinite(Number(value));
}

function money(value) {
    return isNumber(value) ? `≈ ${fmt(value, 2)} zł` : "";
}


function timeAgo(epochSeconds) {
    const seconds = Math.max(0, Date.now() / 1000 - epochSeconds);

    if (seconds < 60) {
        return "przed chwilą";
    }

    if (seconds < 3600) {
        return `${Math.floor(seconds / 60)} min temu`;
    }

    if (seconds < 86400) {
        return `${Math.floor(seconds / 3600)} godz. temu`;
    }

    const days = Math.floor(seconds / 86400);

    return days === 1 ? "wczoraj" : `${days} dni temu`;
}


function statusInfo(device) {
    if (device.online) {
        return { state: "on", text: "Online" };
    }

    if (device.last_seen) {
        return { state: "off", text: `Offline · ${timeAgo(device.last_seen)}` };
    }

    return { state: "never", text: "Nie podłączono" };
}


const ICONS = {
    prad: "M13 2 4 14h7l-1 8 9-12h-7l1-8z",
    woda: "M12 2.5S6 9.1 6 13.5a6 6 0 0 0 12 0c0-4.4-6-11-6-11z"
};

function icon(name) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    const path = document.createElementNS(ns, "path");

    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    path.setAttribute("d", ICONS[name] || ICONS.prad);
    svg.append(path);

    return svg;
}


async function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
        try {
            await navigator.clipboard.writeText(text);
            return true;
        } catch (error) {
            // próbujemy starszej metody poniżej
        }
    }

    const area = el("textarea");

    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.append(area);
    area.select();
    area.setSelectionRange(0, text.length);

    let ok = false;

    try {
        ok = document.execCommand("copy");
    } catch (error) {
        ok = false;
    }

    area.remove();

    return ok;
}


function selectText(node) {
    const range = document.createRange();
    const selection = window.getSelection();

    range.selectNodeContents(node);
    selection.removeAllRanges();
    selection.addRange(range);
}

function storageKey(name) {
    return `warcgr-portal:${currentUserKey}:${name}`;
}

function readStored(name, fallback) {
    try {
        const value = window.localStorage.getItem(storageKey(name));

        return value === null ? fallback : JSON.parse(value);
    } catch (error) {
        return fallback;
    }
}

function writeStored(name, value) {
    try {
        window.localStorage.setItem(storageKey(name), JSON.stringify(value));
    } catch (error) {
        // localStorage może być niedostępny w bardzo ograniczonych środowiskach
    }
}


/* ---------- Widoki: logowanie / panel ---------- */

function showAuth() {
    clearInterval(statusTimer);
    clearInterval(chartTimer);

    devices = [];
    selectedId = null;
    listSignature = "";
    openPanels.clear();
    openQr.clear();
    summaries.clear();

    $("auth-view").hidden = false;
    $("app-view").hidden = true;
    $("user-box").hidden = true;
}


function showApp(email) {
    currentUserKey = String(email || "anonymous").trim().toLowerCase();

    $("auth-view").hidden = true;
    $("app-view").hidden = false;
    $("user-box").hidden = false;
    $("user-email").textContent = email;

    rangeHours.prad = Number(readStored("range-prad", 24));
    rangeHours.woda = Number(readStored("range-woda", 24));

    refreshDevices();
    clearInterval(statusTimer);
    clearInterval(chartTimer);
    statusTimer = setInterval(refreshDevices, REFRESH_MS);
    chartTimer = setInterval(() => {
        if (!document.hidden) {
            loadCharts();
        }
    }, CHART_REFRESH_MS);
}


function setView(view) {
    document.querySelectorAll("#view-switch button").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.view === view);
    });

    $("measure-view").hidden = view !== "measure";
    $("devices-view").hidden = view !== "devices";

    if (view === "measure") {
        Object.values(charts).forEach(chart => chart.resize());
        loadCharts();
    }
}


// Otwiera kreator podłączania albo edycję urządzenia w zakładce „Urządzenia”
function openDevicePanel(deviceId, panel) {
    openPanels.set(deviceId, panel);
    setView("devices");
    renderDeviceList();

    const card = document.querySelector(`[data-device-card="${deviceId}"]`);

    if (card) {
        card.scrollIntoView({ behavior: "smooth", block: "start" });
    }
}


function setAuthMode(mode) {
    authMode = mode;

    document.querySelectorAll("#auth-mode button").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.mode === mode);
    });

    $("auth-submit").textContent = mode === "login" ? "Zaloguj" : "Utwórz konto";
    $("auth-password").autocomplete = mode === "login" ? "current-password" : "new-password";
    $("auth-hint").hidden = mode !== "register";
    $("auth-error").hidden = true;
}


async function submitAuth(event) {
    event.preventDefault();

    const email = $("auth-email").value.trim();
    const password = $("auth-password").value;

    if (!email || !password) {
        return;
    }

    $("auth-submit").disabled = true;
    $("auth-error").hidden = true;

    try {
        const result = await api(`/api/${authMode}`, {
            method: "POST",
            body: JSON.stringify({ email, password })
        });

        $("auth-password").value = "";
        showApp(result.email);

    } catch (error) {
        $("auth-error").textContent = error.message;
        $("auth-error").hidden = false;

    } finally {
        $("auth-submit").disabled = false;
    }
}


async function logout() {
    try {
        await api("/api/logout", { method: "POST" });
    } catch (error) {
        // wylogowanie lokalne i tak się odbywa
    }

    showAuth();
}


/* ---------- Urządzenia ---------- */

async function refreshDevices() {
    try {
        devices = await api("/api/devices");
    } catch (error) {
        if (error.status === 401) {
            showAuth();
        }

        return;
    }

    const signature = devices.map(d => `${d.id}:${d.name}:${d.price_per_kwh}`).join("|");

    if (signature !== listSignature) {
        listSignature = signature;
        renderDeviceList();
        renderDeviceSelect();
        updateNamePlaceholder();
    }

    updateStatuses();
    renderMeasurements();
}


function currentDevice() {
    return devices.find(d => d.id === selectedId) || null;
}


function renderDeviceSelect() {
    const select = $("device-select");

    const storedSelected = Number(readStored("selected-device-id", 0) || 0);

    if (!devices.some(d => d.id === selectedId)) {
        selectedId = devices.some(d => d.id === storedSelected)
            ? storedSelected
            : (devices.length ? devices[0].id : null);
    }

    select.replaceChildren();

    for (const device of devices) {
        const option = el("option", "", `${device.name} — ${device.type_label}`);

        option.value = String(device.id);
        select.append(option);
    }

    // Przy jednym urządzeniu wybór jest zbędny – pokazujemy samą nazwę
    const single = devices.length === 1;

    select.hidden = single;
    $("device-title").hidden = !single;
    $("device-title").textContent = single ? devices[0].name : "";

    if (selectedId !== null) {
        select.value = String(selectedId);
        writeStored("selected-device-id", selectedId);
        loadCharts();
    }
}


function setStatus(node, device) {
    const info = statusInfo(device);

    node.dataset.state = info.state;
    node.querySelector(".status-text").textContent = info.text;
}


function updateStatuses() {
    document.querySelectorAll("[data-status-for]").forEach(node => {
        const device = devices.find(d => String(d.id) === node.dataset.statusFor);

        if (device) {
            setStatus(node, device);
        }
    });

    document.querySelectorAll("[data-wizard-status-for]").forEach(node => {
        const device = devices.find(d => String(d.id) === node.dataset.wizardStatusFor);

        if (!device) {
            return;
        }

        // Pierwsze połączenie w trakcie otwartego kreatora
        if (device.online && node.dataset.wasOnline === "false") {
            node.dataset.wasOnline = "true";
            toast(`„${device.name}” połączone!`);
        }

        node.classList.toggle("done", device.online);
        node.querySelector(".status-text").textContent = device.online
            ? "Urządzenie połączone – dane już spływają!"
            : "Czekam na pierwsze dane z urządzenia…";
        node.querySelector("button").hidden = !device.online;
    });
}


function statusNode(device) {
    const node = el("span", "status");

    node.append(el("span", "dot"), el("span", "status-text", "--"));
    node.dataset.statusFor = String(device.id);
    setStatus(node, device);

    return node;
}


function renderDeviceList() {
    const list = $("device-list");

    list.replaceChildren();

    for (const device of devices) {
        const panel = el("div", `panel device-card ${TYPE_CLASSES[device.device_type] || "energy"}`);
        const openPanel = openPanels.get(device.id);

        panel.dataset.deviceCard = String(device.id);

        const head = el("div", "device-head");
        const typeIcon = el("span", `type-icon ${TYPE_CLASSES[device.device_type] || "energy"}`);
        const nameBox = el("div", "device-head-text");

        typeIcon.append(icon(device.device_type));
        nameBox.append(el("div", "device-name", device.name), el("div", "muted small", device.type_label));
        head.append(typeIcon, nameBox, statusNode(device));

        const actions = el("div", "device-actions");
        const connectBtn = el("button", "btn " + (openPanel === "wizard" ? "btn-primary" : "btn-secondary"), "Podłącz");
        const editBtn = el("button", "btn " + (openPanel === "edit" ? "btn-primary" : "btn-secondary"), "Edytuj");
        const delBtn = el("button", "btn btn-danger", "Usuń");

        connectBtn.type = editBtn.type = delBtn.type = "button";
        actions.append(connectBtn, editBtn, delBtn);

        const togglePanel = name => {
            if (openPanels.get(device.id) === name) {
                openPanels.delete(device.id);
            } else {
                openPanels.set(device.id, name);
            }

            renderDeviceList();
        };

        connectBtn.addEventListener("click", () => togglePanel("wizard"));
        editBtn.addEventListener("click", () => togglePanel("edit"));
        delBtn.addEventListener("click", () => removeDevice(device));

        panel.append(head, actions);

        if (openPanel === "wizard") {
            panel.append(buildWizard(device));
        } else if (openPanel === "edit") {
            panel.append(buildEditor(device));
        }

        list.append(panel);
    }

    updateStatuses();
}


function wizardStep(number, title, ...content) {
    const step = el("li", "step");
    const body = el("div", "step-body");

    body.append(el("div", "step-title", title), ...content);
    step.append(el("span", "step-number", String(number)), body);

    return step;
}


function textWithStrong(parts) {
    // parts: ["zwykły tekst", ["pogrubiony"], ...] – bez innerHTML
    const p = el("p");

    for (const part of parts) {
        p.append(Array.isArray(part) ? el("strong", "", part[0]) : document.createTextNode(part));
    }

    return p;
}


function buildWizard(device) {
    const box = el("div", "wizard");

    box.append(el("h3", "", "Podłączanie urządzenia"));

    const steps = el("ol", "steps");

    // 1. Token – koniecznie przed przejściem na sieć urządzenia (tam nie ma internetu)
    const token = el("code", "token-box", device.token);
    const copyBtn = el("button", "btn btn-primary btn-copy", "Kopiuj token");
    const step1 = wizardStep(
        1,
        "Skopiuj token",
        el("p", "", "Zrób to teraz – po połączeniu z siecią urządzenia telefon straci dostęp do internetu i tej strony."),
        token,
        copyBtn
    );

    copyBtn.type = "button";
    copyBtn.addEventListener("click", async () => {
        if (await copyText(device.token)) {
            copyBtn.textContent = "Skopiowano ✓";
            step1.classList.add("done");
            toast("Token skopiowany");
        } else {
            selectText(token);
            toast("Token zaznaczony – skopiuj go ręcznie", true);
        }
    });

    const meterHint = device.device_type === "prad"
        ? " Możesz też wpisać aktualny stan licznika."
        : "";

    steps.append(
        step1,
        wizardStep(
            2,
            "Włącz tryb konfiguracji",
            el("p", "", "Przytrzymaj przycisk na urządzeniu i – nie puszczając go – podłącz urządzenie do prądu. "
                + "Puść przycisk po 2–3 sekundach.")
        ),
        wizardStep(
            3,
            "Połącz się z urządzeniem",
            textWithStrong(["Otwórz ustawienia Wi-Fi w telefonie i wybierz sieć ", [SETUP_AP_SSID],
                ". Hasło: ", [SETUP_AP_PASS], "."]),
            el("p", "muted small", "Jeśli telefon ostrzeże o braku internetu, wybierz „Pozostań połączony”.")
        ),
        wizardStep(
            4,
            "Wklej token i wybierz swoje Wi-Fi",
            textWithStrong(["Strona konfiguracji otworzy się sama (jeśli nie – wpisz w przeglądarce ",
                [SETUP_ADDRESS], "). Wybierz swoją sieć Wi-Fi, wpisz jej hasło, wklej token i zapisz." + meterHint])
        ),
        wizardStep(
            5,
            "Gotowe",
            el("p", "", "Urządzenie uruchomi się ponownie i połączy z Twoim Wi-Fi. "
                + "Wróć do domowej sieci – status poniżej zmieni się sam.")
        )
    );

    const waiting = el("div", "wizard-status");
    const goBtn = el("button", "btn btn-primary btn-small", "Zobacz pomiary");

    goBtn.type = "button";
    goBtn.hidden = true;
    goBtn.addEventListener("click", () => showDeviceMeasurements(device.id));

    waiting.append(el("span", "dot"), el("span", "status-text", "--"), goBtn);
    waiting.dataset.wizardStatusFor = String(device.id);
    waiting.dataset.wasOnline = String(Boolean(device.online));

    const note = el("p", "note", "Tryb konfiguracji trwa ok. 3 minuty. Jeśli nie zdążysz, "
        + "odłącz zasilanie i zacznij od kroku 2.");

    // Kody QR: telefon skanuje ekran komputera – łączy się z Wi-Fi urządzenia i otwiera konfigurację z tokenem
    const qrPanel = el("div", "qr-panel");
    const qrBtn = el("button", "link-btn", openQr.has(device.id) ? "Ukryj kody QR" : "Pokaż kody QR");
    const qrBox = el("div");

    qrBtn.type = "button";
    qrPanel.append(
        el("p", "muted small", "Masz portal otwarty na komputerze? Po kroku 2 zeskanuj telefonem kody QR – "
            + "pierwszy połączy go z siecią urządzenia, drugi otworzy konfigurację z już wpisanym tokenem."),
        qrBtn,
        qrBox
    );

    if (openQr.has(device.id)) {
        renderQrCodes(qrBox, device.token);
    }

    qrBtn.addEventListener("click", () => {
        if (openQr.has(device.id)) {
            openQr.delete(device.id);
            qrBox.replaceChildren();
            qrBtn.textContent = "Pokaż kody QR";
            return;
        }

        openQr.add(device.id);
        renderQrCodes(qrBox, device.token);
        qrBtn.textContent = "Ukryj kody QR";
    });

    box.append(steps, waiting, note, qrPanel);

    return box;
}


function parsePrice(text) {
    const value = String(text).trim().replace(",", ".");

    if (value === "") {
        return null;
    }

    const n = Number(value);

    return isFinite(n) && n >= 0 && n <= 100 ? n : NaN;
}


// Tematy MQTT urządzenia (z tokenem) – zgodne z portal/device_types.py
function deviceTopics(device) {
    const t = device.token;

    if (device.device_type === "prad") {
        return [`${t}/zurzycie_pradu/kwh`, `${t}/zurzycie_pradu/power_w`];
    }

    if (device.sensor_count === 2) {
        return [`${t}/temperatura_wody/temp1`, `${t}/temperatura_wody/temp2`];
    }

    return [`${t}/temperatura_wody`];
}


function buildAdvanced(device) {
    const details = el("details", "details");
    const token = el("code", "token-box", device.token);
    const copyBtn = el("button", "btn btn-copy", "Kopiuj token");

    copyBtn.type = "button";
    copyBtn.addEventListener("click", async () => {
        if (await copyText(device.token)) {
            copyBtn.textContent = "Skopiowano ✓";
        } else {
            selectText(token);
            toast("Token zaznaczony – skopiuj go ręcznie", true);
        }
    });

    details.append(
        el("summary", "", "Dla zaawansowanych"),
        el("div", "control-label", "Token urządzenia"),
        token,
        copyBtn,
        el("div", "control-label", "Tematy MQTT")
    );

    for (const topic of deviceTopics(device)) {
        details.append(el("code", "token-box", topic));
    }

    details.append(el("p", "muted small", "Token jest tajny – kto go zna, może wysyłać dane w imieniu urządzenia."));

    return details;
}


function buildEditor(device) {
    const form = el("form", "editor");
    const nameId = `edit-name-${device.id}`;
    const priceId = `edit-price-${device.id}`;

    const nameLabel = el("label", "control-label", "Nazwa");
    const nameInput = el("input", "text-input");

    nameLabel.htmlFor = nameId;
    nameInput.id = nameId;
    nameInput.maxLength = 40;
    nameInput.value = device.name;
    nameInput.autocomplete = "off";

    form.append(nameLabel, nameInput);

    let priceInput = null;

    if (device.device_type === "prad") {
        const priceLabel = el("label", "control-label", "Cena 1 kWh (zł, razem z opłatami)");

        priceInput = el("input", "text-input");
        priceLabel.htmlFor = priceId;
        priceInput.id = priceId;
        priceInput.inputMode = "decimal";
        priceInput.placeholder = "np. 1,10";
        priceInput.autocomplete = "off";
        priceInput.value = isNumber(device.price_per_kwh) ? String(device.price_per_kwh).replace(".", ",") : "";

        form.append(
            priceLabel,
            priceInput,
            el("p", "muted small", "Służy do szacowania kosztów. Zostaw puste, aby ją usunąć.")
        );
    }

    // Czujnik z dwiema sondami: własne nazwy sond (puste = nazwa domyślna)
    const sensorInputs = {};

    for (const metric of Object.keys(device.sensor_defaults || {})) {
        const inputId = `edit-${metric}-${device.id}`;
        const label = el("label", "control-label", `Nazwa sondy ${metric.replace("temp", "")}`);
        const input = el("input", "text-input");

        label.htmlFor = inputId;
        input.id = inputId;
        input.maxLength = 24;
        input.placeholder = device.sensor_defaults[metric];
        input.autocomplete = "off";
        input.value = (device.sensor_names || {})[metric] || "";
        sensorInputs[metric] = input;

        form.append(label, input);
    }

    if (Object.keys(sensorInputs).length) {
        form.append(el("p", "muted small", "Np. „Wejście” i „Wyjście”. Zostaw puste, aby użyć nazwy domyślnej."));
    }

    form.append(buildAdvanced(device));

    const error = el("p", "error-text");
    const save = el("button", "btn btn-primary", "Zapisz");

    error.hidden = true;
    save.type = "submit";
    form.append(error, save);

    form.addEventListener("submit", async event => {
        event.preventDefault();
        error.hidden = true;

        const body = { name: nameInput.value.trim() };

        if (!body.name) {
            error.textContent = "Podaj nazwę urządzenia";
            error.hidden = false;
            return;
        }

        if (priceInput) {
            const price = parsePrice(priceInput.value);

            if (Number.isNaN(price)) {
                error.textContent = "Cena musi być liczbą od 0 do 100 zł";
                error.hidden = false;
                return;
            }

            body.price_per_kwh = price;
        }

        if (Object.keys(sensorInputs).length) {
            body.sensor_names = {};

            for (const [metric, input] of Object.entries(sensorInputs)) {
                body.sensor_names[metric] = input.value.trim();
            }
        }

        save.disabled = true;

        try {
            await api(`/api/devices/${device.id}`, { method: "PATCH", body: JSON.stringify(body) });
            openPanels.delete(device.id);
            listSignature = "";
            toast("Zapisano");
            await refreshDevices();
            loadCharts();

        } catch (saveError) {
            error.textContent = saveError.message;
            error.hidden = false;
            save.disabled = false;
        }
    });

    return form;
}


function qrImage(data, alt) {
    const qr = qrcode(0, "M");

    qr.addData(data);
    qr.make();

    const img = el("img", "qr");

    img.alt = alt;
    img.src = qr.createDataURL(6, 4);

    return img;
}


function renderQrCodes(box, token) {
    box.replaceChildren();

    if (typeof qrcode === "undefined") {
        box.append(el("p", "muted small", "Kody QR niedostępne – użyj tokenu."));
        return;
    }

    const grid = el("div", "qr-grid");
    const wifi = el("div", "qr-item");
    const config = el("div", "qr-item");

    // Standardowy format Wi-Fi QR – aparat w Androidzie/iOS proponuje połączenie z siecią
    wifi.append(
        el("div", "step-title", "① Połącz z urządzeniem"),
        qrImage(`WIFI:T:WPA;S:${SETUP_AP_SSID};P:${SETUP_AP_PASS};;`, "Kod QR do połączenia z siecią Wi-Fi urządzenia"),
        el("p", "muted small", `Sieć ${SETUP_AP_SSID}`)
    );

    // Strona konfiguracyjna urządzenia przyjmuje ?token=... i sama wpisuje token
    config.append(
        el("div", "step-title", "② Otwórz konfigurację"),
        qrImage(`http://${SETUP_ADDRESS}/?token=${encodeURIComponent(token)}`,
            "Kod QR otwierający konfigurację urządzenia z tokenem"),
        el("p", "muted small", "Token wpisze się sam")
    );

    grid.append(wifi, config);
    box.append(grid);
}


// Przejście z kreatora prosto do pomiarów danego urządzenia
function showDeviceMeasurements(deviceId) {
    selectedId = deviceId;
    writeStored("selected-device-id", deviceId);
    openPanels.delete(deviceId);
    openQr.delete(deviceId);
    $("device-select").value = String(deviceId);
    renderDeviceList();
    renderMeasurements();
    setView("measure");
    window.scrollTo({ top: 0, behavior: "smooth" });
}


function selectedType() {
    const checked = document.querySelector('input[name="device-type"]:checked');

    return checked ? checked.value : "prad";
}


function selectedSensorCount() {
    const checked = document.querySelector('input[name="sensor-count"]:checked');

    return selectedType() === "woda" && checked ? Number(checked.value) : 1;
}


function updateSensorCountField() {
    $("sensor-count-field").hidden = selectedType() !== "woda";
}


// Domyślna nazwa bez duplikatów: „Licznik prądu”, „Licznik prądu 2”, …
function defaultName(deviceType) {
    const base = DEFAULT_NAMES[deviceType] || "Urządzenie";
    const taken = new Set(devices.map(d => d.name));

    if (!taken.has(base)) {
        return base;
    }

    let n = 2;

    while (taken.has(`${base} ${n}`)) {
        n += 1;
    }

    return `${base} ${n}`;
}


function updateNamePlaceholder() {
    $("device-name").placeholder = defaultName(selectedType());
}


async function addDevice(event) {
    event.preventDefault();

    const deviceType = selectedType();
    const name = $("device-name").value.trim() || defaultName(deviceType);

    $("device-error").hidden = true;

    try {
        const device = await api("/api/devices", {
            method: "POST",
            body: JSON.stringify({ name, device_type: deviceType, sensor_count: selectedSensorCount() })
        });

        $("device-name").value = "";
        openPanels.set(device.id, "wizard");
        toast("Urządzenie dodane – teraz je podłącz");
        await refreshDevices();
        updateNamePlaceholder();

        const card = document.querySelector(`[data-device-card="${device.id}"]`);

        if (card) {
            card.scrollIntoView({ behavior: "smooth", block: "start" });
        }

    } catch (error) {
        $("device-error").textContent = error.message;
        $("device-error").hidden = false;
    }
}


async function removeDevice(device) {
    if (!confirm(`Usunąć urządzenie „${device.name}”? Historia pomiarów zostanie skasowana.`)) {
        return;
    }

    try {
        await api(`/api/devices/${device.id}`, { method: "DELETE" });
        openPanels.delete(device.id);
        openQr.delete(device.id);
        summaries.delete(device.id);
        toast("Urządzenie usunięte");
        await refreshDevices();

    } catch (error) {
        toast(error.message, true);
    }
}


/* ---------- Pomiary ---------- */

function syncRangeButtons(deviceType) {
    const selector = RANGE_SELECTORS[deviceType] || RANGE_SELECTORS.prad;
    const hours = rangeHours[deviceType];

    document.querySelectorAll(selector).forEach(btn => {
        btn.classList.toggle("active", Number(btn.dataset.hours) === hours);
    });
}


function renderMeasurements() {
    const device = currentDevice();

    $("no-devices").hidden = devices.length > 0;
    $("measure-content").hidden = !device;

    if (!device) {
        return;
    }

    setStatus($("device-status"), device);
    $("not-connected").hidden = Boolean(device.online || device.last_seen);

    const isWater = device.device_type === "woda";
    const isDual = isWater && device.sensor_count === 2;

    $("measure-prad").hidden = isWater;
    $("measure-woda").hidden = !isWater;
    $("water-single").hidden = isDual;
    $("water-dual").hidden = !isDual;
    $("panel-temperature").hidden = isDual;
    $("panel-sensors").hidden = !isDual;

    syncRangeButtons(device.device_type);

    const latest = device.latest || {};

    if (isDual) {
        renderWaterProbes(device);
        return;
    }

    if (isWater) {
        for (const [metric, [id, digits]] of Object.entries(WATER_TILES)) {
            $(id).textContent = fmt(latest[metric], digits);
        }

        renderWaterSummary(device);
        return;
    }

    for (const [metric, [id, digits]] of Object.entries(TILES)) {
        $(id).textContent = fmt(latest[metric], digits);
    }

    const price = isNumber(device.price_per_kwh) ? Number(device.price_per_kwh) : null;

    // 24 h liczy samo urządzenie; koszt z ceny z portalu, a bez niej – z urządzenia (jeśli ją zna)
    $("m-24h").textContent = fmt(latest.kwh_last_24h, 2);
    $("m-24h-sub").textContent = price !== null && isNumber(latest.kwh_last_24h)
        ? money(Number(latest.kwh_last_24h) * price)
        : money(latest.cost_last_24h);

    $("price-text").textContent = price !== null
        ? `Cena prądu: ${fmt(price, 2)} zł/kWh`
        : "Ustaw cenę prądu, aby widzieć koszty";
    $("price-btn").textContent = price !== null ? "Zmień" : "Ustaw";

    const historyHours = Number(latest.history_hours);

    $("history-warning").hidden = isNaN(historyHours) || historyHours >= 24;

    $("d-width").textContent = latest.pulse_width_ms === undefined ? "--" : `${fmt(latest.pulse_width_ms, 0)} ms`;
    $("d-rejected").textContent = fmt(latest.rejected_flashes, 0);
    $("d-history").textContent = latest.history_hours === undefined ? "--" : `${fmt(latest.history_hours, 0)} h`;

    $("d-pulses-row").hidden = latest.pulses === undefined;
    $("d-pulses").textContent = fmt(latest.pulses, 0);

    renderEnergySummary(device);
}


function sensorName(device, metric) {
    return (device.sensor_names || {})[metric] || (device.sensor_defaults || {})[metric] || metric;
}


function ageText(seconds) {
    const s = Number(seconds);

    return s < 60 ? `${Math.round(s)} s temu` : timeAgo(Date.now() / 1000 - s);
}


function renderWaterProbes(device) {
    const latest = device.latest || {};
    const ages = device.latest_age_s || {};
    const timeout = Number(device.online_timeout_s) || 60;
    const fresh = {};

    for (const metric of WATER_PROBES) {
        const age = ages[metric];
        const hasValue = isNumber(latest[metric]) && isNumber(age);
        // Odczyt starszy niż timeout nie jest pokazywany jako bieżący
        const isFresh = hasValue && Number(age) <= timeout;

        fresh[metric] = isFresh ? Number(latest[metric]) : null;

        $(`s-name-${metric}`).textContent = sensorName(device, metric);
        $(`s-${metric}`).textContent = isFresh ? fmt(latest[metric], 1) : "--";
        $(`s-card-${metric}`).classList.toggle("stale", hasValue && !isFresh);

        if (!hasValue) {
            $(`s-sub-${metric}`).textContent = "czekam na odczyt";
        } else if (isFresh) {
            $(`s-sub-${metric}`).textContent = `odczyt ${ageText(age)}`;
        } else {
            $(`s-sub-${metric}`).textContent = `brak danych · ostatnio ${fmt(latest[metric], 1)} °C, ${ageText(age)}`;
        }
    }

    $("s-diff-label").textContent = `Różnica: ${sensorName(device, "temp1")} − ${sensorName(device, "temp2")}`;

    renderProbeSummary(device);

    if (fresh.temp1 !== null && fresh.temp2 !== null) {
        const diff = Math.round((fresh.temp1 - fresh.temp2) * 10) / 10;

        $("s-diff").textContent = (diff > 0 ? "+" : "") + fmt(diff, 1);
    } else {
        $("s-diff").textContent = "--";
    }
}


function momentText(ts, hours) {
    const ms = parseTime(ts);

    if (isNaN(ms)) {
        return "";
    }

    const d = new Date(ms);
    const time = d.toLocaleTimeString("pl-PL", { hour: "2-digit", minute: "2-digit" });

    if (hours <= 24) {
        return `o ${time}`;
    }

    return `${d.toLocaleDateString("pl-PL", { day: "2-digit", month: "2-digit" })}, ${time}`;
}


function renderProbeSummary(device) {
    const summary = summaries.get(device.id);
    const valid = summary && summary.device_type === "woda" && summary.probes;
    const hours = valid ? summary.hours : rangeHours.woda;

    $("ps-range").textContent = `z ostatnich ${hours} h`;

    for (const metric of WATER_PROBES) {
        const stats = valid ? summary.probes[metric] : null;
        const trend = stats ? stats.trend_per_hour : null;
        const trendNode = $(`ps-trend-${metric}`);

        $(`ps-name-${metric}`).textContent = sensorName(device, metric);

        for (const key of ["max", "avg", "min"]) {
            $(`ps-${key}-${metric}`).textContent = stats ? fmt(stats[key], 1) : "--";
        }

        for (const key of ["max", "min"]) {
            $(`ps-${key}-at-${metric}`).textContent = stats ? momentText(stats[`${key}_at`], hours) : "";
        }

        trendNode.classList.remove("up", "down");

        if (!isNumber(trend)) {
            trendNode.textContent = "--";
        } else if (Math.abs(trend) < 0.3) {
            trendNode.textContent = "→ stała";
        } else {
            trendNode.textContent = `${trend > 0 ? "↑" : "↓"} ${fmt(Math.abs(trend), 1)} °C/h`;
            trendNode.classList.add(trend > 0 ? "up" : "down");
        }
    }

    const diff = valid ? summary.diff : null;
    const signed = value => (isNumber(value) ? (Number(value) > 0 ? "+" : "") + fmt(value, 1) : "--");

    $("pd-avg").textContent = diff ? signed(diff.avg) : "--";
    $("pd-max").textContent = diff ? signed(diff.max_abs) : "--";
    $("pd-max-at").textContent = diff && diff.max_abs_at ? momentText(diff.max_abs_at + ":00Z", hours) : "";
}


function renderEnergySummary(device) {
    const summary = summaries.get(device.id);
    const price = isNumber(device.price_per_kwh) ? Number(device.price_per_kwh) : null;
    const cost = kwh => (price !== null && isNumber(kwh) ? money(Number(kwh) * price) : "");

    if (!summary || summary.device_type !== "prad") {
        ["m-today", "m-yesterday", "m-month", "m-base", "m-peak"].forEach(id => { $(id).textContent = "--"; });
        ["m-today-sub", "m-yesterday-sub", "m-month-sub", "m-peak-sub"].forEach(id => { $(id).textContent = ""; });
        return;
    }

    $("m-today").textContent = fmt(summary.today_kwh, 2);
    $("m-today-sub").textContent = cost(summary.today_kwh);

    $("m-yesterday").textContent = fmt(summary.yesterday_kwh, 2);
    $("m-yesterday-sub").textContent = cost(summary.yesterday_kwh);

    $("m-month").textContent = fmt(summary.month_forecast_kwh, 0);
    $("m-month-sub").textContent = isNumber(summary.month_forecast_kwh)
        ? cost(summary.month_forecast_kwh) || `średnio ${fmt(summary.avg_daily_kwh, 2)} kWh/dzień`
        : "potrzeba 1 pełnej doby danych";

    $("m-base").textContent = fmt(summary.base_load_w, 0);
    $("m-base-sub").textContent = isNumber(summary.base_load_w)
        ? "najspokojniejsza godzina doby"
        : "potrzeba kilku godzin danych";

    $("m-peak").textContent = fmt(summary.power_max_24h, 0);
    $("m-peak-sub").textContent = isNumber(summary.power_avg_24h)
        ? `średnio ${fmt(summary.power_avg_24h, 0)} W`
        : "";
}


function renderWaterSummary(device) {
    const summary = summaries.get(device.id);
    const valid = summary && summary.device_type === "woda";

    $("m-tmin").textContent = valid ? fmt(summary.min, 1) : "--";
    $("m-tavg").textContent = valid ? fmt(summary.avg, 1) : "--";
    $("m-tmax").textContent = valid ? fmt(summary.max, 1) : "--";

    const trendNode = $("m-trend");
    const trend = valid ? summary.trend_per_hour : null;

    trendNode.classList.remove("up", "down");

    if (!isNumber(trend)) {
        trendNode.textContent = "--";
    } else if (Math.abs(trend) < 0.3) {
        trendNode.textContent = "→ stała";
    } else {
        trendNode.textContent = `${trend > 0 ? "↑" : "↓"} ${fmt(Math.abs(trend), 1)} °C/h`;
        trendNode.classList.add(trend > 0 ? "up" : "down");
    }
}


/* ---------- Wykresy ---------- */

function formatTick(ms, hours) {
    const d = new Date(ms);

    if (hours <= 24) {
        return d.toLocaleTimeString("pl-PL", { hour: "2-digit", minute: "2-digit" });
    }

    return d.toLocaleDateString("pl-PL", { day: "2-digit", month: "2-digit" });
}


function initCharts() {
    if (typeof Chart === "undefined") {
        console.error("Chart.js nie został załadowany");
        return;
    }

    Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;

    const muted = getComputedStyle(document.documentElement).getPropertyValue("--muted").trim();
    const grid = "rgba(148, 163, 184, 0.12)";
    const ticks = { color: muted };

    // Wypełnienie pod linią zanikające ku dołowi
    const areaFill = hex => context => {
        const area = context.chart.chartArea;

        if (!area) {
            return hex + "33";
        }

        const gradient = context.chart.ctx.createLinearGradient(0, area.top, 0, area.bottom);

        gradient.addColorStop(0, hex + "66");
        gradient.addColorStop(1, hex + "00");

        return gradient;
    };

    charts.power = new Chart($("chart-power"), {
        type: "line",
        data: {
            datasets: [{
                label: "Moc",
                data: [],
                borderColor: "#f97316",
                backgroundColor: areaFill("#f97316"),
                borderWidth: 2,
                pointRadius: 0,
                tension: 0.25,
                fill: true
            }]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            animation: false,
            parsing: false,
            interaction: { mode: "nearest", axis: "x", intersect: false },
            plugins: {
                legend: { display: false },
                tooltip: {
                    callbacks: {
                        title: items => new Date(items[0].parsed.x).toLocaleString("pl-PL"),
                        label: item => ` ${item.parsed.y.toFixed(0)} W`
                    }
                }
            },
            scales: {
                x: {
                    type: "linear",
                    ticks: { ...ticks, maxTicksLimit: 5, maxRotation: 0, callback: v => formatTick(v) },
                    grid: { color: grid }
                },
                y: { beginAtZero: true, grace: "5%", ticks, grid: { color: grid } }
            }
        }
    });

    charts.hourly = new Chart($("chart-hourly"), {
        type: "bar",
        data: {
            labels: [],
            datasets: [{
                label: "kWh",
                data: [],
                backgroundColor: "#38bdf8",
                borderRadius: 3
            }]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            animation: false,
            plugins: {
                legend: { display: false },
                tooltip: { callbacks: { label: item => ` ${item.parsed.y.toFixed(3)} kWh` } }
            },
            scales: {
                x: { ticks: { ...ticks, maxTicksLimit: 8, maxRotation: 0 }, grid: { display: false } },
                y: { beginAtZero: true, ticks, grid: { color: grid } }
            }
        }
    });

    charts.daily = new Chart($("chart-daily"), {
        type: "bar",
        data: {
            labels: [],
            datasets: [{
                label: "kWh",
                data: [],
                backgroundColor: [],
                borderRadius: 6,
                maxBarThickness: 42
            }]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            animation: false,
            plugins: {
                legend: { display: false },
                tooltip: {
                    callbacks: {
                        label: item => {
                            const day = dailyInfo.days[item.dataIndex];
                            let text = ` ${fmt(item.parsed.y, 2)} kWh`;

                            if (dailyInfo.price !== null) {
                                text += ` · ${money(item.parsed.y * dailyInfo.price)}`;
                            }

                            if (day && !day.complete) {
                                text += " (niepełna doba)";
                            }

                            return text;
                        }
                    }
                }
            },
            scales: {
                x: { ticks: { ...ticks, maxRotation: 0 }, grid: { display: false } },
                y: { beginAtZero: true, ticks, grid: { color: grid } }
            }
        }
    });

    charts.temperature = new Chart($("chart-temperature"), {
        type: "line",
        data: {
            datasets: [{
                label: "Temperatura",
                data: [],
                borderColor: "#38bdf8",
                backgroundColor: areaFill("#38bdf8"),
                borderWidth: 2,
                pointRadius: 0,
                tension: 0.25,
                fill: true
            }]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            animation: false,
            parsing: false,
            interaction: { mode: "nearest", axis: "x", intersect: false },
            plugins: {
                legend: { display: false },
                tooltip: {
                    callbacks: {
                        title: items => new Date(items[0].parsed.x).toLocaleString("pl-PL"),
                        label: item => ` ${item.parsed.y.toFixed(1)} \u00b0C`
                    }
                }
            },
            scales: {
                x: {
                    type: "linear",
                    ticks: { ...ticks, maxTicksLimit: 5, maxRotation: 0, callback: v => formatTick(v, rangeHours.woda) },
                    grid: { color: grid }
                },
                y: { grace: "10%", ticks, grid: { color: grid } }
            }
        }
    });

    charts.probes = new Chart($("chart-sensors"), {
        type: "line",
        data: {
            datasets: WATER_PROBES.map(metric => ({
                label: metric,
                data: [],
                borderColor: PROBE_COLORS[metric],
                backgroundColor: PROBE_COLORS[metric],
                borderWidth: 2,
                pointRadius: 0,
                tension: 0.25
            }))
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            animation: false,
            parsing: false,
            interaction: { mode: "nearest", axis: "x", intersect: false },
            plugins: {
                legend: { display: true, labels: { color: muted, boxWidth: 12, boxHeight: 2 } },
                tooltip: {
                    callbacks: {
                        title: items => new Date(items[0].parsed.x).toLocaleString("pl-PL"),
                        label: item => ` ${item.dataset.label}: ${item.parsed.y.toFixed(1)} \u00b0C`
                    }
                }
            },
            scales: {
                x: {
                    type: "linear",
                    ticks: { ...ticks, maxTicksLimit: 5, maxRotation: 0, callback: v => formatTick(v, rangeHours.woda) },
                    grid: { color: grid }
                },
                y: { grace: "10%", ticks, grid: { color: grid } }
            }
        }
    });
}


function setEmpty(chart, empty) {
    chart.canvas.parentElement.classList.toggle("empty", empty);
}


// Dane do podpowiedzi wykresu dziennego (pełna doba / koszt)
const dailyInfo = { days: [], price: null };

function updateDailyChart(summary, device) {
    if (!charts.daily) {
        return;
    }

    const days = summary.days || [];

    dailyInfo.days = days;
    dailyInfo.price = isNumber(device.price_per_kwh) ? Number(device.price_per_kwh) : null;

    charts.daily.data.labels = days.map((day, index) => {
        if (index === days.length - 1) {
            return "dziś";
        }

        const [y, m, d] = day.date.split("-").map(Number);

        return new Date(y, m - 1, d).toLocaleDateString("pl-PL", { weekday: "short", day: "numeric" });
    });
    charts.daily.data.datasets[0].data = days.map(day => day.kwh);
    charts.daily.data.datasets[0].backgroundColor = days.map(day => (day.complete ? "#818cf8" : "#818cf866"));
    charts.daily.update();
    setEmpty(charts.daily, !days.some(day => day.kwh !== null));
}


async function loadCharts() {
    if (selectedId === null || $("measure-view").hidden) {
        return;
    }

    const device = currentDevice();

    if (!device) {
        return;
    }

    if (device.device_type === "woda") {
        await (device.sensor_count === 2 ? loadProbesChart(device) : loadWaterChart(device));
    } else {
        await loadPowerCharts(device);
    }
}


async function loadPowerCharts(device) {
    if (!charts.power) {
        return;
    }

    const id = device.id;
    const hours = rangeHours.prad;

    try {
        const [power, hourlyData, summary] = await Promise.all([
            api(`/api/devices/${id}/history?metric=power_w&hours=${hours}`),
            api(`/api/devices/${id}/hourly?hours=${hours}`),
            api(`/api/devices/${id}/summary`)
        ]);

        if (id !== selectedId) {
            return;
        }

        const current = currentDevice() || device;

        summaries.set(id, summary);
        renderEnergySummary(current);
        updateDailyChart(summary, current);

        const now = Date.now();
        const points = power.data
            .map(p => ({ x: parseTime(p.timestamp), y: p.value }))
            .filter(p => !isNaN(p.x));

        charts.power.data.datasets[0].data = points;
        charts.power.options.scales.x.min = now - hours * 3600 * 1000;
        charts.power.options.scales.x.max = now;
        charts.power.options.scales.x.ticks.callback = v => formatTick(v, hours);
        charts.power.update();
        setEmpty(charts.power, points.length === 0);

        const dayLabels = hours > 24;

        charts.hourly.data.labels = hourlyData.data.map(h => {
            const d = new Date(parseTime(h.hour));
            const time = d.toLocaleTimeString("pl-PL", { hour: "2-digit", minute: "2-digit" });

            return dayLabels
                ? `${d.toLocaleDateString("pl-PL", { day: "2-digit", month: "2-digit" })} ${time}`
                : time;
        });
        charts.hourly.data.datasets[0].data = hourlyData.data.map(h => h.kwh);
        charts.hourly.update();
        setEmpty(charts.hourly, hourlyData.data.length === 0);

    } catch (error) {
        if (error.status === 401) {
            showAuth();
        } else {
            console.error("Błąd pobierania wykresów:", error);
        }
    }
}


async function loadWaterChart(device) {
    if (!charts.temperature) {
        return;
    }

    const id = device.id;
    const hours = rangeHours.woda;

    try {
        const [temp, summary] = await Promise.all([
            api(`/api/devices/${id}/history?metric=temperatura&hours=${hours}`),
            api(`/api/devices/${id}/summary?hours=${hours}`)
        ]);

        if (id !== selectedId) {
            return;
        }

        summaries.set(id, summary);
        renderWaterSummary(currentDevice() || device);

        const now = Date.now();
        const points = temp.data
            .map(p => ({ x: parseTime(p.timestamp), y: p.value }))
            .filter(p => !isNaN(p.x));

        charts.temperature.data.datasets[0].data = points;
        charts.temperature.options.scales.x.min = now - hours * 3600 * 1000;
        charts.temperature.options.scales.x.max = now;
        charts.temperature.options.scales.x.ticks.callback = v => formatTick(v, hours);
        charts.temperature.update();
        setEmpty(charts.temperature, points.length === 0);

    } catch (error) {
        if (error.status === 401) {
            showAuth();
        } else {
            console.error("Błąd pobierania wykresu temperatury:", error);
        }
    }
}


async function loadProbesChart(device) {
    if (!charts.probes) {
        return;
    }

    const id = device.id;
    const hours = rangeHours.woda;

    try {
        const [summary, ...results] = await Promise.all([
            api(`/api/devices/${id}/summary?hours=${hours}`),
            ...WATER_PROBES.map(metric =>
                api(`/api/devices/${id}/history?metric=${metric}&hours=${hours}`)
            ),
        ]);

        if (id !== selectedId) {
            return;
        }

        summaries.set(id, summary);

        const current = currentDevice() || device;
        const now = Date.now();
        // Przerwa w danych dłuższa niż kilka punktów wykresu = dziura w linii (urządzenie offline)
        const gapMs = Math.max(2 * 60 * 1000, 3 * hours * 3600 * 1000 / 300);
        let total = 0;

        WATER_PROBES.forEach((metric, index) => {
            const points = [];

            for (const p of results[index].data) {
                const x = parseTime(p.timestamp);

                if (isNaN(x)) {
                    continue;
                }

                const previous = points[points.length - 1];

                if (previous && x - previous.x > gapMs) {
                    points.push({ x: previous.x + 1, y: null });
                }

                points.push({ x, y: p.value });
            }

            total += points.length;
            charts.probes.data.datasets[index].data = points;
            charts.probes.data.datasets[index].label = sensorName(current, metric);
        });

        charts.probes.options.scales.x.min = now - hours * 3600 * 1000;
        charts.probes.options.scales.x.max = now;
        charts.probes.options.scales.x.ticks.callback = v => formatTick(v, hours);
        charts.probes.update();
        setEmpty(charts.probes, total === 0);
        renderProbeSummary(current);

    } catch (error) {
        if (error.status === 401) {
            showAuth();
        } else {
            console.error("Błąd pobierania wykresu sond:", error);
        }
    }
}


/* ---------- Start ---------- */

window.addEventListener("DOMContentLoaded", async () => {
    initCharts();

    document.querySelectorAll("#auth-mode button").forEach(btn => {
        btn.addEventListener("click", () => setAuthMode(btn.dataset.mode));
    });

    document.querySelectorAll("#view-switch button").forEach(btn => {
        btn.addEventListener("click", () => setView(btn.dataset.view));
    });

    const rangeButtons = document.querySelectorAll("#range-buttons button");

    rangeButtons.forEach(btn => {
        btn.addEventListener("click", () => {
            rangeHours.prad = Number(btn.dataset.hours);
            writeStored("range-prad", rangeHours.prad);
            rangeButtons.forEach(b => b.classList.toggle("active", b === btn));
            loadCharts();
        });
    });

    const rangeButtonsWoda = document.querySelectorAll("#range-buttons-woda button");

    rangeButtonsWoda.forEach(btn => {
        btn.addEventListener("click", () => {
            rangeHours.woda = Number(btn.dataset.hours);
            writeStored("range-woda", rangeHours.woda);
            rangeButtonsWoda.forEach(b => b.classList.toggle("active", b === btn));
            loadCharts();
        });
    });

    $("device-select").addEventListener("change", event => {
        selectedId = Number(event.target.value);
        writeStored("selected-device-id", selectedId);
        renderMeasurements();
        loadCharts();
    });

    $("auth-form").addEventListener("submit", submitAuth);
    $("device-form").addEventListener("submit", addDevice);
    $("logout-btn").addEventListener("click", logout);

    $("start-add-btn").addEventListener("click", () => {
        setView("devices");
        $("device-form").scrollIntoView({ behavior: "smooth", block: "center" });
    });

    document.querySelectorAll('input[name="device-type"]').forEach(input => {
        input.addEventListener("change", () => {
            updateSensorCountField();
            updateNamePlaceholder();
        });
    });

    $("not-connected-btn").addEventListener("click", () => {
        if (selectedId !== null) {
            openDevicePanel(selectedId, "wizard");
        }
    });

    $("price-btn").addEventListener("click", () => {
        if (selectedId !== null) {
            openDevicePanel(selectedId, "edit");
        }
    });

    $("sensor-names-btn").addEventListener("click", () => {
        if (selectedId !== null) {
            openDevicePanel(selectedId, "edit");
        }
    });

    updateSensorCountField();
    setAuthMode("login");

    try {
        const me = await api("/api/me");

        showApp(me.email);
    } catch (error) {
        showAuth();
    }
});
