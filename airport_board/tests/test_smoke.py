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
    assert deps == ["JUST1", "LATE1", "CANX1", "NEXT1"]
    assert out["arrivals"][0]["flight"] == "AJUST1"
    late = out["departures"][1]
    assert late["status"] == "delayed" and late["changed"] is True
    assert late["time"] == (NOW + timedelta(minutes=60)).strftime("%H:%M")
    assert late["actual"] is False and late["delay_min"] == 40
    assert out["departures"][0]["actual"] is True
    assert "gate" not in out["departures"][0]
    assert out["departures"][2]["status"] == "cancelled"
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
