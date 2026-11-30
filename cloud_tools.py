"""Tools that run on the always-on server: memory, reminders, notifications, web checks, Gmail, Calendar."""
import asyncio
import json
import ssl
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime

import certifi

import config
import google_tools

# Python from python.org ships without trusted certificates; use certifi's bundle.
SSL = ssl.create_default_context(cafile=certifi.where())

MEMORY_FILE = config.DATA_DIR / "memory.json"
REMINDERS_FILE = config.DATA_DIR / "reminders.json"


def _load(path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _save(path, data):
    path.write_text(json.dumps(data, indent=2))


def _parse_time(text: str) -> datetime:
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=config.TZ)


# ---------- notifications ----------

def notify(message: str, title: str = "Jarvis") -> str:
    """Push a notification to the phone through ntfy.sh."""
    if not config.NTFY_TOPIC:
        return "Notifications are not set up (NTFY_TOPIC is empty)."
    req = urllib.request.Request(
        f"https://ntfy.sh/{config.NTFY_TOPIC}",
        data=message.encode(),
        headers={"Title": title.encode("utf-8").decode("latin-1", "ignore")},
        method="POST",
    )
    urllib.request.urlopen(req, timeout=10, context=SSL).read()
    return "Notification sent."


# ---------- memory ----------

def memory_notes() -> list[dict]:
    return _load(MEMORY_FILE)


def remember(note: str) -> str:
    notes = _load(MEMORY_FILE)
    notes.append({"id": uuid.uuid4().hex[:6], "note": note, "saved": config.now().isoformat(timespec="minutes")})
    _save(MEMORY_FILE, notes)
    return "Saved."


def forget(note_id: str) -> str:
    notes = _load(MEMORY_FILE)
    kept = [n for n in notes if n["id"] != note_id]
    _save(MEMORY_FILE, kept)
    return "Deleted." if len(kept) < len(notes) else f"No note with id {note_id}."


# ---------- reminders ----------

def set_reminder(text: str, when: str) -> str:
    due = _parse_time(when)
    items = _load(REMINDERS_FILE)
    items.append({"id": uuid.uuid4().hex[:6], "text": text, "due": due.isoformat()})
    _save(REMINDERS_FILE, items)
    return f"Reminder set for {due.strftime('%A %d %B, %I:%M %p')}."


def list_reminders() -> str:
    items = _load(REMINDERS_FILE)
    return json.dumps(items) if items else "No reminders."


def cancel_reminder(reminder_id: str) -> str:
    items = _load(REMINDERS_FILE)
    kept = [r for r in items if r["id"] != reminder_id]
    _save(REMINDERS_FILE, kept)
    return "Cancelled." if len(kept) < len(items) else f"No reminder with id {reminder_id}."


async def reminder_loop():
    """Every 20 seconds, push any reminders that are due."""
    while True:
        try:
            items = _load(REMINDERS_FILE)
            due = [r for r in items if _parse_time(r["due"]) <= config.now()]
            for r in due:
                await asyncio.to_thread(notify, r["text"], "Reminder")
            if due:
                _save(REMINDERS_FILE, [r for r in items if r not in due])
        except Exception as e:  # keep the loop alive
            print("reminder loop error:", e)
        await asyncio.sleep(20)


# ---------- web ----------

def check_website(url: str) -> str:
    start = time.time()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "jarvis"}), timeout=15, context=SSL) as r:
            return f"UP: HTTP {r.status} in {int((time.time() - start) * 1000)} ms"
    except urllib.error.HTTPError as e:
        return f"Responding but with an error: HTTP {e.code}"
    except Exception as e:
        return f"DOWN: {e}"


def _get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "jarvis"})
    with urllib.request.urlopen(req, timeout=10, context=SSL) as r:
        return json.loads(r.read())


