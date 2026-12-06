"""Smoke tests for airport_board.

fetch() is exercised against a canned admtl.com getFlights payload built
relative to "now" in Montréal, so the current-window logic is tested the
same way the board sees it live. The render test goes through the dev
/_test/render route at every supported size with urlopen mocked.
"""

from __future__ import annotations

import importlib.util
import json
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

_SERVER_PATH = Path(__file__).resolve().parent.parent / "server.py"


def _load_server() -> Any:
    spec = importlib.util.spec_from_file_location("airport_board_server_under_test", _SERVER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


server = _load_server()

NOW = datetime.now(ZoneInfo("America/Toronto")).replace(tzinfo=None, second=0, microsecond=0)


def _raw(num: str, code: str, city: str, offset_min: int, status: str, **times: int) -> dict:
    sched = NOW + timedelta(minutes=offset_min)
    raw = {
        "PublicDisplayFlightNumber": num,
        "AirlineName": "Test Air",
        "AirportIataCode": code,
        "AirportNameTranslated": city,
        "ScheduledTime": sched.strftime("%Y-%m-%dT%H:%M:00"),
        "FormattedScheduledTime": sched.strftime("%H:%M"),
        "OperationalStatusDescription": status,
        "TerminalGate": "A12",
        "UniqueDisplayNo": f"{num}{sched:%Y%m%d}",
        "codeShareFlights": ["XX1", "YY2"],
    }
    for key, delta in times.items():
        raw[key] = (sched + timedelta(minutes=delta)).strftime("%H:%M")
    return raw


def _payload(page: str) -> dict:
    flights = [
        # Left an hour ago, outside the 15-min recent window: dropped.
        _raw("OLD1", "YYZ", "Toronto", -70, "Departed", FormattedActualBlockTime=0),
        # Left 5 minutes ago: kept.
        _raw("JUST1", "BOS", "Boston", -10, "Departed", FormattedActualBlockTime=5),
        # Delayed by 40 minutes: kept, new time shown.
        _raw("LATE1", "CDG", "Paris", 20, "Delayed", FormattedUpdatedTime=40),
        _raw("CANX1", "LGA", "New York", 30, "Cancelled"),
        _raw("NEXT1", "YVR", "Vancouver", 60, "On time"),
    ]
    if page == "arrivals":
        flights = [
            {**f, "PublicDisplayFlightNumber": "A" + f["PublicDisplayFlightNumber"]}
            for f in flights
        ]
    return {
        "returnValue": {
            "flightsForYesterday": [],
            "flightsForToday": flights,
            "flightsForTomorrow": [],
        }
    }


class _FakeResp:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *a: object) -> bool:
        return False


def _fake_urlopen(req: Any, timeout: float = 0) -> _FakeResp:
    page = json.loads(req.data)["params"]["page"]
    return _FakeResp(json.dumps(_payload(page)).encode())


def test_fetch_window_and_shape(tmp_path: Path) -> None:
    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        out = server.fetch({"airport": "YUL"}, {}, ctx={"data_dir": str(tmp_path)})
    assert "error" not in out
    deps = [f["flight"] for f in out["departures"]]
    assert deps == ["JUST1", "CANX1", "LATE1", "NEXT1"]
    assert out["arrivals"][0]["flight"] == "AJUST1"
    late = out["departures"][2]
    assert late["status"] == "delayed" and late["changed"] is True
    assert late["time"] == (NOW + timedelta(minutes=60)).strftime("%H:%M")
    assert late["actual"] is False and late["delay_min"] == 40
    assert out["departures"][0]["actual"] is True
    assert "gate" not in out["departures"][0]
    assert out["departures"][1]["status"] == "cancelled"
    assert out["departures"][0]["codeshares"] == 2


def test_fetch_uses_cache_then_stale(tmp_path: Path) -> None:
    ctx = {"data_dir": str(tmp_path)}
    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        server.fetch({}, {}, ctx=ctx)
    # Cached: no network call at all.
    with patch("urllib.request.urlopen", side_effect=AssertionError("no fetch")):
        assert server.fetch({}, {}, ctx=ctx)["stale"] is False
    # Forced refresh fails: the cached board comes back flagged stale.
    boom = urllib.error.URLError("down")
    with patch("urllib.request.urlopen", side_effect=boom):
        out = server.fetch({}, {}, ctx={**ctx, "fresh": True})
    assert out["stale"] is True and out["departures"]


def test_fetch_errors_are_friendly(tmp_path: Path) -> None:
    out = server.fetch({"airport": "JFK"}, {}, ctx={"data_dir": str(tmp_path)})
    assert "JFK" in out["error"]
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
        out = server.fetch({}, {}, ctx={"data_dir": str(tmp_path)})
    assert out == {"error": "Couldn't reach admtl.com."}


