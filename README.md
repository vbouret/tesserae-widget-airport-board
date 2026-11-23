# airport-board widget for Tesserae

Current **departures and arrivals** for an airport, laid out like the boards in
the terminal: scheduled time, flight, destination or origin, gate, and a status
that carries the new time when it changed ("Delayed 20:40", "Departed 19:58").
Both boards are always shown: stacked in a normal cell, side by side in a wide one.

## Airports

| Code | Airport | Source | Key |
| --- | --- | --- | --- |
| YUL | Montréal–Trudeau | admtl.com's own flight board (the data behind /vols/departs and /vols/arrivees) | none |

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

## Development

See [PLAN.md](PLAN.md) §6. In short:

```bash
git clone --depth 1 https://github.com/dmellok/tesserae.git tesserae
cd tesserae && uv venv .venv && uv sync --extra dev
ln -s ../../airport_board plugins/airport_board
uv run --extra dev python -m app.main --dev --host 127.0.0.1 --port 8777
uv run --extra dev pytest plugins/airport_board/ -q
```

## Folders shipped

- `airport_board`

## License

AGPL-3.0-or-later. See [LICENSE](./LICENSE).
