# airport-board widget for Tesserae

Current **departures and arrivals** for an airport, laid out like the boards in
the terminal: scheduled time, flight, destination or origin, gate, and a status
that carries the new time when it changed ("Delayed 20:40", "Departed 19:58").
Both boards are always shown: stacked in a normal cell, side by side in a wide one.

## Airports

| Code | Airport | Source | Key |
| --- | --- | --- | --- |
| YUL | Montréal–Trudeau | admtl.com's own flight board (the data behind /vols/departs and /vols/arrivees) | none (OpenSky client optional, for aircraft type) |

More airports are added as feeders in `server.py` (`FEEDERS`).

## Options

| Option | Default | Notes |
| --- | --- | --- |
| Airport | YUL | Listed from the available feeders. |
| Flights per board | 8 | Rows that don't fit the cell are dropped. |
| Clock | 24-hour | or 12-hour. |
| Airport names | English | or Français (admtl.com translates the city names). |
| Keep departed / landed (min) | 15 | Advanced. How long a flight stays after it leaves or lands. |

The boards refresh at most every 5 minutes. If admtl.com can't be reached, the
last board (up to 3 h old) is shown, marked **Stale**.

## Aircraft type (optional, OpenSky Network)

Off by default. Turn on **Show aircraft type** and set an OpenSky API client (free
account, **Settings → Plugins → Airport Board**: client ID + secret), and the boards gain a **Type** column (`A20N`, `B789`, `DH8D`…).
Without both nothing changes and OpenSky is never contacted.

How it stays within the 4000 credits/day: one `/states/all` call over a box
around the airport (about 890 × 935 km each way, an hour of cruise, just under the 400 sq deg tier, so 3 credits) lists nearby aircraft by
callsign (`ACA870` ↔ `AC870`). It only runs when a visible flight still lacks a
type and is inside its visibility window, at most every 2 to 5 minutes, never
twice for a flight already identified, up to a daily budget (default 2500) and
stopping when OpenSky reports under 150 credits left. Flights not yet seen show
the type that flight number last flew, in italics with a `~`.

The icao24 → type lookup uses two airliner-only indexes committed to the repo
(never downloaded at runtime), each with every column its source publishes:

| File | Source | Rows |
| --- | --- | --- |
| `airport_board/data/airliners.tsv` | OpenSky aircraft database | ~44.7k |
| `airport_board/data/tar1090_airliners.tsv` | tar1090-db (Mictronics), also newer registrations | ~47.2k |

An aircraft is looked up in the first file, then the second. Refresh both by
hand when you want (downloads ~94 MB + ~9 MB):

```bash
python3 scripts/refresh_airliners.py            # or --only opensky / --only tar1090
```

(`--opensky FILE` / `--tar1090 FILE` use local copies instead of downloading.)
Check each source's terms before redistributing the data in a public repo.

## Development

See [PLAN.md](PLAN.md) §6. In short:

```bash
git clone --depth 1 https://github.com/dmellok/tesserae.git tesserae
cd tesserae && uv venv .venv && uv sync --extra dev
ln -s ../../airport_board plugins/airport_board
uv run --extra dev python -m app.main --dev --host 127.0.0.1 --port 8777
uv run --extra dev pytest plugins/airport_board/ -q
```

### Debug page (no full Tesserae)

```bash
cd tesserae && uv run python ../scripts/debug_app.py   # http://127.0.0.1:8778
```

Renders `client.js` with Tesserae's real stylesheets, fed by the live feed,
the `plugin.json` sample, or pasted JSON. Edits to `client.js` / `server.py`
apply on Refresh.

## Folders shipped

- `airport_board`

## License

AGPL-3.0-or-later. See [LICENSE](./LICENSE).
