"""airport_board, current departures and arrivals for one airport.

Each supported airport has a *feeder*: a function that returns the raw
departures / arrivals lists for that airport in the normalised flight
shape below. ``fetch()`` picks the feeder from the cell's ``airport``
option, caches its output, trims it to the "current" window, and hands
the result to client.js.

Feeders (v1):

* ``YUL``, Montréal–Trudeau. Reads the same data admtl.com's own
  /vols/departs and /vols/arrivees pages load: the site is a Salesforce
  Experience Cloud app, and its flight list calls the Apex method
  ``OSF_FlightListingController.getFlights`` through the LWR runtime's
  ``/webruntime/api/apex/execute`` endpoint. No key.

Normalised flight::

    {"flight": "AC870", "airline": "Air Canada", "code": "CDG",
     "city": "Paris", "sched": "2026-11-22T20:15", "time": "2026-11-22T20:40",
     "actual": false, "status": "delayed", "status_raw": "Delayed",
     "codeshares": 2}

``sched`` / ``time`` are naive ISO datetimes in the airport's local time;
``fetch()`` formats them for display so client.js does no tz maths.
"""

from __future__ import annotations

import contextlib
import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

USER_AGENT = "tesserae/0.1 (+airport_board)"
HTTP_TIMEOUT_S = 15
CACHE_TTL_S = 5 * 60  # the YUL board itself refreshes every few minutes
# A board this old is still shown (flagged stale) when a refresh fails,
# past it the cell shows the error instead of hours-old flights.
STALE_MAX_S = 3 * 3600
DEFAULT_MAX_ROWS = 8
LARGE_ROWS = 10
DEFAULT_RECENT_MIN = 15
# A flight that hasn't departed / landed stays listed this long past its
# best-known time, so a late flight whose status hasn't caught up doesn't
# vanish from the board.
PENDING_GRACE = timedelta(hours=2)


# ----------------------------------------------------------------------
# Shared helpers
# ----------------------------------------------------------------------


