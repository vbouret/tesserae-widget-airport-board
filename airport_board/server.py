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
     "codeshares": 2, "callsign": "ACA870"}

``sched`` / ``time`` are naive ISO datetimes in the airport's local time;
``fetch()`` formats them for display so client.js does no tz maths.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

USER_AGENT = "tesserae/0.1 (+airport_board)"
HTTP_TIMEOUT_S = 15
CACHE_TTL_S = 60  # the YUL board itself refreshes every few minutes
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


# FlightId looks like "[1206JZA7883YULYYZ": MMDD + the operating callsign
# (ICAO airline + number, which can differ from the marketed number: AC7883
# is flown as JZA7883) + origin + destination.
_YUL_FLIGHT_ID = re.compile(r"^\W?\d{4}([A-Z0-9]{3}\d{1,4}[A-Z]?)[A-Z]{3}[A-Z]{3}$")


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
        "callsign": _yul_callsign(raw),
    }


def _yul_callsign(raw: dict[str, Any]) -> str:
    m = _YUL_FLIGHT_ID.match(str(raw.get("FlightId") or "").strip().upper())
    return m.group(1) if m else ""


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
        # Reference point + half-sides (deg lat, deg lon) of the OpenSky
        # scan box: 4 * 8 * 12 = 384 sq deg (about 890 x 935 km each way from
        # the airport), just under the 400 sq deg tier, so a scan costs 3
        # credits (measured, ~165 KB) and sees an arrival from about one
        # hour of cruise out. Over 400 sq deg it costs 4.
        "iata": "YUL",
        "pos": (45.4706, -73.7408),
        "box": (8.0, 12.0),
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


def _is_past(f: dict[str, Any], now: datetime) -> bool:
    """Already gone (departed / landed, or a cancellation whose slot has passed)."""
    if f["status"] in ("departed", "arrived"):
        return True
    return f["status"] == "cancelled" and datetime.fromisoformat(f["sched"]) < now


def _select(
    flights: list[dict[str, Any]],
    now: datetime,
    recent: timedelta,
    rows: int,
    max_past: int | None = None,
) -> list[dict[str, Any]]:
    """The board's rows, soonest first. At most ``max_past`` already-gone
    flights (the most recent ones) are kept, so a long "keep departed /
    landed" window never crowds out the upcoming flights."""
    key = lambda f: (f["time"], f["sched"], f["flight"])  # noqa: E731
    current = [f for f in flights if _in_window(f, now, recent)]
    current.sort(key=key)
    if max_past is not None:
        past = [f for f in current if _is_past(f, now)]
        drop = {id(f) for f in past[: max(len(past) - max_past, 0)]}
        current = [f for f in current if id(f) not in drop]
    return [dict(f) for f in current[:rows]]