def test_12h_clock(tmp_path: Path) -> None:
    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        out = server.fetch({"time_format": "12h"}, {}, ctx={"data_dir": str(tmp_path)})
    assert out["departures"][0]["sched"][-1] in "ap"


def test_parse_hhmm_crosses_midnight() -> None:
    base = datetime(2026, 11, 22, 0, 15)
    assert server._parse_hhmm(base, "23:59") == datetime(2026, 11, 21, 23, 59)
    base = datetime(2026, 11, 22, 23, 50)
    assert server._parse_hhmm(base, "00:20") == datetime(2026, 11, 23, 0, 20)


def test_choices_lists_feeders() -> None:
    assert [c["value"] for c in server.choices("airports")] == ["YUL"]


@pytest.mark.parametrize("size", ["sm", "md", "lg"])
def test_widget_renders(client: Any, size: str) -> None:
    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        resp = client.get(f"/_test/render?plugin=airport_board&size={size}&fresh=1")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert 'data-plugin="airport_board"' in body
    assert "LATE1" in body


# ---------------------------------------------------------------- aircraft type


def test_airliner_filter() -> None:
    ok = ["A20N", "A21N", "B738", "B38M", "B789", "E190", "DH8D", "CRJ9", "BCS3", "AT76"]
    assert all(server._AIRLINER_RE.match(t) for t in ok)
    assert not any(server._AIRLINER_RE.match(t) for t in ("C172", "GLF5", "E55P", "A109", "PC12"))


def test_shipped_airliner_indexes() -> None:
    assert all(p.exists() for p in server.AC_TYPES_PATHS)
    # In OpenSky's file (C-GJZD, a Dash 8-400) ...
    assert server._ac_lookup_types({"c05efa"}) == {"c05efa": "DH8D"}
    # ... and only in tar1090's (C-GYLY, an A220-300; AC412's aircraft).
    assert server._ac_lookup_types({"c0853f"}) == {"c0853f": "BCS3"}
    assert server._ac_lookup_types({"000000"}) == {}


def _opensky_urlopen(calls: list[str]):
    lat, lon = server.FEEDERS["YUL"]["pos"]

    def fake(req: Any, timeout: float = 0) -> _FakeResp:
        url = req.full_url
        calls.append(url)
        if "openid-connect/token" in url:
            return _FakeResp(json.dumps({"access_token": "t", "expires_in": 1800}).encode())
        if "api.adsbdb.com/v0/callsign/" in url:
            cs = url.rsplit("/", 1)[1]
            routes = {"SWR1LE": ("ZRH", "YUL"), "QTR20V": ("DOH", "ORD")}
            if cs not in routes:
                raise urllib.error.HTTPError(url, 404, "nf", {}, None)  # type: ignore[arg-type]
            o, d = routes[cs]
            body = {"response": {"flightroute": {"origin": {"iata_code": o}, "destination": {"iata_code": d}}}}
            return _FakeResp(json.dumps(body).encode())
        if "/states/all" in url:
            # Marketed UA3600; the feed says RPU3600 but the transponder says
            # RPA3600: the exact callsign misses, the airline table catches it.
            state = ["c05efa", "RPA3600 ", "Canada", 0, 0, lon, lat, 0, True] + [None] * 8
            return _FakeResp(json.dumps({"time": 0, "states": [state]}).encode())
        return _fake_urlopen(req, timeout)

    return fake


def test_aircraft_type_scan_matches_and_budgets(tmp_path: Path) -> None:
    settings = {"aircraft_type_enabled": True, "opensky_client_id": "id", "opensky_client_secret": "secret"}
    ctx = {"data_dir": str(tmp_path), "fresh": True}
    calls: list[str] = []
    board = {
        "departures": [
            {
                "flight": "UA3600", "callsign": "RPU3600", "airline": "United Airlines", "code": "ORD", "city": "Chicago",
                "sched": NOW.isoformat(timespec="minutes"), "time": NOW.isoformat(timespec="minutes"),
                "actual": False, "status": "scheduled", "status_raw": "On time", "codeshares": 0,
            }
        ],
        "arrivals": [],
    }
    (tmp_path / "board_YUL_en.json").write_text(json.dumps({"ts": time_now(), "boards": board}))
    with patch("urllib.request.urlopen", side_effect=_opensky_urlopen(calls)):
        out = server.fetch({}, settings, ctx={**ctx, "fresh": False})
        assert out["departures"][0]["aircraft"] == "DH8D"
        assert out["departures"][0]["aircraft_est"] is False
        assert out["opensky"]["used"] == server._ac_scan_cost(server.FEEDERS["YUL"]) == 3
        n = len([c for c in calls if "/states/all" in c])
        # Aircraft identified and cached: no second scan, even when forced.
        server.fetch({}, settings, ctx={**ctx, "fresh": False})
        assert len([c for c in calls if "/states/all" in c]) == n == 1


