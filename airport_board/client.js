// airport_board, Spectra list archetype styled as a terminal FIDS board.
//
// Two boards in one cell, departures and arrivals, stacked in a normal
// cell and side by side in a wide one. Each row puts the scheduled and
// actual times side by side (STD | ATD, or STA | ATA), then the flight
// and the destination / origin (IATA code + city).
//
// The actual-time cell:
//   * actual block time known -> that time, bold; positive accent when
//     within 15 min of schedule, warning accent when later;
//   * not moved yet, estimate differs -> "~HH:MM" in the warning
//     (late) or live (early) accent;
//   * not moved yet, on schedule -> a muted dash;
//   * cancelled / diverted -> a short alert label.
// server.py already formats times in the airport's local zone and trims
// the list to the current window; here we only lay out, and drop rows
// that don't fit the cell so none is cut in half.

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

const LATE_MIN = 15;

function actualCell(f, t) {
  if (f.status === "cancelled" || f.status === "diverted") {
    const label = f.status === "cancelled"
      ? t("status_cancelled_short", "CNX")
      : t("status_diverted_short", "DIV");
    return `<span class="ab-alert" style="background:var(--accent-1)">${escapeHtml(label)}</span>`;
  }
  const late = Number(f.delay_min) > LATE_MIN;
  if (f.actual) {
    const color = late ? "var(--accent-2)" : "var(--accent-3)";
    return `<span class="ab-actual" style="color:${color}">${escapeHtml(f.time)}</span>`;
  }
  if (f.changed) {
    const color = Number(f.delay_min) > 0 ? "var(--accent-2)" : "var(--accent-4)";
    return `<span class="ab-est" style="color:${color}">~${escapeHtml(f.time)}</span>`;
  }
  return `<span class="ab-none">\u2013</span>`;
}

function rowsHtml(flights, t) {
  return flights.map((f, i) => {
    const cancelled = f.status === "cancelled";
    const nextDay = f.next_day
      ? `<sup class="ab-nextday">${escapeHtml(t("tomorrow_abbr", "+1"))}</sup>` : "";
    const cs = Number(f.codeshares) > 0
      ? `<small class="ab-cs">+${Number(f.codeshares)}</small>` : "";
    return `
      <div class="ab-row ${i % 2 ? "is-zebra" : ""} ${cancelled ? "is-cancelled" : ""}">
        <span class="ab-time">${escapeHtml(f.sched)}${nextDay}</span>
        <span class="ab-time2">${actualCell(f, t)}</span>
        <span class="ab-flight">${escapeHtml(f.flight || "-")}${cs}</span>
        <span class="ab-place">
          <span class="ab-code">${escapeHtml(f.code)}</span>
          <span class="ab-city">${escapeHtml(f.city)}</span>
        </span>
      </div>`;
  }).join("");
}

function columnHead(kind, t) {
  const dep = kind === "departures";
  const cols = [
    dep ? t("col_std", "STD") : t("col_sta", "STA"),
    dep ? t("col_atd", "ATD") : t("col_ata", "ATA"),
    t("col_flight", "Flight"),
    dep ? t("col_to", "To") : t("col_from", "From"),
  ];
  return `<div class="ab-row ab-colhead u-label">${cols.map((c) => `<span>${escapeHtml(c)}</span>`).join("")}</div>`;
}

function boardHtml(kind, flights, t) {
  const icon = kind === "departures" ? "ph-airplane-takeoff" : "ph-airplane-landing";
  const title = kind === "departures" ? t("departures", "Departures") : t("arrivals", "Arrivals");
  const empty = kind === "departures"
    ? t("no_departures", "No departures right now.")
    : t("no_arrivals", "No arrivals right now.");
  const body = flights.length
    ? `<div class="list-body ab-list">${columnHead(kind, t)}${rowsHtml(flights, t)}</div>`
    : `<p class="u-muted ab-empty">${escapeHtml(empty)}</p>`;
  return `
    <section class="ab-board" data-board="${kind}">
      <div class="ab-head u-label">
        <i class="ph-bold ${icon}" style="color:var(--accent-4)"></i>${escapeHtml(title)}
      </div>
      ${body}
    </section>`;
}

