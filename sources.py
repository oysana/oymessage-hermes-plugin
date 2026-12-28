"""Read-only source registry. REST queries and agent tools share the same handlers."""

import http.client
import ipaddress
import json
import socket
from contextlib import closing, contextmanager
from urllib.parse import urlencode, urlsplit

from pydantic import BaseModel, ConfigDict, Field

RESPONSE_LIMIT = 256 * 1024
WEATHER_HOST = "api.open-meteo.com"


class SourceDenied(ValueError):
    pass


class SourceUnavailable(RuntimeError):
    pass


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class WeatherArgs(Args):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


class TasksArgs(Args):
    limit: int = Field(default=10, ge=1, le=50)


class HttpJsonArgs(Args):
    url: str = Field(max_length=2048)


def public_addresses(host):
    records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(record[4][0] for record in records))
    if not addresses or any(
        not address.is_global or address.is_multicast or address.is_reserved
        for address in map(ipaddress.ip_address, addresses)
    ):
        raise SourceDenied("Source must resolve only to public IP addresses")
    return addresses


def get_json(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname
        valid = (parts.scheme == "https" and host and parts.netloc == host
                 and not parts.fragment and all(33 <= ord(char) <= 126 for char in url))
    except ValueError:
        valid = False
    if not valid:
        raise SourceDenied("Source requires an HTTPS URL without credentials, port or fragment")

    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    try:
        addresses = public_addresses(host)
        with closing(http.client.HTTPSConnection(host, timeout=8)) as conn:
            # Keep the configured hostname for TLS and Host. The connection uses
            # the exact DNS result checked above, with no second hostname lookup.
            def connect(_address, timeout, source_address):
                return socket.create_connection((addresses[0], 443), timeout, source_address)

            conn._create_connection = connect
            conn.request("GET", target, headers={"Accept": "application/json"})
            with conn.getresponse() as response:
                if response.status != 200:
                    raise SourceUnavailable(f"Source returned HTTP {response.status}")
                raw = response.read(RESPONSE_LIMIT + 1)
        if len(raw) > RESPONSE_LIMIT:
            raise SourceUnavailable("Source response exceeds 256 KiB")
        value = json.loads(raw, parse_constant=reject_json_constant)
        json.dumps(value, allow_nan=False)
        return value
    except (OSError, http.client.HTTPException, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise SourceUnavailable("Source did not return usable JSON") from exc
    except ValueError as exc:
        if isinstance(exc, SourceDenied):
            raise
        raise SourceUnavailable("Source did not return usable JSON") from exc


def reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def weather(args):
    parameters = urlencode({
        "latitude": args.latitude,
        "longitude": args.longitude,
        "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m",
        "timezone": "auto",
    })
    return get_json(f"https://{WEATHER_HOST}/v1/forecast?{parameters}")


SKY = {
    "clear": (0,), "partly": (1, 2), "cloudy": (3,), "fog": (45, 48), "snow": (71, 73, 75, 77, 85, 86), "storm": (95, 96, 99),
    "rain": (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82),
}
STRONG_WIND = 50  # km/h


def sky(code, wind=0):
    word = next((name for name, codes in SKY.items() if code in codes), "cloudy")
    return "wind" if wind >= STRONG_WIND and word in ("clear", "partly", "cloudy") else word


def forecast(args):
    """A weather panel's data: now and the next seven days."""
    parameters = urlencode({
        "latitude": args.latitude, "longitude": args.longitude, "timezone": "auto", "forecast_days": 7,
        "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min",
    })
    answer = get_json(f"https://{WEATHER_HOST}/v1/forecast?{parameters}")
    try:
        current, daily = answer["current"], answer["daily"]
        return {
            "now": {"temperature": current["temperature_2m"], "feels": current["apparent_temperature"],
                    "sky": sky(current["weather_code"], current["wind_speed_10m"])},
            "days": [{"day": day, "sky": sky(code), "high": high, "low": low} for day, code, high, low in zip(
                daily["time"], daily["weather_code"], daily["temperature_2m_max"], daily["temperature_2m_min"], strict=True)],
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise SourceUnavailable("Source did not return a forecast") from exc


def configured_urls():
    from hermes_cli.config import read_user_config_raw

    config = read_user_config_raw().get("oymessage") or {}
    urls = config.get("http_json_allowlist", []) if isinstance(config, dict) else None
    if not isinstance(urls, list) or any(not isinstance(url, str) for url in urls):
        raise SourceUnavailable("oymessage.http_json_allowlist must be a list of exact URLs")
    return urls


def http_json(args):
    if args.url not in configured_urls():
        raise SourceDenied("URL is outside the profile's HTTP JSON allowlist")
    return get_json(args.url)


@contextmanager
def session_store():
    from hermes_constants import get_hermes_home
    from persistence_assembly import open_persistence_reader, profile_scope, store_exists

    home = get_hermes_home()
    if not store_exists(profile_scope(home=home)):
        yield None
        return
    with open_persistence_reader(home) as store:
        yield store


REPLY_PREVIEW = 600
USAGE_DAYS = 7


def reply_text(content):
    """The words of a stored message cell: plain text, or the text parts of an OpenAI parts list."""
    if isinstance(content, str) and content.lstrip().startswith("["):
        try:
            content = json.loads(content)
        except ValueError:
            pass
    if isinstance(content, list):
        content = "\n".join(
            part.get("text", "") for part in content if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return content.strip() if isinstance(content, str) else ""


def latest_reply(store, session_id):
    """The opening of the agent's last reply in a session, or None while the newest row is not the agent's.

    Home shows a finished task by what the agent answered, not by the request that opened it. Older Hermes
    releases lack these reads; Home then falls back to the transcript the browser has loaded."""
    messages = getattr(store, "messages", None)
    role_of = getattr(messages, "latest_conversation_role", None)
    content_of = getattr(messages, "latest_dialogue_message", None)
    if not callable(role_of) or not callable(content_of):
        return None
    try:
        if role_of(session_id) != "assistant":
            return None
        text = reply_text(content_of(session_id))
    except Exception:  # a damaged row must not take the whole Home source down
        return None
    return text[:REPLY_PREVIEW] or None


def schedule_text(job):
    display = job.get("schedule_display")
    if isinstance(display, str) and display.strip():
        return display.strip()
    schedule = job.get("schedule")
    if isinstance(schedule, dict):
        for key in ("display", "expr", "value", "run_at"):
            if isinstance(schedule.get(key), str) and schedule[key].strip():
                return schedule[key].strip()
    return schedule if isinstance(schedule, str) else None


def tasks(args):
    from cron.jobs import list_jobs
    from persistence.conversation.sessions import SessionOrder, SessionQuery, SessionWindow

    sessions = []
    with session_store() as store:
        if store is not None:
            entries = store.sessions.list_sessions(
                SessionQuery(order=SessionOrder.LAST_ACTIVE),
                SessionWindow(limit=args.limit),
                compact_rows=True,
            )
            for row in (entry.as_list_row() for entry in entries):
                session = {key: row.get(key) for key in (
                    "id", "title", "source", "started_at", "last_active", "ended_at", "message_count",
                )}
                session["reply"] = latest_reply(store, row.get("id"))
                sessions.append(session)
    jobs = [
        {**{key: job.get(key) for key in ("id", "name", "enabled", "state", "next_run_at", "last_run_at", "last_status")},
         "schedule": schedule_text(job)}
        for job in list_jobs(include_disabled=True)[:args.limit]
    ]
    return {"sessions": sessions, "cron": jobs, "sessionCount": len(sessions), "cronCount": len(jobs)}


def usage_days(store, now=None):
    """Tokens per local day for the last week, oldest first; days with no session are zeros."""
    import time
    from datetime import date, timedelta

    analytics = getattr(store, "usage_analytics", None)
    daily = getattr(analytics, "daily_usage", None)
    if not callable(daily):
        return []
    now = time.time() if now is None else now
    today = date.fromtimestamp(now)
    first = today - timedelta(days=USAGE_DAYS - 1)
    try:
        rows = daily(started_after=time.mktime(first.timetuple()) - 1)
    except Exception:
        return []
    by_day = {row.get("day"): row for row in rows if isinstance(row, dict)}
    days = []
    for offset in range(USAGE_DAYS):
        day = (first + timedelta(days=offset)).isoformat()
        row = by_day.get(day) or {}
        tokens = sum(int(row.get(key) or 0) for key in ("input_tokens", "output_tokens"))
        days.append({"day": day, "tokens": tokens, "sessions": int(row.get("sessions") or 0)})
    return days


def usage(_args):
    from persistence.conversation.usage import UsageTotalsQuery

    with session_store() as store:
        if store is not None:
            totals = store.usage.usage_totals(UsageTotalsQuery(include_archived=True))
            return {"tokens": totals.tokens, "cost_usd": totals.cost_usd, "days": usage_days(store)}
    return {"tokens": 0, "cost_usd": 0.0, "days": []}


SOURCES = {
    "oy.weather": (WeatherArgs, weather, "Fetch the current Open-Meteo weather at coordinates."),
    "oy.tasks": (TasksArgs, tasks, "List recent sessions and cron jobs in this profile, with the opening of each last reply."),
    "oy.usage": (Args, usage, "Read recorded Hermes token and cost totals for this profile, with tokens per day for the last week."),
    "oy.http_json": (HttpJsonArgs, http_json, "Fetch JSON from an exact HTTPS URL approved in this profile."),
}
PANEL_DATA_SOURCE = "oy.panel_data"
SOURCE_IDS = {*SOURCES, PANEL_DATA_SOURCE}


def openui_tools():
    """Serialize the read-only source signatures for the OpenUI prompt generator."""
    return [
        {"name": name, "description": description, "inputSchema": args.model_json_schema()}
        for name, (args, _handler, description) in SOURCES.items()
    ] + [{
        "name": PANEL_DATA_SOURCE,
        "description": "Read the latest saved snapshot of the current Home panel.",
        "inputSchema": Args.model_json_schema(),
    }]