def _int_opt(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _http_json(
    url: str, *, body: dict[str, Any] | None = None, timeout: float = HTTP_TIMEOUT_S
) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_text(url: str, *, timeout: float = HTTP_TIMEOUT_S) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _friendly_error(err: Exception, source: str) -> str:
    if isinstance(err, urllib.error.HTTPError):
        if err.code in (401, 403):
            return f"{source} refused the request (HTTP {err.code})."
        if err.code == 429:
            return f"{source} is rate-limiting requests; try again shortly."
        return f"{source} returned HTTP {err.code}."
    if isinstance(err, urllib.error.URLError):
        return f"Couldn't reach {source}."
    if isinstance(err, TimeoutError):
        return f"{source} timed out."
    return f"Couldn't read flights from {source}."


# ----------------------------------------------------------------------
# YUL feeder (admtl.com)
# ----------------------------------------------------------------------

YUL_BASE = "https://www.admtl.com"
YUL_APEX_URL = (
    f"{YUL_BASE}/webruntime/api/apex/execute?language={{lang}}&asGuest=true&htmlEncode=false"
)
# Deployment id of OSF_FlightListingController as the LWR runtime names
# it. It can change when ADM redeploys the site; _yul_discover_classname
# finds the current one from the page's view bundle.
YUL_CLASSNAME_DEFAULT = "@udd/01pMm00000AWKuH"
YUL_CLASSNAME_FILE = "yul_classname.json"
YUL_PAGES = {"departures": "/vols/departs", "arrivals": "/vols/arrivees"}

_YUL_STATUS = {
    "on time": "scheduled",
    "scheduled": "scheduled",
    "early": "early",
    "delayed": "delayed",
    "new time": "delayed",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "departed": "departed",
    "arrived": "arrived",
    "landed": "arrived",
    "boarding": "boarding",
    "final call": "boarding",
    "gate closed": "boarding",
    "diverted": "diverted",
}


def _yul_discover_classname() -> str | None:
    """Find getFlights' current ``@udd/…`` id from the departures page's
    view bundle (``/webruntime/view/<hash>/prod/<lang>/departures_view``)."""
    html = _http_text(f"{YUL_BASE}{YUL_PAGES['departures']}")
    m = re.search(r'src="(/webruntime/view/[^"]+/departures_view)"', html)
    if not m:
        return None
    bundle = _http_text(f"{YUL_BASE}{m.group(1)}", timeout=30)
    m = re.search(r'getApexInvoker\("[^"]*","(@udd/[A-Za-z0-9]+)","getFlights"', bundle)
    return m.group(1) if m else None


def _yul_classname(data_dir: Path) -> str:
    with contextlib.suppress(OSError, json.JSONDecodeError, AttributeError):
        cached = json.loads((data_dir / YUL_CLASSNAME_FILE).read_text(encoding="utf-8"))
        if isinstance(cached.get("classname"), str):
            return cached["classname"]
    return YUL_CLASSNAME_DEFAULT


def _yul_call(classname: str, page: str, lang: str) -> dict[str, Any]:
    body = {
        "namespace": "",
        "classname": classname,
        "method": "getFlights",
        "isContinuation": False,
        "params": {"language": lang, "page": page},
        "cacheable": False,
    }
    url = YUL_APEX_URL.format(lang="fr-CA" if lang == "fr" else "en-US")
    payload = _http_json(url, body=body)
    value = payload.get("returnValue") if isinstance(payload, dict) else None
    if not isinstance(value, dict) or "flightsForToday" not in value:
        raise ValueError("unexpected getFlights response")
    return value


def _parse_hhmm(base: datetime, hhmm: Any) -> datetime | None:
    """Put an ``HH:MM`` on ``base``'s date, moving it a day either way
    when it's more than 12 h off (a 23:59 update to a 00:15 flight)."""
    if not isinstance(hhmm, str):
        return None
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", hhmm)
    if not m:
        return None
    dt = base.replace(hour=int(m.group(1)) % 24, minute=int(m.group(2)), second=0)
    if dt - base > timedelta(hours=12):
        dt -= timedelta(days=1)
    elif base - dt > timedelta(hours=12):
        dt += timedelta(days=1)
    return dt


def _yul_flight(raw: dict[str, Any]) -> dict[str, Any] | None:
    try:
        sched = datetime.fromisoformat(str(raw.get("ScheduledTime"))).replace(
            second=0, microsecond=0, tzinfo=None
        )
    except ValueError:
        return None
    # Actual off/on-block time when there is one (ATD / ATA), else the
    # airline's latest estimate.
    actual = _parse_hhmm(sched, raw.get("FormattedActualBlockTime"))
    best = actual
    for key in (
        "FormattedUpdatedTime",
        "FormatedEstimatedBlockTime",  # sic, the API's spelling
        "FormattedEstimatedBlockTime",
    ):
        if best is not None:
            break
        best = _parse_hhmm(sched, raw.get(key))
    best = best or sched
    status_raw = str(raw.get("OperationalStatusDescription") or "").strip()
    codeshares = raw.get("codeShareFlights")
    return {
        "flight": str(raw.get("PublicDisplayFlightNumber") or "").strip(),
        "airline": str(raw.get("AirlineName") or "").strip(),
        "code": str(raw.get("AirportIataCode") or "").strip(),
        "city": str(raw.get("AirportNameTranslated") or raw.get("AirportName") or "").strip(),
        "sched": sched.isoformat(timespec="minutes"),
        "time": best.isoformat(timespec="minutes"),
        "actual": actual is not None,
        "status": _YUL_STATUS.get(status_raw.lower(), "unknown"),
        "status_raw": status_raw,
        "codeshares": len(codeshares) if isinstance(codeshares, list) else 0,
    }


def _yul_board(value: dict[str, Any]) -> list[dict[str, Any]]:
    flights: list[dict[str, Any]] = []
    seen: set[str] = set()
    for day in ("flightsForYesterday", "flightsForToday", "flightsForTomorrow"):
        for raw in value.get(day) or []:
            if not isinstance(raw, dict):
                continue
            uid = str(raw.get("UniqueDisplayNo") or raw.get("FlightId") or "")
            if uid and uid in seen:
                continue
            seen.add(uid)
            f = _yul_flight(raw)
            if f is not None:
                flights.append(f)
    return flights


def feed_yul(lang: str, data_dir: Path) -> dict[str, list[dict[str, Any]]]:
    """Both YUL boards, all three days, normalised. Raises on failure."""
    classname = _yul_classname(data_dir)
    try:
        raw = {page: _yul_call(classname, page, lang) for page in YUL_PAGES}
    except (urllib.error.HTTPError, ValueError, KeyError):
        # Maybe the deployment id moved: look it up once and retry.
        found = _yul_discover_classname()
        if not found or found == classname:
            raise
        with contextlib.suppress(OSError):
            (data_dir / YUL_CLASSNAME_FILE).write_text(
                json.dumps({"classname": found, "ts": time.time()}), encoding="utf-8"
            )
        raw = {page: _yul_call(found, page, lang) for page in YUL_PAGES}
    return {page: _yul_board(value) for page, value in raw.items()}


# ----------------------------------------------------------------------
# Feeder registry
# ----------------------------------------------------------------------

FeederFn = Callable[[str, Path], dict[str, list[dict[str, Any]]]]

FEEDERS: dict[str, dict[str, Any]] = {
    "YUL": {
        "name": {"en": "Montréal–Trudeau", "fr": "Montréal–Trudeau"},
        "tz": "America/Toronto",
        "source": "admtl.com",
        "feed": feed_yul,
    },
}


def choices(name: str) -> list[dict[str, str]]:
    """``choices_from`` hook: the airport select lists the feeders."""
    if name != "airports":
        return []
    return [
        {"value": code, "label": f"{code}, {meta['name']['en']}"} for code, meta in FEEDERS.items()
    ]


# ----------------------------------------------------------------------
# Window + formatting
# ----------------------------------------------------------------------


def _in_window(f: dict[str, Any], now: datetime, recent: timedelta) -> bool:
    sched = datetime.fromisoformat(f["sched"])
    best = datetime.fromisoformat(f["time"])
    status = f["status"]
    if status in ("departed", "arrived"):
        return best >= now - recent
    if status == "cancelled":
        return sched >= now - recent
    return best >= now - PENDING_GRACE and max(sched, best) >= now - recent


def _fmt_time(dt: datetime, fmt: str) -> str:
    if fmt == "12h":
        h = dt.hour % 12 or 12
        return f"{h}:{dt.minute:02d}{'a' if dt.hour < 12 else 'p'}"
    return f"{dt.hour:02d}:{dt.minute:02d}"


def _present(
    flights: list[dict[str, Any]], now: datetime, recent: timedelta, rows: int, fmt: str
) -> list[dict[str, Any]]:
    current = [f for f in flights if _in_window(f, now, recent)]
    current.sort(key=lambda f: (f["sched"], f["flight"]))
    out = []
    for f in current[:rows]:
        sched = datetime.fromisoformat(f["sched"])
        best = datetime.fromisoformat(f["time"])
        out.append(
            {
                **f,
                "sched": _fmt_time(sched, fmt),
                "time": _fmt_time(best, fmt),
                "changed": best != sched and f["status"] != "cancelled",
                "delay_min": int((best - sched).total_seconds() // 60),
                "next_day": sched.date() > now.date(),
            }
        )
    return out


# ----------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------


def _read_cache(path: Path) -> dict[str, Any] | None:
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return cached if isinstance(cached, dict) and "boards" in cached else None


def fetch(
    options: dict[str, Any], settings: dict[str, Any], *, ctx: dict[str, Any]
) -> dict[str, Any]:
    del settings
    code = str(options.get("airport") or "YUL").strip().upper()
    feeder = FEEDERS.get(code)
    if feeder is None:
        supported = ", ".join(FEEDERS)
        return {"error": f"No flight feed for {code or 'that airport'} yet ({supported} only)."}
    lang = "fr" if str(options.get("language") or "en").lower().startswith("fr") else "en"
    # The large display always shows the next 10 flights; the client trims
    # smaller cells down to max_rows, so send at least LARGE_ROWS.
    rows = max(_int_opt(options.get("max_rows"), DEFAULT_MAX_ROWS, 1, 30), LARGE_ROWS)
    recent = timedelta(minutes=_int_opt(options.get("recent_minutes"), DEFAULT_RECENT_MIN, 0, 240))
    fmt = "12h" if str(options.get("time_format")) == "12h" else "24h"

    data_dir = Path(ctx["data_dir"])
    data_dir.mkdir(parents=True, exist_ok=True)
    cache_path = data_dir / f"board_{code}_{lang}.json"
    cached = _read_cache(cache_path)
    age = time.time() - float(cached.get("ts") or 0) if cached else None
    stale = False
    error = None

    if cached is not None and age is not None and age < CACHE_TTL_S and not ctx.get("fresh"):
        boards = cached["boards"]
    else:
        try:
            boards = feeder["feed"](lang, data_dir)
        except Exception as err:  # never raise into the renderer
            error = _friendly_error(err, feeder["source"])
            boards = None
        if boards is not None:
            with contextlib.suppress(OSError):
                cache_path.write_text(
                    json.dumps({"ts": time.time(), "boards": boards}), encoding="utf-8"
                )
            age = 0.0
        elif cached is not None and age is not None and age < STALE_MAX_S:
            boards = cached["boards"]
            stale = True
        else:
            return {"error": error or "No flight data."}

    tz = ZoneInfo(feeder["tz"])
    now = datetime.now(tz).replace(tzinfo=None, second=0, microsecond=0)
    updated = datetime.now(tz) - timedelta(seconds=age or 0)
    return {
        "airport": {"code": code, "name": feeder["name"][lang]},
        "updated": _fmt_time(updated.replace(tzinfo=None), fmt),
        "stale": stale,
        "time_format": fmt,
        "departures": _present(boards.get("departures") or [], now, recent, rows, fmt),
        "arrivals": _present(boards.get("arrivals") or [], now, recent, rows, fmt),
    }
