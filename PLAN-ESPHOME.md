# Airport board on ESPHome: standalone plan (no proxy)

Goal: an ESP32 and a screen that show YUL departures and arrivals, with the same
content as the Tesserae widget. They talk straight to admtl.com over Wi-Fi, with
no server and no other device involved. The only network needs are Wi-Fi, SNTP and
HTTPS.

## 1. Feasibility

It can work, but it is not a plain-YAML job. Three things make it harder than the
widget:

1. **HTTPS POST of a large JSON body.** `getFlights` returns yesterday, today and
   tomorrow in one response, with many fields per flight. Python throws away most
   of it. The ESP32 has to hold the response in memory or stream it.
2. **The Salesforce classname can change.** `@udd/01pMm00000AWKuH` is a deployment
   id. `_yul_discover_classname` fixes it by downloading the page and then the
   view bundle (probably large) and running a regex. This is the hardest part to
   do on a microcontroller.
3. **The logic in `server.py` has to be rewritten in C++.** That means the
   best-known-time rules, the ±12 h date rollover, the status map, de-duplication,
   the recent window and the 2 h pending grace.

I could not measure the payload size. A request to the endpoint, from `curl` and
from the widget's own code, returned three empty lists at about 21:17 in Montréal.
That is either a quiet night or a change on ADM's side. **Phase 0 is to repeat it
in daytime** and record the byte size, the header set and whether Cloudflare sends
it chunked. The memory design below depends on that number.

## 2. Architecture

```
ESP32-S3 (PSRAM) ── HTTPS POST ──► www.admtl.com   (departures, then arrivals)
      │  capture body in PSRAM
      │  filter-parse (keep ~10 fields per flight)
      │  apply the widget's rules, in C++
      └► 2 small arrays (8 rows each) ──► display
```

One external component or header, `esphome/airport_board.h`, holds all the logic
as plain C++ with no ESPHome dependency inside the core functions. The YAML only
wires up timers, HTTP calls and drawing. This is what makes it testable on the
PC (section 5).

## 3. Hardware (decision needed)

| Option | Fits? |
| --- | --- |
| **ESP32-S3 with 8 MB octal PSRAM** (for example the Waveshare ESP32-S3 e-paper boards, or an S3 devkit with N16R8) | Yes, recommended. The response body sits in PSRAM, so a few hundred KB is fine. |
| Plain ESP32 or ESP32-C3 with no PSRAM | Only with a streaming parser (phase 6). About 300 KB of free heap is not enough to buffer the response with TLS running. |

Screen: a 7.5" e-paper (800×480) for a wall board, since the data only changes
every 5 minutes, or a colour TFT if you want red and green statuses.

## 4. Firmware design

### Fetching

- `esp32` with `framework: esp-idf`, `psram`, and `sdkconfig_options` that move
  mbedtls buffers to PSRAM (`CONFIG_MBEDTLS_EXTERNAL_MEM_ALLOC: y`), so the
  TLS handshake does not starve internal RAM.