def exchange_rate(from_currency: str, to_currency: str, amount: float = 1) -> str:
    """Official mid-market rate from open.er-api.com (free, no key, updated daily)."""
    base, target = from_currency.upper().strip(), to_currency.upper().strip()
    data = _get_json(f"https://open.er-api.com/v6/latest/{urllib.parse.quote(base)}")
    if data.get("result") != "success" or target not in data.get("rates", {}):
        return f"Couldn't get a rate for {base} to {target}."
    value = data["rates"][target] * float(amount)
    return (f"{amount:g} {base} = {value:,.2f} {target} (official mid-market rate, updated "
            f"{data.get('time_last_update_utc', 'today')[:16]}; street/parallel market rates can differ)")


WEATHER_CODES = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "foggy", 48: "foggy",
                 51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 61: "light rain", 63: "rain",
                 65: "heavy rain", 80: "light showers", 81: "showers", 82: "heavy showers",
                 95: "thunderstorms", 96: "thunderstorms with hail", 99: "thunderstorms with hail"}


def weather(place: str) -> str:
    """Current weather and today/tomorrow forecast from Open-Meteo (free, no key)."""
    geo = _get_json("https://geocoding-api.open-meteo.com/v1/search?count=1&name=" + urllib.parse.quote(place))
    if not geo.get("results"):
        return f"Couldn't find a place called {place}."
    loc = geo["results"][0]
    w = _get_json(
        f"https://api.open-meteo.com/v1/forecast?latitude={loc['latitude']}&longitude={loc['longitude']}"
        "&current=temperature_2m,apparent_temperature,weather_code"
        "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code"
        "&timezone=auto&forecast_days=2")
    cur, d = w["current"], w["daily"]
    days = [f"{label}: {WEATHER_CODES.get(d['weather_code'][i], 'mixed')}, {d['temperature_2m_min'][i]:.0f} to "
            f"{d['temperature_2m_max'][i]:.0f}°C, {d['precipitation_probability_max'][i]}% chance of rain"
            for i, label in enumerate(["Today", "Tomorrow"])]
    return (f"{loc['name']}, {loc.get('country', '')}: now {cur['temperature_2m']:.0f}°C "
            f"(feels like {cur['apparent_temperature']:.0f}), {WEATHER_CODES.get(cur['weather_code'], 'mixed')}. "
            + " ".join(days))


# ---------- registry ----------

def _tool(fn, description, properties=None, required=None):
    return {
        "name": fn.__name__,
        "description": description,
        "parameters": {"type": "object", "properties": properties or {}, "required": required or []},
        "fn": fn,
    }


S = {"type": "string"}

TOOLS = [
    _tool(remember, "Save a fact the user wants you to remember (people, numbers, preferences, server URLs).",
          {"note": S}, ["note"]),
    _tool(forget, "Delete a saved memory note by its id.", {"note_id": S}, ["note_id"]),
    _tool(set_reminder, "Schedule a push notification reminder on the user's phone.",
          {"text": S, "when": {"type": "string", "description": "ISO 8601 local date-time, e.g. 2026-11-18T19:00"}},
          ["text", "when"]),
    _tool(list_reminders, "List upcoming reminders with their ids."),
    _tool(cancel_reminder, "Cancel a reminder by id.", {"reminder_id": S}, ["reminder_id"]),
    _tool(notify, "Send a push notification to the user's phone (useful for long info like links or lists).",
          {"message": S, "title": S}, ["message"]),
    _tool(check_website, "Check if a website or server URL is up and how fast it responds.", {"url": S}, ["url"]),
    _tool(exchange_rate, "Get the exchange rate between two currencies (ISO codes like USD, NGN, GBP, EUR). "
          "Use this instead of web search for any currency question.",
          {"from_currency": S, "to_currency": S, "amount": {"type": "number"}}, ["from_currency", "to_currency"]),
    _tool(weather, "Get current weather and the forecast for today and tomorrow for a city. "
          "Use this instead of web search for any weather question.", {"place": S}, ["place"]),
]

if google_tools.available():
    TOOLS += google_tools.TOOLS

TOOLS_BY_NAME = {t["name"]: t for t in TOOLS}
