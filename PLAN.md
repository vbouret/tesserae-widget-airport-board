# PLAN: `airport_board` Tesserae widget

A Tesserae widget that shows an airport's current **departures** and **arrivals**
side by side or stacked, in the style of a flight information display (FIDS)
board. You pick the airport in the cell options. **v1 ships one feeder, for
YUL (Montréal–Trudeau)**, which reads the same data as
https://www.admtl.com/vols/departs and /vols/arrivees.

Sources read:
- https://docs.tesserae.ink/widgets/: build contract, Spectra tokens, e-ink limits
- https://docs.tesserae.ink/dev/writing-a-widget/: layout, fetch contract, debugging
- https://github.com/dmellok/tesserae-widget-air-traffic: reference catalog widget
- `docs/widgets.md` and `docs/widget-build-prompt.md` in the Tesserae repo

## Decisions (from the clarifying questions)

| Question | Answer |
|---|---|
| Data provider | Custom feeder for YUL, reading admtl.com |
| Layout | Both boards always shown in one cell (no board option, no fragments) |
| Tesserae checkout | `./tesserae` inside this repo, git-ignored |
| Defaults | YUL, 24-hour clock |

---

## 1. Repository layout (mirrors the air-traffic catalog repo)

```
tesserae-widget-airport-board/
├── PLAN.md
├── README.md
├── LICENSE                      AGPL-3.0-or-later (same as Tesserae)
├── .gitignore                   ignores tesserae/, __pycache__, .venv
├── airport_board/               the widget (id = airport_board)
│   ├── plugin.json
│   ├── server.py                fetch() + feeder registry + YUL feeder
│   ├── client.js
│   ├── strings/en.json, fr.json
│   └── tests/test_smoke.py      fetch() unit tests + /_test/render at sm/md/lg
└── tesserae/                    dev checkout (git-ignored), with
                                 plugins/airport_board symlinked to ../../airport_board
```

## 2. YUL data source (confirmed by inspection)

admtl.com is a Salesforce Experience Cloud (LWR) site behind Cloudflare. The
flights page is rendered client-side by the `c/osfFlightsListings` component,
which calls the Apex method `OSF_FlightListingController.getFlights`:

```
POST https://www.admtl.com/webruntime/api/apex/execute?language=en-US&asGuest=true&htmlEncode=false
Content-Type: application/json
{"namespace":"","classname":"@udd/01pMm00000AWKuH","method":"getFlights",
 "isContinuation":false,"params":{"language":"en","page":"departures"},"cacheable":false}
```

- `page` is `departures` or `arrivals`. `language` is `en` or `fr`; it only
  affects airport names (`Philadelphia` / `Philadelphie`). Status strings are
  always English.
- The response is `{"returnValue": {"flightsForYesterday": [...],
  "flightsForToday": [...], "flightsForTomorrow": [...]}}`, about 200 kB per board.
- Each flight has: `PublicDisplayFlightNumber` (AC870), `AirlineName`,
  `AirportIataCode`, `AirportNameTranslated`, `ScheduledTime` (naive local ISO),
  `FormattedScheduledTime`, `FormattedUpdatedTime`, `FormatedEstimatedBlockTime`
  (sic), `FormattedActualBlockTime`, `TerminalGate` (A56), and
  `OperationalStatusDescription`. The statuses seen so far are On time, Delayed,
  Early, Cancelled, Departed and Arrived. Each flight also carries
  `codeShareFlights` (a list of flight numbers).
- Cloudflare blocks the default `Python-urllib` UA but accepts
  `tesserae/0.1 (+airport_board)`. The documented UA works, so no browser spoofing
  is needed.
- **The classname is a deployment id (`@udd/…`) and may change** when ADM
  redeploys the site. If a call fails, the feeder finds it again: it fetches
  `/vols/departs`, follows the `departures_view` script, and regex-extracts
  `getApexInvoker("","@udd/…","getFlights"`. The id it finds is cached in `data_dir`.

## 3. Manifest (`plugin.json`)

- `name`: "Travel, Airport Board". Icon: `ph-airplane-takeoff`. Category: `travel`.
- `supports.sizes`: `["sm", "md", "lg"]` (xs is too small for two boards).
- `render`: `{dither: none, needs_network: true}`. `requires`: `["network:www.admtl.com"]`.
- `cell_options`:
  | name | type | default | notes |
  |---|---|---|---|
  | `airport` | select | `YUL` | choices come from the feeder registry (YUL only for now) |
  | `max_rows` | number | 8 | per board. The client also hides rows that don't fit. |
  | `language` | select | `en` | airport-name language (`en` / `fr`) |
  | `time_format` | select | `24h` | `24h` / `12h` |
  | `recent_minutes` | number | 15 | advanced: keep departed/landed flights this long |

## 4. Server (`server.py`)

`fetch(options, settings, *, ctx) -> dict`:

1. Look up the feeder for `options["airport"]`. If there is none, return a friendly
   error ("Only YUL is supported for now").