- `http_request` with `verify_ssl: true` (the ESP-IDF certificate bundle covers
  Cloudflare's chain). Do not send `Accept-Encoding`: the ESP-IDF client does not
  decompress gzip, so the response is plain JSON.
- Same request as the widget: POST to
  `/webruntime/api/apex/execute?language=en-US&asGuest=true&htmlEncode=false`,
  `Content-Type: application/json`, the same body as `_yul_call`, `User-Agent` set
  to something neutral. Use `capture_response: true`, a generous `timeout`, and
  `watchdog_timeout` longer than the TLS handshake.
- Two requests, one after the other, never in parallel: departures, then free the
  buffer, then arrivals. One fetch cycle every 5 minutes, with a script that
  guards against overlapping runs.
- Wait for SNTP time before the first fetch. Use the `America/Toronto` timezone.
  The widget's date logic needs the local date.

### Parsing

- Do not build the full document. Inside a lambda, call ArduinoJson directly with a
  **filter** that keeps only: `ScheduledTime`, `FormattedActualBlockTime`,
  `FormattedUpdatedTime`, `FormatedEstimatedBlockTime` (sic),
  `FormattedEstimatedBlockTime`, `PublicDisplayFlightNumber`,
  `AirportIataCode`, `AirportNameTranslated` / `AirportName`,
  `OperationalStatusDescription`, `UniqueDisplayNo` / `FlightId`. The filtered
  document is a few KB. Drop airline name, codeshares and callsign, which the
  board does not show.
- Port, one for one: `_parse_hhmm` (±12 h rollover), best-time order (actual,
  then updated, then estimated, then scheduled), `_YUL_STATUS`, de-dup by
  unique id, `_in_window` and `PENDING_GRACE`, and `_select` (sort by time, keep
  `max_rows`).
- Output: two fixed arrays of `struct Flight { char time[6], sched[6], flight[8],
  city[20]; uint8_t status; bool changed; }`. No heap in the draw path.

### Classname

- Store the current classname in NVS (`globals` with `restore_value: true`), seeded
  with the default.
- **Detect a stale classname:** HTTP 4xx or 5xx, an error body, or a response
  without the `flightsForToday` key. This mirrors the widget. An empty list is
  a valid board, not a failure.
- **v1 recovery:** mark the board "stale", and expose a `text` entity (web_server
  or the native API) so the id can be pasted without reflashing. OTA covers
  anything bigger. This is cheap and enough to start.
- **v2 recovery (on device):** a small custom component that opens
  `/vols/departs`, finds the `.../departures_view` URL, and streams the bundle
  through a rolling window looking for
  `getApexInvoker("…","(@udd/[A-Za-z0-9]+)","getFlights"`. The bundle is never held
  whole. Run it at most once an hour, and only after a failure.

### Display

Same layout and rules as before: header with the airport code and clock,
"Updated HH:MM", a stale marker; two boards (stacked, or side by side on 800×480);
a row is scheduled time, flight, city and status; a delayed flight shows
`Delayed 20:40`; cancelled rows are struck through or inverse; colours on a TFT
only. Fonts must include `é è ç ô à …` for French (`language: fr` needs the
`lang=fr-CA` call plus the translated city names, which ADM already provides).

### Failure behaviour

Keep the last good arrays and show a stale marker after 15 minutes without a
success. Retry after 60 s, doubling to a 10 min cap. Drop the board after 3 h, as
the widget does. Reboot if the free heap stays low after a fetch (a fragmentation
guard).

## 5. Testing without hardware

The risk is in the logic, so it is tested on the PC.

1. Save real responses (daytime) as fixtures, one departures and one arrivals.
2. Compile the core header on the PC with ArduinoJson and run it on the fixtures.
3. Compare its output with `server.py`'s output for the same input and the same
   fake `now`. Use that as a golden test, including edge cases: a 23:59 update for
   a 00:15 flight, an early flight, a cancelled flight, a missing field, duplicates.
4. Only then flash the device.

## 6. Phases

| # | Deliverable | Done when |
| --- | --- | --- |
| 0 | Measure the daytime response: size, chunking, headers. Choose the board and the screen. | Bytes per direction recorded; the board is bought |
| 1 | Core C++ header and PC golden tests against `server.py` | The outputs match on all fixtures |
| 2 | Minimal firmware: Wi-Fi, SNTP, one HTTPS POST, log the parsed rows to serial | Real rows on the serial log, heap numbers recorded |
| 3 | Both requests, 5 min cycle, retry and backoff, stale tracking | Runs 24 h with no reboot |
| 4 | Rendering: header, two boards, statuses, French accents, night blanking | Matches the widget on the device |
| 5 | Classname v1: NVS plus an editable `text` entity, detect and flag a stale id | A wrong id is shown as stale and a pasted one recovers it |
| 6 | Optional: streaming classname discovery, streaming parser for boards with no PSRAM | Recovers with no human, or runs on a plain ESP32 |

## 7. Risks

- **Cloudflare may reject the device.** The site sits behind Cloudflare and sets a
  `__cf_bm` bot cookie. Python's urllib passes today, but a different TLS
  fingerprint (mbedtls) could get a challenge instead of JSON. Test this in phase
  2, before building anything else. If it fails, a standalone design on this
  source is not viable, and a proxy or another data source is the only way.
- **Payload size unknown** (see §1). If it is over about 1 MB, fall back to the
  streaming parser as the main design.
- **ADM redeploys.** The classname can change at any time. Section 4's recovery
  paths limit the damage, and there is no way to avoid it fully with this source.
- **RAM and fragmentation** during TLS plus a large body. Mitigated by PSRAM, one
  request at a time, and a fixed-size output.
- **Terms of use.** The widget already reads this same endpoint with no key. A
  device doing 2 requests every 5 minutes is no heavier, but check ADM's terms
  before building many of them.
- **E-paper wear.** Refresh only when the visible rows changed, and do a full
  refresh about once an hour.

## 8. Dropped from the widget

- **Aircraft type.** It needs an OpenSky OAuth client, a credit budget, a state
  file and about 91k rows of lookup data. None of that fits a standalone device
  sensibly.
- **Other airports.** Only YUL exists as a feeder today. Each new airport would
  need its own C++ parser.

## 9. Open questions

1. Which board and screen, and are you willing to buy an ESP32-S3 with PSRAM?
2. Is a manually pasted classname acceptable for the first version?
3. Should I start with phase 0 and phase 1 (measure again in daytime, then write
   and test the C++ core)?