def _format(flights: list[dict[str, Any]], now: datetime, fmt: str) -> list[dict[str, Any]]:
    out = []
    for f in flights:
        sched = datetime.fromisoformat(f["sched"])
        best = datetime.fromisoformat(f["time"])
        out.append(
            {
                **f,
                "sched": _fmt_time(sched, fmt),
                "time": _fmt_time(best, fmt),
                "changed": best != sched and f["status"] != "cancelled",
                "delay_min": int((best - sched).total_seconds() // 60),
                "next_day": best.date() > now.date(),
            }
        )
    return out


# ----------------------------------------------------------------------
# Aircraft type (OpenSky Network)
# ----------------------------------------------------------------------
#
# The airport feeds carry no aircraft type, so it is looked up from live
# ADS-B data, spending as few OpenSky credits as possible:
#
# * ONE ``/states/all`` call over a box around the airport (kept under
#   400 sq deg, so it costs 3 credits, and reaches ~900 km out, an hour of
#   cruise) lists every aircraft in the air or
#   on the ground nearby, with its ICAO24 and callsign. Callsign
#   ``JZA7883`` is matched to the callsign the feed gives for board flight
#   ``AC7883`` (admtl's FlightId); the airline table below is only a fallback.
# * ICAO24 -> type code comes from OpenSky's free aircraft database,
#   reduced to airliners only and shipped in the repo as
#   data/airliners.tsv + data/tar1090_airliners.tsv, all columns kept (refresh by hand with scripts/refresh_airliners.py). No per-aircraft API call exists any more (HTTP 410).
# * The scan is skipped unless a flight on the visible board still lacks
#   a type AND is inside its visibility window (a departure from ~45 min
#   before to ~35 min after its time, an arrival from ~80 min before to
#   ~10 min after). Flights with no callsign we can derive are
#   never worth a scan. Scans are spaced (2 to 5 min), a resolved flight
#   is never looked up again, and a daily credit budget plus OpenSky's own
#   ``X-Rate-Limit-Remaining`` header put a hard stop on spending.
# * Flights not yet seen show the type that flight number last flew
#   (flagged ``aircraft_est``), which is usually right.

OPENSKY_API = "https://opensky-network.org/api"
OPENSKY_TOKEN_URL = (
    "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token"
)
AC_STATE_FILE = "opensky_state.json"
# Airliner indexes (icao24, typecode, registration, model, ...), shipped in
# the repo and never downloaded at runtime (see scripts/refresh_airliners.py).
# Looked up in this order: OpenSky's database, then tar1090-db, which lists
# newer aircraft OpenSky lacks.
_DATA = Path(__file__).resolve().parent / "data"
AC_TYPES_PATHS = (_DATA / "airliners.tsv", _DATA / "tar1090_airliners.tsv")
AC_DEFAULT_BUDGET = 2500  # of OpenSky's 4000 daily credits for a registered user
AC_BUDGET_FLOOR = 150  # stop when OpenSky says this few credits remain
# adsbdb.com: callsign -> route (origin, destination). Pairs airline callsigns
# that do not carry the flight number (Swiss "SWR1LE" is flight LX86) with the
# board by route, then caches every answer.
ADSBDB_API = "https://api.adsbdb.com/v0/callsign"
ADSBDB_TIMEOUT_S = 5
ADSBDB_MAX_PER_SCAN = 6  # new callsigns asked per scan, so a scan stays quick
ROUTE_KEEP_S = 14 * 86400
ROUTE_MISS_RETRY_S = 6 * 3600
AC_SCAN_BUSY_S = 120  # something is about to enter or leave the box
AC_SCAN_IDLE_S = 300
AC_FLIGHT_KEEP_S = 36 * 3600
AC_TYPICAL_MAX = 5000

# IATA airline code -> ICAO callsign prefixes that fly its flight numbers
# (including regional partners). Callsign digits equal the flight number
# for most airlines; flights from airlines not listed are simply skipped.
_IATA_TO_ICAO: dict[str, tuple[str, ...]] = {
    "AC": ("ACA", "ROU", "JZA", "PVL", "SKV"), "QK": ("JZA",), "WS": ("WJA", "WSW", "WEN"), "TS": ("TSC",),
    "PD": ("POE",), "F8": ("FLE",), "WG": ("SWG",), "3H": ("AIE",), "5T": ("ACI",),
    "AF": ("AFR",), "KL": ("KLM",), "BA": ("BAW",), "LH": ("DLH",), "LX": ("SWR",),
    "OS": ("AUA",), "SN": ("BEL",), "TP": ("TAP",), "IB": ("IBE",), "AZ": ("ITY",),
    "EI": ("EIN",), "TK": ("THY",), "EK": ("UAE",), "QR": ("QTR",), "EY": ("ETD",),
    "AT": ("RAM",), "ET": ("ETH",), "AI": ("AIC",), "CA": ("CCA",), "MU": ("CES",),
    "NH": ("ANA",), "JL": ("JAL",), "KE": ("KAL",), "BR": ("EVA",), "CX": ("CPA",),
    "SQ": ("SIA",), "LA": ("LAN",), "AV": ("AVA", "TAI", "LRC"), "CM": ("CMP",), "AM": ("AMX",),
    "Y4": ("VOI",), "VB": ("VIV",), "DL": ("DAL", "EDV", "SKW", "RPA", "GJS"),
    "UA": ("UAL", "SKW", "GJS", "RPA", "ASQ"),
    "AA": ("AAL", "ENY", "RPA", "PDT", "SKW", "ASH", "JIA"),
    "B6": ("JBU",), "WN": ("SWA",), "NK": ("NKS",), "F9": ("FFT",), "G4": ("AAY",),
    "AS": ("ASA",), "HA": ("HAL",), "SY": ("SCX",), "TX": ("FWI",), "OZ": ("AAR",),
}

# ICAO type codes of airliners (jets and commuter turboprops). The local
# index keeps only these, so it stays small (a few hundred KB) and is
# shipped in the repo: business jets, GA and helicopters are never stored.
_AIRLINER_RE = re.compile(
    r"^(?:A(?:19N|20N|21N|30[06B]|310|31[89]|32[01]|33[2-9]|34[2-6]|35[9K]|388)"
    r"|BCS[13]|B3(?:7M|8M|9M|XM)|B7[0-8][0-9A-Z]|B46[1-3]|MD(?:8\d|90|11)|DC(?:10|9\d?)"
    r"|E(?:135|145|170|175|190|195|290|295|35L|45X|75[LS])|CRJ[1279X]|DH8[A-D]"
    r"|AT(?:4[3-6]|7[2-6])|SF34|JS(?:31|32|41)|D328|SB20|F(?:50|70|100|28)|RJ(?:70|85|1H)"
    r"|C919|SU95|IL(?:62|76|86|96)|T(?:134|154|204))$"
)
_FLIGHT_RE = re.compile(r"^([A-Z0-9]{2})\s*0*(\d{1,4})[A-Z]?$")
_CALLSIGN_RE = re.compile(r"^([A-Z]{3})0*(\d{1,4})$")
_PREFIX_RE = re.compile(r"^([A-Z]{3})[A-Z0-9]{1,4}$")


def _ac_load(data_dir: Path) -> dict[str, Any]:
    try:
        state = json.loads((data_dir / AC_STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    for key in ("flights", "typical", "hexes", "routes"):
        if not isinstance(state.get(key), dict):
            state[key] = {}
    return state


def _ac_save(data_dir: Path, state: dict[str, Any]) -> None:
    path = data_dir / AC_STATE_FILE
    tmp = path.with_suffix(".tmp")
    with contextlib.suppress(OSError):
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # holds a bearer token
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, path)


def _ac_flight_key(f: dict[str, Any]) -> str:
    return f"{f['flight']}|{str(f['sched'])[:10]}"


def _ac_candidates_key(f: dict[str, Any]) -> list[tuple[str, str]]:
    """(ICAO airline, number) pairs this board flight can be flying as, best first.

    The operating callsign from the feed comes first. Its 3-letter prefix
    is not always the ICAO code the aircraft transmits (the feed says
    RPU3575, the transponder RPA3575), so the guesses from the commercial
    flight number through the airline table follow as a second attempt.
    """
    keys: list[tuple[str, str]] = []
    m = _CALLSIGN_RE.match(str(f.get("callsign") or "").strip().upper())
    if m:
        keys.append((m.group(1), m.group(2)))
    m = _FLIGHT_RE.match(str(f.get("flight") or "").replace(" ", ""))
    if m:
        keys += [(icao, m.group(2)) for icao in _IATA_TO_ICAO.get(m.group(1), ())]
    return list(dict.fromkeys(keys))


def _ac_horizon(kind: str, f: dict[str, Any], now: datetime) -> tuple[bool, bool]:
    """(worth a scan now, about to enter or leave the box)."""
    if f["status"] == "cancelled" or not _ac_candidates_key(f):
        return False, False
    mins = (datetime.fromisoformat(f["time"]) - now).total_seconds() / 60
    if kind == "departures":
        return -35 <= mins <= 45, -20 <= mins <= 20
    # An arrival is in the box for about an hour, so it is never urgent
    # until it is on final; a departure's window is short.
    return -10 <= mins <= 80, -5 <= mins <= 15


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 12742 * math.asin(math.sqrt(a))


def _ac_request(url: str, *, token: str | None = None, form: dict[str, str] | None = None):
    headers = {"User-Agent": USER_AGENT}
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
        return json.loads(resp.read().decode("utf-8")), getattr(resp, "headers", None) or {}


def _ac_token(state: dict[str, Any], client_id: str, client_secret: str, now_ts: float) -> str:
    if state.get("token") and float(state.get("token_exp") or 0) > now_ts + 60:
        return str(state["token"])
    body, _ = _ac_request(
        OPENSKY_TOKEN_URL,
        form={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        },
    )
    state["token"] = str(body["access_token"])
    state["token_exp"] = now_ts + float(body.get("expires_in") or 1800)
    return state["token"]


def _ac_scan_cost(feeder: dict[str, Any]) -> int:
    """OpenSky credits one /states/all call over the feeder's box costs."""
    dlat, dlon = feeder["box"]
    area = 4 * dlat * dlon  # sq deg
    return 1 if area <= 25 else 2 if area <= 100 else 3 if area <= 400 else 4


def _ac_states(state: dict[str, Any], feeder: dict[str, Any], token: str):
    """One /states/all call over the airport box.

    Returns ``(index, loose)``: aircraft with a numeric callsign by (ICAO
    airline, number), and the rest (alphanumeric callsigns such as SWR1LE)
    by 3-letter prefix.
    """
    lat, lon = feeder["pos"]
    dlat, dlon = feeder["box"]
    query = urllib.parse.urlencode(
        {
            "lamin": round(lat - dlat, 3),
            "lamax": round(lat + dlat, 3),
            "lomin": round(lon - dlon, 3),
            "lomax": round(lon + dlon, 3),
        }
    )
    body, headers = _ac_request(f"{OPENSKY_API}/states/all?{query}", token=token)
    remaining = headers.get("X-Rate-Limit-Remaining") if headers else None
    if remaining is not None and str(remaining).isdigit():
        state["remaining"] = int(remaining)
    index: dict[tuple[str, str], list[tuple[str, float]]] = {}
    loose: dict[str, list[dict[str, Any]]] = {}  # prefix -> aircraft with a non-numeric callsign
    for sv in body.get("states") or []:
        try:
            cs = str(sv[1] or "").strip().upper()
            if sv[5] is None or sv[6] is None:
                continue
            km = _haversine_km(lat, lon, float(sv[6]), float(sv[5]))
            hx = str(sv[0]).lower()
            m = _CALLSIGN_RE.match(cs)
            if m:
                index.setdefault((m.group(1), m.group(2)), []).append((hx, km))
            elif (p := _PREFIX_RE.match(cs)) is not None:
                loose.setdefault(p.group(1), []).append(
                    {
                        "cs": cs, "hex": hx, "km": km, "lat": float(sv[6]), "lon": float(sv[5]),
                        "gnd": bool(sv[8]), "vel": float(sv[9] or 0), "track": sv[10],
                    }
                )
        except (IndexError, TypeError, ValueError):
            continue
    return index, loose


def _ac_lookup_types(wanted: set[str]) -> dict[str, str]:
    """icao24 -> ICAO type code, from the shipped airliner indexes in order.

    Each file is a TSV with a header row and every column its source
    publishes; only ``icao24`` and ``typecode`` are used here.
    """
    found: dict[str, str] = {}
    for path in AC_TYPES_PATHS:
        rest = wanted - found.keys()
        if not rest:
            break
        with contextlib.suppress(OSError, ValueError), path.open(encoding="utf-8") as fh:
            head = fh.readline().rstrip("\n").split("\t")
            i_hex, i_type = head.index("icao24"), head.index("typecode")
            for line in fh:
                cols = line.rstrip("\n").split("\t")
                if len(cols) > max(i_hex, i_type) and cols[i_hex] in rest:
                    found[cols[i_hex]] = cols[i_type]
                    if len(found) == len(wanted):
                        break
    return found


def _ac_resolve(state: dict[str, Any], data_dir: Path, now_ts: float) -> None:
    """hex -> type for every flight we know the aircraft of (no network)."""
    pending = {
        e["hex"] for e in state["flights"].values() if e.get("hex") and "type" not in e
    }
    pending -= {h for h in pending if h in state["hexes"]}
    if pending:
        state["hexes"].update(_ac_lookup_types(pending))
        for hx in pending:
            state["hexes"].setdefault(hx, "")  # not in the database: don't retry
    for key, e in state["flights"].items():
        if e.get("hex") and "type" not in e and e["hex"] in state["hexes"]:
            e["type"] = state["hexes"][e["hex"]]
            if e["type"]:
                state["typical"][key.split("|")[0]] = [e["type"], now_ts]


def _route_for(state: dict[str, Any], callsign: str, now_ts: float, budget: list[int]) -> list[str]:
    """[origin IATA, destination IATA] for a callsign ([] when unknown), cached.

    ``budget`` is a one-item counter of network lookups left in this scan.
    """
    hit = state["routes"].get(callsign)
    if hit and (hit[0] or now_ts - float(hit[2]) < ROUTE_MISS_RETRY_S):
        return [hit[0], hit[1]] if hit[0] else []
    if budget[0] <= 0 or now_ts < float(state.get("adsbdb_blocked_until") or 0):
        return []
    budget[0] -= 1
    req = urllib.request.Request(
        f"{ADSBDB_API}/{urllib.parse.quote(callsign)}", headers={"User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.urlopen(req, timeout=ADSBDB_TIMEOUT_S) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        route = (body.get("response") or {}).get("flightroute") or {}
        origin = str((route.get("origin") or {}).get("iata_code") or "").upper()
        dest = str((route.get("destination") or {}).get("iata_code") or "").upper()
    except urllib.error.HTTPError as err:
        if err.code != 404:
            state["adsbdb_blocked_until"] = now_ts + 600
            return []
        origin = dest = ""
    except (urllib.error.URLError, OSError, ValueError, AttributeError):
        state["adsbdb_blocked_until"] = now_ts + 600  # down: keep the board working
        return []
    state["routes"][callsign] = [origin, dest, now_ts]
    return [origin, dest] if origin else []


def _bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def _plausible(kind: str, a: dict[str, Any], feeder: dict[str, Any], mins: float) -> bool:
    """Could this aircraft be the board flight, judging by where it is and where it heads?

    Keeps the adsbdb lookups to a few candidates instead of every
    alphanumeric callsign of the airline in the box.
    """
    if kind == "departures":
        return a["km"] <= 150  # on the ground, or just airborne
    if a["gnd"]:
        return a["km"] <= 10  # landed / taxiing in
    track = a["track"]
    if track is None or a["vel"] < 60:
        return False
    lat, lon = feeder["pos"]
    off = abs((_bearing(a["lat"], a["lon"], lat, lon) - float(track) + 180) % 360 - 180)
    eta = a["km"] / (a["vel"] * 3.6) * 60
    return off <= 45 and abs(eta - mins) <= 45  # heading in, and the ETA is in the right region


def _ac_route_match(
    state: dict[str, Any],
    feeder: dict[str, Any],
    kind: str,
    f: dict[str, Any],
    loose: dict[str, list[dict[str, Any]]],
    claimed: set[str],
    now: datetime,
    now_ts: float,
    budget: list[int],
) -> str | None:
    """Hex of an aircraft whose callsign is not the flight number but whose
    route is exactly this flight's: same airline prefix, origin and destination."""
    mins = (datetime.fromisoformat(f["time"]) - now).total_seconds() / 60
    home = feeder["iata"]
    want = (str(f.get("code") or "").upper(), home) if kind == "arrivals" else (home, str(f.get("code") or "").upper())
    prefixes = {k[0] for k in _ac_candidates_key(f)}
    if (m := _PREFIX_RE.match(str(f.get("callsign") or "").strip().upper())) is not None:
        prefixes.add(m.group(1))
    best: tuple[float, str] | None = None
    for prefix in prefixes:
        for a in loose.get(prefix, ()):
            if a["hex"] in claimed or not _plausible(kind, a, feeder, mins):
                continue
            if tuple(_route_for(state, a["cs"], now_ts, budget)) == want and (
                best is None or a["km"] < best[0]
            ):
                best = (a["km"], a["hex"])
    return best[1] if best else None


def _ac_scan(
    state: dict[str, Any],
    feeder: dict[str, Any],
    settings: dict[str, Any],
    boards: dict[str, list[dict[str, Any]]],
    now: datetime,
    now_ts: float,
) -> None:
    """Spend at most one credit, and only when it can pay off."""
    cid = str(settings.get("opensky_client_id") or "").strip()
    secret = str(settings.get("opensky_client_secret") or "").strip()
    budget = _int_opt(settings.get("opensky_daily_budget"), AC_DEFAULT_BUDGET, 50, 3800)
    if not (cid and secret):
        return
    todo: list[tuple[str, dict[str, Any]]] = []
    prime = False
    for kind, flights in boards.items():
        for f in flights:
            if state["flights"].get(_ac_flight_key(f), {}).get("hex"):
                continue  # aircraft already identified
            worth, soon = _ac_horizon(kind, f, now)
            if worth:
                todo.append((kind, f))
                prime = prime or soon
    if not todo or now_ts < float(state.get("blocked_until") or 0):
        return
    day = time.strftime("%Y-%m-%d", time.gmtime(now_ts))
    if state.get("day") != day:
        state.update(day=day, used=0, remaining=None)
    used = int(state.get("used") or 0)
    remaining = state.get("remaining")
    cost = _ac_scan_cost(feeder)
    if used + cost > budget or (remaining is not None and remaining < AC_BUDGET_FLOOR + cost):
        return
    gap = AC_SCAN_BUSY_S if prime else AC_SCAN_IDLE_S
    if used > 0.8 * budget:
        gap *= 3  # nearly out: stretch the interval instead of stopping dead
    if now_ts - float(state.get("last_scan") or 0) < gap:
        return
    state["last_scan"] = now_ts
    try:
        token = _ac_token(state, cid, secret, now_ts)
        index, loose = _ac_states(state, feeder, token)
    except urllib.error.HTTPError as err:
        if err.code == 429:
            retry = err.headers.get("X-Rate-Limit-Retry-After-Seconds") if err.headers else None
            state["blocked_until"] = now_ts + (float(retry) if retry else 3600)
        elif err.code in (401, 403):
            state["token"] = None
            state["blocked_until"] = now_ts + 600
        return
    except (urllib.error.URLError, OSError, ValueError, KeyError):
        return
    state["used"] = used + cost
    unmatched: list[tuple[str, dict[str, Any]]] = []
    for kind, f in todo:
        # First key that has an aircraft wins (exact callsign before guesses);
        # several aircraft on that key: the nearest to the airport.
        cands = next((index[k] for k in _ac_candidates_key(f) if index.get(k)), [])
        if cands:
            hx = min(cands, key=lambda c: c[1])[0]
            state["flights"][_ac_flight_key(f)] = {"hex": hx, "ts": now_ts}
        else:
            unmatched.append((kind, f))
    # Second chance by route for callsigns that are not the flight number.
    claimed = {e["hex"] for e in state["flights"].values() if e.get("hex")}
    budget = [ADSBDB_MAX_PER_SCAN]
    for kind, f in unmatched:
        hx = _ac_route_match(state, feeder, kind, f, loose, claimed, now, now_ts, budget)
        if hx:
            claimed.add(hx)
            state["flights"][_ac_flight_key(f)] = {"hex": hx, "ts": now_ts}


def _ac_prune(state: dict[str, Any], now_ts: float) -> None:
    state["flights"] = {
        k: v for k, v in state["flights"].items() if now_ts - float(v.get("ts") or 0) < AC_FLIGHT_KEEP_S
    }
    # Airliner caches are permanent (hex -> type and flight -> usual type),
    # bounded only in size; "not an airliner" memos live as long as their flight.
    typical = sorted(state["typical"].items(), key=lambda kv: float(kv[1][1]), reverse=True)
    state["typical"] = dict(typical[:AC_TYPICAL_MAX])
    state["routes"] = {
        k: v for k, v in state["routes"].items() if now_ts - float(v[2]) < ROUTE_KEEP_S
    }
    live = {v.get("hex") for v in state["flights"].values()}
    state["hexes"] = {h: t for h, t in state["hexes"].items() if t or h in live}


def _ac_annotate(
    feeder: dict[str, Any],
    settings: dict[str, Any],
    data_dir: Path,
    boards: dict[str, list[dict[str, Any]]],
    now: datetime,
) -> dict[str, Any] | None:
    """Add ``aircraft`` / ``aircraft_est`` to the selected flights, in place.

    Never raises; returns a small credit summary for the cell (or None
    unless aircraft type is enabled and an OpenSky client is configured).
    """
    if not settings.get("aircraft_type_enabled"):
        return None
    if not (settings.get("opensky_client_id") and settings.get("opensky_client_secret")):
        return None
    if not feeder.get("pos"):
        return None
    state = _ac_load(data_dir)
    now_ts = time.time()
    try:
        _ac_prune(state, now_ts)
        _ac_scan(state, feeder, settings, boards, now, now_ts)
        _ac_resolve(state, data_dir, now_ts)
    except Exception:  # an enrichment must never break the board
        pass
    for flights in boards.values():
        for f in flights:
            entry = state["flights"].get(_ac_flight_key(f)) or {}
            typical = state["typical"].get(f["flight"])
            if entry.get("type"):
                f["aircraft"], f["aircraft_est"] = entry["type"], False
            elif typical:
                f["aircraft"], f["aircraft_est"] = typical[0], True
    _ac_save(data_dir, state)
    return {
        "used": int(state.get("used") or 0),
        "budget": _int_opt(settings.get("opensky_daily_budget"), AC_DEFAULT_BUDGET, 50, 3800),
        "remaining": state.get("remaining"),
    }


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
    code = str(options.get("airport") or "YUL").strip().upper()
    feeder = FEEDERS.get(code)
    if feeder is None:
        supported = ", ".join(FEEDERS)
        return {"error": f"No flight feed for {code or 'that airport'} yet ({supported} only)."}
    lang = "fr" if str(options.get("language") or "en").lower().startswith("fr") else "en"
    # The large display always shows the next 10 flights; the client trims
    # smaller cells down to max_rows, so send at least LARGE_ROWS.
    max_rows = _int_opt(options.get("max_rows"), DEFAULT_MAX_ROWS, 1, 30)
    rows = max(max_rows, LARGE_ROWS)
    # At least half of the rows shown (the large display shows LARGE_ROWS,
    # smaller cells show max_rows) must be upcoming flights.
    max_past = min(max_rows, LARGE_ROWS) // 2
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
    shown = {
        "departures": _select(boards.get("departures") or [], now, recent, rows, max_past),
        "arrivals": _select(boards.get("arrivals") or [], now, recent, rows, max_past),
    }
    opensky = _ac_annotate(feeder, settings, data_dir, shown, now)
    out = {
        "airport": {"code": code, "name": feeder["name"][lang]},
        "updated": _fmt_time(updated.replace(tzinfo=None), fmt),
        "stale": stale,
        "time_format": fmt,
        "departures": _format(shown["departures"], now, fmt),
        "arrivals": _format(shown["arrivals"], now, fmt),
    }
    if opensky is not None:
        out["opensky"] = opensky
    return out