2. Use the cached board JSON in `data_dir` if it is under 5 minutes old (keyed by
   airport + language). `ctx["fresh"]` (from `/_test/render?fresh=1`) bypasses it.
3. Make two POSTs (departures, arrivals) with `urllib`: 15 s timeout, the Tesserae UA.
4. Normalise each flight to the shape below. Times are local to the airport
   (`America/Toronto`), and the best-known time is actual > updated > estimated >
   scheduled. Its date comes from `ScheduledTime`, ±1 day when the time crosses
   midnight.
5. "Current" window, relative to the airport's local time now:
   - departed/arrived: kept for `recent_minutes` after the actual time;
   - cancelled: kept for `recent_minutes` after the scheduled time;
   - anything else (on time / delayed / early): kept until 2 h after its best time,
     so a late flight that hasn't moved stays on the board.

   Flights are sorted by scheduled time and trimmed to `max_rows`.
6. Never raise. On an HTTP or parse failure, the feeder serves the last good cache
   with `stale: true`. With no cache at all, it returns `{"error": "..."}`.

Normalised `ctx.data`:
```json
{
  "airport": {"code": "YUL", "name": "Montréal–Trudeau"},
  "updated": "20:05",
  "stale": false,
  "time_format": "24h",
  "departures": [
    {"flight": "AC870", "airline": "Air Canada", "code": "CDG", "city": "Paris",
     "sched": "20:15", "time": "20:40", "changed": true, "gate": "A52",
     "status": "delayed", "status_raw": "Delayed", "codeshares": 2}
  ],
  "arrivals": [ ... same shape; code/city = origin ... ]
}
```
`status` ∈ `scheduled | early | delayed | cancelled | departed | arrived | boarding |
diverted | unknown`.

## 5. Client (`client.js`)

- Archetype: **`.list-body`**, inside the `.w` shell with `spectra-widgets.css`
  linked. It overwrites `shadow.innerHTML` each time.
- Title bar: `ph-airplane-tilt`, "YUL Montréal–Trudeau", and the update time as
  meta (plus a "stale" marker).
- Two sections, each with a small label header (`ph-airplane-takeoff`
  Departures / `ph-airplane-landing` Arrivals) and a `.list-body`.
  They are side by side when the cell is wide (`@container (min-width: 900px)`) and
  stacked otherwise.
- Row: **time** (when the time changed, the new time is shown in the status accent
  and the scheduled time is struck through and muted), **flight**,
  **code + city**, **gate**, **status**.
- Status → accent by role: cancelled/diverted = `--accent-1`, delayed =
  `--accent-2`, departed/arrived = `--accent-3`, boarding/early = `--accent-4`,
  on time = `--text-secondary`.
- Fit: after painting, rows that overflow their section are hidden (synchronous
  measurement, so nothing is cut in half). The city is hidden below 520px and the
  gate below 400px.
- States: an error card, "No flights in the window" per section, a stale marker.
- Strings in `strings/en.json` and `fr.json` via `ctx.t`.

## 6. Dev environment and debugging (doc method, with uv)

Everything Python runs through **uv** (`uv run` uses `tesserae/.venv` and
keeps it in sync with Tesserae's `uv.lock`, with the `dev` extra).

```bash
git clone --depth 1 https://github.com/dmellok/tesserae.git tesserae
cd tesserae
uv venv .venv
uv sync --extra dev
ln -s ../../airport_board plugins/airport_board
# 8765 is taken on this machine by an existing Tesserae install, so use 8777
uv run --extra dev python -m app.main --dev --host 127.0.0.1 --port 8777
```

Debug loop (from the docs):
1. `http://127.0.0.1:8777/_test/render?plugin=airport_board&size={sm,md,lg}`.
   `&fresh=1` skips caches, and `&opts={"time_format":"12h"}` injects cell options.
2. `/_test/widgets` (gallery) and `/_test/matrix?plugin=airport_board` (themes × styles).
   Both need a login: set a password at `/setup` first.
3. `uv run --extra dev pytest plugins/airport_board/ -q`
4. `uv run --extra dev ruff check plugins/airport_board/` and `ruff format`
5. Visual review is done by you in the browser, not with screenshots taken by me.
6. Exercise `fetch()` against the live site:
   `uv run --extra dev python ../scripts/try_fetch.py ../airport_board/server.py '{"max_rows":10}'`

## 7. Milestones

1. Scaffold the repo and the Tesserae checkout/venv; check that the dev server starts.
2. `server.py`: the feeder, normalisation, window, cache, stale fallback, and
   classname rediscovery. Check it against the live site.
3. `client.js`: the layout, rendered at sm/md/lg via `/_test/render`, then screenshots.
4. Theme matrix check, strings (en/fr).
5. Smoke tests + ruff clean; README.

## 8. Later (out of scope for v1)

- More feeders (other airports' own sites, or a keyed API such as AeroDataBox).
- Fragments (departures-only / arrivals-only) if single-board cells are wanted.