def time_now() -> float:
    import time

    return time.time()


def test_no_opensky_client_means_no_network_and_no_field(tmp_path: Path) -> None:
    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        out = server.fetch({}, {}, ctx={"data_dir": str(tmp_path)})
    assert "opensky" not in out
    assert not any("aircraft" in f for f in out["departures"])


def test_aircraft_type_off_by_default(tmp_path: Path) -> None:
    settings = {"opensky_client_id": "id", "opensky_client_secret": "secret"}
    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        out = server.fetch({}, settings, ctx={"data_dir": str(tmp_path)})
    assert "opensky" not in out


def test_yul_callsign_from_flight_id() -> None:
    raw = {"FlightId": "[1206JZA7883YULYYZ", "PublicDisplayFlightNumber": "AC7883"}
    assert server._yul_callsign(raw) == "JZA7883"
    assert server._yul_callsign({"FlightId": "[1206RPU3600YULORD"}) == "RPU3600"
    assert server._yul_callsign({"FlightId": "garbage"}) == ""
    assert server._yul_callsign({}) == ""
    # The board still shows the commercial number.
    f = server._yul_flight(
        {**_raw("AC7883", "YYZ", "Toronto", 5, "On time"), "FlightId": "[1206JZA7883YULYYZ"}
    )
    assert f and f["flight"] == "AC7883" and f["callsign"] == "JZA7883"


def test_callsign_beats_airline_table() -> None:
    keys = server._ac_candidates_key({"callsign": "RPU3600", "flight": "UA3600"})
    assert keys[0] == ("RPU", "3600") and ("RPA", "3600") in keys  # exact first, table after
    fallback = server._ac_candidates_key({"callsign": "", "flight": "AC0870"})
    assert ("ACA", "870") in fallback
    assert server._ac_candidates_key({"callsign": "", "flight": "ZZ12"}) == []


def test_scan_box_stays_in_three_credit_tier() -> None:
    dlat, dlon = server.FEEDERS["YUL"]["box"]
    assert 100 < 4 * dlat * dlon <= 400
    assert [server._ac_scan_cost({"box": b}) for b in ((2, 2.8), (4.9, 5.0), (5, 7), (11, 20))] == [1, 2, 3, 4]


def test_route_match_for_alphanumeric_callsign(tmp_path: Path) -> None:
    """Swiss LX86 is flown as SWR1LE: no number to match, so match by route."""
    settings = {"aircraft_type_enabled": True, "opensky_client_id": "id", "opensky_client_secret": "secret"}
    lat, lon = server.FEEDERS["YUL"]["pos"]
    iso = NOW.isoformat(timespec="minutes")
    base = {"airline": "Swiss", "sched": iso, "time": iso, "actual": False, "status": "scheduled",
            "status_raw": "On time", "codeshares": 0}
    board = {"departures": [], "arrivals": [
        {**base, "flight": "LX86", "callsign": "SWR86", "code": "ZRH", "city": "Zurich"},
        {**base, "flight": "QR20", "callsign": "QTR0020", "code": "DOH", "city": "Doha"},
    ]}
    (tmp_path / "board_YUL_en.json").write_text(json.dumps({"ts": time_now(), "boards": board}))

    def fake(req: Any, timeout: float = 0) -> _FakeResp:
        url = req.full_url
        if "/states/all" in url:
            # On the ground at the airport: plausible for any flight.
            sv = lambda hx, cs: [hx, cs, "X", 0, 0, lon, lat, 0, True, 0, None] + [None] * 6  # noqa: E731
            return _FakeResp(json.dumps({"states": [sv("4b1815", "SWR1LE  "), sv("06a072", "QTR20V  ")]}).encode())
        return _opensky_urlopen([])(req, timeout)

    with patch("urllib.request.urlopen", side_effect=fake):
        out = server.fetch({}, settings, ctx={"data_dir": str(tmp_path), "fresh": False})
    by = {f["flight"]: f.get("aircraft") for f in out["arrivals"]}
    state = json.loads((tmp_path / "opensky_state.json").read_text())
    assert state["flights"][f"LX86|{NOW:%Y-%m-%d}"]["hex"] == "4b1815"  # matched by route
    assert f"QR20|{NOW:%Y-%m-%d}" not in state["flights"]  # QTR20V flies DOH-ORD, not this flight
    assert state["routes"]["SWR1LE"][:2] == ["ZRH", "YUL"]
    assert "LX86" in by