const STYLE = `
  .ab-boards {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    min-height: 0;
    flex: 1 1 auto;
  }
  /* Wide cell (lg): the two boards sit side by side. The nearest size
     container here is the cell itself. */
  @container (min-width: 900px) {
    .ab-boards { flex-direction: row; gap: var(--space-4); }
  }
  .ab-board {
    flex: 1 1 0;
    min-width: 0;
    min-height: 0;
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    /* Columns respond to the board's own width, so a side-by-side
       board at lg and a stacked board at md pick their columns
       the same way. */
    container-type: inline-size;
    container-name: board;
  }
  .ab-head {
    display: flex;
    align-items: center;
    gap: var(--space-1);
    flex: 0 0 auto;
    color: var(--text-secondary);
  }
  .ab-head .ph-bold { font-size: 1.2em; }
  .ab-list {
    flex: 1 1 auto;
    min-height: 0;
    overflow: hidden;
    display: grid;
    grid-template-columns: auto auto auto minmax(0, 1fr);
    align-content: start;
    column-gap: var(--space-3);
    row-gap: 0;
    font-size: .8em;
  }
  .ab-row {
    display: grid;
    grid-column: 1 / -1;
    grid-template-columns: subgrid;
    align-items: center;
    padding: var(--space-1) var(--space-2);
    border-radius: var(--radius-0);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }
  .ab-row.is-zebra { background: var(--zebra-bg, var(--surface-sunken)); }
  .ab-row.is-hidden { display: none; }
  .ab-time { font-weight: var(--fw-bold); }
  .ab-nextday {
    font-size: .6em;
    font-weight: var(--fw-bold);
    color: var(--text-muted);
    margin-left: .15em;
  }
  .ab-flight { font-weight: var(--fw-semi); color: var(--text-secondary); }
  .ab-cs {
    font-size: .7em;
    font-weight: var(--fw-bold);
    color: var(--text-muted);
    margin-left: .3em;
  }
  .ab-place {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .ab-code { font-weight: var(--fw-black); letter-spacing: .02em; }
  .ab-city {
    margin-left: .4em;
    font-weight: var(--fw-semi);
  }
  .ab-colhead {
    padding-top: 0;
    padding-bottom: .15em;
    font-size: .7em;
  }
  .ab-time2 { font-weight: var(--fw-bold); }
  .ab-actual { font-weight: var(--fw-black); }
  .ab-est { font-weight: var(--fw-bold); }
  .ab-none { color: var(--text-muted); }
  .ab-alert {
    display: inline-block;
    padding: .05em .45em;
    border-radius: var(--radius-0);
    color: var(--surface);
    font-size: .85em;
    text-transform: var(--label-transform, uppercase);
    letter-spacing: var(--ls-label);
  }
  .is-cancelled .ab-time,
  .is-cancelled .ab-flight,
  .is-cancelled .ab-place { color: var(--text-muted); }
  .ab-empty { margin: 0; font-size: .85em; }
  .ab-airport-name { color: var(--text-muted); font-weight: var(--fw-semi); margin-left: .35em; }
  .ab-stale { color: var(--accent-2); }

  /* Narrow boards shed the city, then the codeshare count. */
  @container board (max-width: 460px) {
    .ab-city, .ab-cs { display: none; }
  }
  @container board (max-width: 340px) {
    .ab-list { column-gap: var(--space-2); }
  }
  @container (max-width: 460px) {
    .ab-airport-name { display: none; }
  }
`;

// Hide every row whose bottom edge falls past its list's bottom edge,
// so a short cell shows fewer whole rows instead of a half-cut one.
// Layout is synchronous here, so the screenshot sees the final state.
function dropOverflowRows(shadow) {
  for (const list of shadow.querySelectorAll(".ab-list")) {
    const limit = list.getBoundingClientRect().bottom + 0.5;
    const rows = [...list.querySelectorAll(".ab-row")];
    let cut = false;
    for (const row of rows) {
      if (cut || row.getBoundingClientRect().bottom > limit) {
        row.classList.add("is-hidden");
        cut = true;
      }
    }
  }
}

// Resolve once the shadow root's stylesheet has applied, so row
// measurement sees the styled layout.
function stylesheetReady(shadow) {
  const link = shadow.querySelector('link[rel="stylesheet"]');
  if (!link || link.sheet) return Promise.resolve();
  return new Promise((resolve) => {
    link.addEventListener("load", resolve, { once: true });
    link.addEventListener("error", resolve, { once: true });
  });
}

export default async function render(shadow, ctx) {
  const t = ctx?.t || ((key, fallback) => fallback ?? key);
  const data = ctx?.data ?? {};
  const css = `<link rel="stylesheet" href="/static/style/spectra-widgets.css">`;
  const heading = escapeHtml(t("airport_board", "Airport Board"));

  if (data.error) {
    shadow.innerHTML = `
      ${css}
      <div class="w" data-widget="airport_board">
        <div class="w-title"><i class="ph-bold ph-warning-circle" style="color:var(--accent-1)"></i><h3>${heading}</h3></div>
        <div class="w-body"><p class="u-muted">${escapeHtml(data.error)}</p></div>
      </div>`;
    return;
  }

  const airport = data.airport || {};
  // Large display: the next 10 flights per board. Smaller cells keep the
  // configured "Flights per board" (default 8).
  const maxRows = Number(ctx?.cell?.options?.max_rows) || 8;
  const limit = ctx?.cell?.size === "lg" ? 10 : maxRows;
  const departures = (Array.isArray(data.departures) ? data.departures : []).slice(0, limit);
  const arrivals = (Array.isArray(data.arrivals) ? data.arrivals : []).slice(0, limit);
  const meta = data.updated
    ? `${data.stale ? `<span class="ab-stale">${escapeHtml(t("stale", "Stale"))}</span> ` : ""}${escapeHtml(t("updated", "Updated"))} ${escapeHtml(data.updated)}`
    : "";

  shadow.innerHTML = `
    ${css}
    <style>${STYLE}</style>
    <div class="w" data-widget="airport_board">
      <div class="w-title">
        <i class="ph-bold ph-airplane-tilt" style="color:var(--accent-4)"></i>
        <h3>${escapeHtml(airport.code || heading)}<span class="ab-airport-name">${escapeHtml(airport.name || "")}</span></h3>
        ${meta ? `<span class="w-title-meta">${meta}</span>` : ""}
      </div>
      <div class="w-body ab-boards">
        ${boardHtml("departures", departures, t)}
        ${boardHtml("arrivals", arrivals, t)}
      </div>
    </div>`;

  await stylesheetReady(shadow);
  dropOverflowRows(shadow);
}
