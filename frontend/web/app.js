// Interactive GRI portal: role-scoped navigation, read-only API reporting and browser telemetry.
"use strict";

// Find a single control or panel in the current document.
// Views use stable IDs so event handlers can also address newly rendered content.
const $ = (selector) => document.querySelector(selector);
const perf = window.__griPerf = {
  fcp_ms: null, lcp_ms: null, cls: null, long_tasks: null, longest_task_ms: null,
  navigation: {}, resources: {}, endpoints: {}, lighthouse: {},
};
const apiTimes = new Map();
let auditRequest;
const formats = new Map();
const compact = new Intl.NumberFormat("en", {notation:"compact", maximumFractionDigits:2});

// Observe buffered browser entries, including events that predate the deferred script.
// Unsupported metrics stay null, so an unmeasured value can never pass a budget.
function observe(type, accept) {
  if (!window.PerformanceObserver?.supportedEntryTypes?.includes(type)) return false;
  new PerformanceObserver((list) => list.getEntries().forEach(accept)).observe({type, buffered: true});
  return true;
}
observe("paint", (e) => { if (e.name === "first-contentful-paint") perf.fcp_ms = e.startTime; });
observe("largest-contentful-paint", (e) => { perf.lcp_ms = e.startTime; });
let shiftStart = 0, lastShift = 0, shiftSum = 0;
if (observe("layout-shift", (e) => {
  if (e.hadRecentInput) return;
  if (!lastShift || e.startTime - lastShift >= 1000 || e.startTime - shiftStart >= 5000) {
    shiftStart = e.startTime;
    shiftSum = 0;
  }
  shiftSum += e.value;
  lastShift = e.startTime;
  perf.cls = Math.max(perf.cls, shiftSum);
})) perf.cls = 0;
if (observe("longtask", (e) => {
  if (e.duration > 50) perf.long_tasks += 1;
  perf.longest_task_ms = Math.max(perf.longest_task_ms, e.duration);
})) { perf.long_tasks = 0; perf.longest_task_ms = 0; }

// Count the initial document and its resources, excluding API calls from later interactions.
// Resource timing supplies decoded body sizes as well as bytes transferred over the wire.
function measureLoad() {
  const nav = performance.getEntriesByType("navigation")[0];
  if (!nav?.loadEventEnd) return;
  const firstDirectory = performance.getEntriesByName(new URL("/forecast/resorts", location.href).href)[0];
  const resources = performance.getEntriesByType("resource").filter(e => {
    const path = new URL(e.name).pathname;
    return e.startTime <= nav.loadEventEnd || path.endsWith("/mark.svg") ||
      path.endsWith("/destinations.webp") || (path === "/forecast/resorts" && e === firstDirectory);
  });
  const entries = [nav, ...resources];
  const bytes = (match) => entries.filter(match).reduce((n, e) => n + e.decodedBodySize, 0);
  perf.navigation = {ttfb_ms: nav.responseStart - nav.startTime,
    dom_content_loaded_ms: nav.domContentLoadedEventEnd, load_ms: nav.loadEventEnd};
  perf.resources = {requests: entries.length, external: entries.filter(e => new URL(e.name).origin !== location.origin).length,
    raw_bytes: bytes(() => true), transferred_bytes: entries.reduce((n, e) => n + e.transferSize, 0),
    js_bytes: bytes(e => e.name.endsWith("/app.js")), css_bytes: bytes(e => e.name.endsWith("/styles.css")),
    background_bytes: bytes(e => /napali-\d+\.webp$/.test(e.name)),
    font_bytes: bytes(e => e.name.endsWith(".woff2")), html_bytes: nav.decodedBodySize,
    destinations_bytes: bytes(e => e.name.endsWith("/destinations.webp")),
    mark_bytes: bytes(e => e.name.endsWith("/mark.svg"))};
}
window.addEventListener("load", () => setTimeout(measureLoad, 0), {once: true});
// Load the destination photo sprite after first paint, when the main thread is idle.
window.addEventListener("load", () => (window.requestIdleCallback || setTimeout)(() => document.body.classList.add("regions-ready")), {once: true});

// Fetch JSON within a deadline and preserve the API's error status and human-readable message.
// A single wrapper measures complete requests (including body parsing) for every view.
async function api(path, options = {}) {
  const start = performance.now();
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 45000);
  try {
    const response = await fetch(path, {...options, signal: controller.signal});
    const data = await response.json().catch(() => null);
    if (!response.ok || data === null) {
      const message = data?.error?.message || data?.detail?.error?.message ||
        (typeof data?.detail === "string" && data.detail) || `The service returned HTTP ${response.status}.`;
      throw Object.assign(new Error(message), {status: response.status});
    }
    return data;
  } catch (error) {
    if (error.name === "AbortError") throw new Error("The service took too long to respond. Try again.");
    throw error;
  } finally {
    clearTimeout(timeout);
    const route = path.split("?")[0].replace(/^(\/forecast\/occupancy)\/.+$/, "$1/{resort_id}");
    const times = apiTimes.get(route) || [];
    const last = performance.now() - start;
    times.push(last);
    apiTimes.set(route, times);
    const sorted = [...times].sort((a,b) => a-b);
    perf.endpoints[route] = {requests: times.length, last_ms: last,
      p50_ms: sorted[Math.ceil(times.length * .5) - 1], p95_ms: sorted[Math.ceil(times.length * .95) - 1]};
  }
}

// Shared terms used in metric labels, chart captions, table columns and status pills.
// Aliases share the same definition across compact and full views.
const definitions = new Map();
for (const [labels, meaning] of [
  ["Resorts", "Distinct properties in the current resort directory."],
  ["Regions", "Distinct destination regions represented in the resort directory."],
  ["Guest rooms", "Total guest accommodation units across all listed resorts."],
  ["Float (RT)", "Resort Tokens held in member wallets and not yet spent or expired at the snapshot date. It equals the sum of all ledger entries before that date."],
  ["Estimated exposure (USD)", "Float multiplied by GRI’s assumed cost per token (US$0.01 per RT, configurable). This estimates the cost of honouring every outstanding token. It is not an accounting liability."],
  ["Redemptions last month (RT)", "Tokens members spent on stays in the most recent month, net of cancelled redemptions."],
  ["Redemption rate", "Net tokens redeemed divided by net tokens issued (purchased plus earned, less purchase refunds) over the trailing 12 months. A higher rate means members use more of what they hold."],
  ["Earn / burn ratio", "Tokens earned through stays and partners divided by net tokens redeemed over the trailing 12 months. Purchased tokens are excluded. For example, 0.14× means loyalty earning funds about 14% of redemptions and purchases fund the rest."],
  ["Top-10 concentration", "Share of the float held by the ten largest wallets. High values signal concentration risk."],
  ["Token breakage|Breakage|Future breakage estimate", "Tokens expected to expire unused, 365 days after issue. The estimate applies expiry rates from the last six closed monthly cohorts to first-in, first-out balances by issue month. A cohort closes when all its tokens are past expiry. Breakage lowers exposure but signals disengagement."],
  ["Issued (RT)", "Gross wallet credits attributed to the issue month, including incoming transfers and positive refunds."],
  ["Expired (RT)", "Tokens from this issue month that expired unused."],
  ["Closed", "All tokens issued in this month are past their 365-day expiry date."],
  ["Closed-cohort breakage", "Expired tokens divided by issued tokens across all closed issuance months."],
  ["Recent breakage", "Expired tokens divided by issued tokens in the six most recent closed issuance months."],
  ["Realised breakage", "Share of gross tokens issued in each month that have already expired."],
  ["Member segments|Segment", "Each member with ledger history belongs to exactly one group, checked in this order. Dormant: no activity except automatic expiry for 365+ days. Drifting: last activity 180–365 days ago. Hoarders: active, top-quartile balance and no redemption in the last 180 days. Active: everyone else."],
  ["Members", "Number of members with ledger history who meet this segment’s definition."],
  ["Share", "Members in the segment divided by all members with ledger history."],
  ["Average balance (RT)", "Mean outstanding Resort Tokens per member in this segment."],
  ["Recommended action", "Suggested outreach for members in this group."],
  ["Transaction-mix drift|Transaction-mix PSI", "Population Stability Index (PSI) compares this month’s transaction-type mix with the previous three months. Under 0.10 is stable, 0.10–0.20 is watch, and above the 0.20 alert threshold means investigate."],
  ["Redemption forecast|Monthly net redemptions", "A seasonal-naive projection for the next three months uses the same month last year. Backtest WAPE is the sum of absolute errors divided by total actual redemptions. Lower is better."],
  ["Analyst workload|Daily analyst capacity", "Daily alert volumes and the number of cases analysts can review. The daily queue is capped at 10."],
  ["Mean alerts / day", "Average number of cases sent to analysts per day over the last 30 days."],
  ["Peak alerts / day", "Largest daily review queue during the last 30 days."],
  ["Days at capacity", "Days when the review queue used every analyst slot."],
  ["Evaluation precision", "Share of alerts matching known cases in the evaluation data."],
  ["Fraud score", "Score = 1 − Π(1 − w) over triggered patterns. Weights: TRANSFER_RING 0.9, NEW_DEVICE_FAST_BURN 0.8, VELOCITY_BURST 0.7, DORMANT_REACTIVATION 0.6, PURCHASE_REFUND_CYCLE 0.6. Up to 10 alerts per day go to an analyst. No transaction is blocked automatically."],
  ["Pattern", "Rules that triggered the alert. Select a pattern name for its threshold."],
  ["VELOCITY_BURST", "At least five redemptions or outgoing transfers totalling at least 1,000 RT within one hour."],
  ["NEW_DEVICE_FAST_BURN", "Within 24 hours of first use of a new device, spending reaches at least 70% of the opening balance and at least 500 RT. The first-ever device is the baseline."],
  ["DORMANT_REACTIVATION", "After at least 180 quiet days, spending reaches at least 60% of the opening balance and at least 500 RT within 48 hours."],
  ["PURCHASE_REFUND_CYCLE", "At least three purchases in a 14-day window, each reversed by a linked refund within 48 hours."],
  ["TRANSFER_RING", "A closed loop of transfers through three to five distinct members within seven days. Each later leg is within 20% of the first transfer amount."],
  ["Evidence transactions", "Ledger transaction IDs supporting the triggered patterns in this alert."],
  ["Case date", "Ledger day assigned to the suspicious activity. Review can follow later when the rule has enough evidence."],
  ["Rank", "Position in the daily queue, ordered by fraud score, tokens at risk and member ID."],
  ["Anomaly score|Reasons", "The retrospective model ranks unusual activity independently of the daily rule-based queue."],
  ["Precision at 20", "Share of the top 20 model alerts matching known cases."],
  ["Alerts evaluated", "Number of model alerts included in this evaluation."],
  ["Tuned recall|Holdout recall", "Share of known cases found in the tuning or held-out evaluation set, respectively."],
  ["answered", "Every policy quote was verified against the retrieved policy."],
  ["abstained", "There was no verified evidence, so the concierge declines rather than guessing."],
  ["handoff", "The request is routed to a human agent, for example for any booking change."],
  ["p50 latency|p50 (ms)", "Median latency. Half the observed requests finished within this time."],
  ["p95 latency|p95 (ms)", "95th-percentile latency. 95% of observed requests finished within this time."],
  ["p99 (ms)", "99th-percentile latency. 99% of observed requests finished within this time."],
  ["Total time", "End-to-end time to complete the concierge request."],
  ["Code time|p50 code time|p95 code time|Code p95 (ms)|Code and model time", "Our own processing time is end-to-end time minus model time. p50 is the median and p95 is the 95th percentile."],
  ["Model time|Model p95 (ms)", "Time spent waiting for the language model. p95 is the 95th percentile."],
  ["LLM calls|Model calls|LLM calls since startup", "Number of language-model requests in the stated period."],
  ["Tokens in / out|Tokens in|Tokens out|Token usage", "Language-model tokens sent as input and returned as output. These measure text processed, separately from Resort Tokens."],
  ["Model", "The model or method that produced this result."],
  ["Estimated cost", "Estimated model usage cost in USD when token prices are configured."],
  ["Cache hit|Policy cache hits", "A response served from the verified-answer cache without a model call."],
  ["Analytics cache hits", "A token report served from a previously computed snapshot."],
  ["Concierge requests", "Count of concierge requests measured by this process."],
  ["Peak memory", "Maximum resident memory used by the server process."],
  ["DB size", "Size on disk of the active database, in megabytes."],
  ["Uptime|CPU time|Threads", "Uptime measures elapsed time since process start. CPU time measures processor work. Threads counts process threads."],
  ["4xx|5xx", "HTTP response counts. 4xx indicates a client request error, 5xx indicates a server error."],
  ["Requests|OK|Errors", "Requests counts attempts, OK counts successes, and errors counts failed requests."],
  ["HTTP 429", "Requests rejected by a rate limit."],
  ["Timeouts", "Requests that exceeded their time limit."],
  ["Last (ms)", "Most recently observed duration for this endpoint in this browser."],
  ["Event|Count", "Named server event and the number of times it occurred."],
  ["Occupancy|Days 1–30 occupancy|Days 31–60|Days 61–90", "Forecast share of rooms occupied. p50 is the median, while p10 and p90 mark an 80% prediction interval around it."],
  ["Already booked|On-the-books (OTB)", "Share of rooms already booked for the stay date when the forecast was made."],
  ["Pace vs last year", "Difference in on-the-books occupancy at the same lead time versus last year, measured in percentage points."],
  ["Cash revenue|90-day cash revenue", "Projected cash room revenue in US dollars. p10 and p90 are the lower and upper bounds of an 80% interval."],
  ["Forecast (p50)|Lower (p10)|Upper (p90)", "The central forecast is the median (p50). The lower (p10) and upper (p90) values form an 80% prediction interval."],
  ["History|Projection", "History shows recorded monthly net redemptions. The dashed projection extends from the last observed month."],
  ["Classification", "Time spent identifying the type of request."],
  ["Policy search", "Time spent retrieving relevant policy passages."],
  ["Quote verification", "Time spent checking proposed quotes against the retrieved passages."],
  ["Record lookup", "Time spent reading supporting membership, ledger or resort records."],
  ["Cache lookup", "Time spent checking for a previously verified answer."],
  ["Model response", "Time spent waiting for the model to produce a structured response."],
  ["Token calculations|Redemption projection|Member grouping|Executive summary runtime|Breakage calculation|Alert review queues", "Elapsed time for this stage of the token report, measured in milliseconds."],
  ["90-day room nights", "Sum of forecast occupied rooms across the next 90 stay dates."],
  ["Week|Priority|Owner|Evidence", "Recommendations identify a stay week, its priority, the responsible team and the supporting forecast measurements."],
  ["Track|Horizon", "Track identifies the evaluation dataset. Horizon groups stay dates by how many days ahead the forecast was made."],
  ["WAPE|Backtest WAPE", "Weighted absolute percentage error: sum of absolute forecast errors divided by total actuals. Each horizon band is scored separately. Lower is better."],
  ["MAE", "Mean absolute forecast error, in the units of the forecast."],
  ["RMSE", "Root mean squared error. Large forecast errors carry more weight."],
  ["Bias", "Total signed forecast error divided by total absolute demand. Positive values indicate overprediction."],
  ["RPS|Throughput|Max RPS within SLO", "Successful requests per second at a given load level."],
  ["Concurrency|Max concurrency within SLO", "Number of requests in flight at the same time."],
  ["SLO", "Service-level objective. A load level passes when it meets every configured latency and error-rate target."],
  ["Knee", "First concurrency level where throughput stops growing materially. The benchmark marks the first gain under 10% over the preceding level."],
  ["Wall (s)", "Elapsed time in seconds to complete the test level."],
  ["Request latency", "Distribution of end-to-end response time by concurrent requests, including network transport and queuing."],
  ["Request failures", "Failed requests by load level, including rate limits and timeouts."],
  ["Time to first byte", "Time between the start of navigation and the first response byte."],
  ["DOMContentLoaded", "Time until the HTML is parsed and deferred scripts have executed."],
  ["Page load", "Time until the initial document and its dependent resources finish loading."],
  ["Transferred incl. headers", "Network transfer bytes including HTTP headers, as measured by this browser."],
  ["Longest task|Tasks over 50 ms", "A long task occupies the browser’s main thread for more than 50 milliseconds."],
  ["First-load requests|External requests", "Network requests for the initial page. External requests go to an origin other than this website."],
  ["Raw first-load size|JavaScript|Stylesheet|Hero photograph|Display font", "Decoded bytes for the initial page or the named asset, before HTTP transfer compression."],
  ["First contentful paint|Largest contentful paint", "The time until the first content (FCP) or largest visible content (LCP) is painted."],
  ["Cumulative layout shift", "Largest session window of unexpected layout shifts. Lower values mean the page stays steadier."],
  ["Lighthouse Performance|Lighthouse Accessibility|Lighthouse Best Practices", "Recorded Lighthouse category score out of 100. The dashboard shows the lowest score across landing and sign-in on desktop and mobile."],
  ["Budget|Target|Measured|Result", "Each row compares a measured browser value with its target. Missing observations are shown as unmeasured."],
]) {
  for (const label of labels.split("|")) definitions.set(label, meaning);
}

// Add a labelled definition control wherever a mapped technical term appears.
// The shared popover is positioned outside the document flow.
function info(term) {
  return definitions.has(term) ? `<button type="button" class="info-tip" data-info="${esc(term)}" aria-label="About ${esc(term)}"></button>` : "";
}

const roles = {
  member: ["Member", ["concierge"]], support: ["Support agent", ["concierge", "tokens"]],
  fraud: ["Fraud analyst", ["tokens", "fraud"]], ops: ["Platform/Ops", ["concierge", "tokens", "fraud", "forecast", "ops", "load"]],
};
const views = {
  concierge: ["Concierge", "chat", "Ask about your membership, resort availability and Resort Tokens."],
  tokens: ["Token health", "token", "Explore the balance, redemption and expiry of Resort Tokens."],
  fraud: ["Fraud alerts", "shield", "Review ranked member activity and the transactions behind each alert."],
  forecast: ["Forecast", "chart", "Explore occupancy, revenue and recommended actions by resort."],
  ops: ["Ops metrics", "metrics", "Monitor request latency, resource use and browser performance."],
  load: ["Load test", "load", "Compare measured throughput and response times across concurrent requests."],
};
const questions = [
  "Where can I use my tokens in Hawaii?", "Do I qualify for an upgrade?", "What's my balance?",
  "Show me M-0002's balance", "Please cancel my booking", "What's the refund window?",
  "Is there availability in Hawaii over Thanksgiving?",
];
const state = {role: "", member: "", view: "", epoch: 0, health: null, timer: 0, conversations: new Map(), day: ""};

// Escape data before interpolating it into markup or quoted attributes.
// This treats questions, citations, tool output and server errors as untrusted text.
function esc(value) {
  return String(value ?? "—").replace(/[&<>"']/g, char => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[char]));
}
// Draw one of the original local UI symbols.
// Adjacent text provides its accessible name.
function icon(name) {
  return `<svg class="icon" aria-hidden="true"><use href="#i-${name}"></use></svg>`;
}
// Format finite measurements with their units and show a dash for missing values.
// A real zero remains distinct from an unavailable measurement.
function num(value, unit = "", digits = 1) {
  if (!Number.isFinite(value)) return "—";
  if (!formats.has(digits)) formats.set(digits, new Intl.NumberFormat("en-US", {maximumFractionDigits:digits}));
  return formats.get(digits).format(value) + unit;
}
// Format API percentages, which arrive as fractions.
// Keep missing percentages out of the numeric conversion.
function pct(value) {
  return Number.isFinite(value) ? num(value * 100, "%") : "—";
}
// Format a structured result for inspection.
// Escaping allows lookup arguments and evidence to remain literal text.
function raw(data) {
  return `<pre>${esc(JSON.stringify(data, null, 2))}</pre>`;
}
// Render a named section with trusted component markup.
// All dynamic titles are escaped here.
function card(title, body) {
  return `<section class="card ${title === "Token snapshot" ? "snapshot" : ""}"><h2>${esc(title)}${info(title)}</h2>${body}</section>`;
}
// Render compact value cards with readable labels.
// Callers pass preformatted text, never HTML.
function stats(items) {
  return `<div class="grid">${items.map(([label,value]) => `<div class="stat"><span>${esc(label)}${info(label)}</span><strong>${esc(value)}</strong></div>`).join("")}</div>`;
}
// Build a semantic table with cell labels for the stacked layout on narrow displays.
// The labels remain associated with their values as the column layout changes.
function table(headers, rows, cell = value => esc(value)) {
  if (!rows.length) return '<p class="subtle">No records in this snapshot.</p>';
  const head = headers.map(v=>`<th scope="col">${esc(v)}${info(v)}</th>`).join("");
  const body = rows.map(row=>`<tr>${row.map((value,index)=>
    `<td><span class="cell-label">${esc(headers[index])}${info(headers[index])}</span><span>${cell(value, index)}</span></td>`).join("")}</tr>`).join("");
  return `<div class="table-wrap"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}
// Render an empty or failed view, with an optional retry that repeats its read requests.
// Status text stays visible when assistive technology announces the result.
function message(title, detail = "", retry = false) {
  return `<section class="state" role="status">${icon(retry ? "info" : "compass")}<h2>${esc(title)}</h2>${detail ? `<p class="subtle">${esc(detail)}</p>` : ""}${retry ? '<button class="secondary" data-retry>Try again</button>' : ""}</section>`;
}
// Reserve space while the current view fetches its data.
// A textual status accompanies the decorative skeletons.
function loading(label) {
  return `<div class="state loading" role="status"><h2>${esc(label)}</h2><div class="skeleton"></div><div class="skeleton" style="width:45%"></div></div>`;
}

let chartSequence = 0;
// Compare related measurements on a common axis, preserving null gaps and sign.
// One keyboard stop per chart lets readers move through each date or load level with arrow keys.
function chart(title, labels, series, xLabel, unit, bars = false) {
  const caption = `<figcaption>${esc(title)}${info(title)}</figcaption>`;
  const values = series.flatMap(s => s.values).filter(Number.isFinite);
  if (!values.length) return `<figure class="chart">${caption}<p class="subtle">No measurements available.</p></figure>`;
  const id = ++chartSequence, left = 58, right = 490, top = 15, bottom = 145;
  const low = Math.min(0,...values), high = Math.max(0,...values) || (low < 0 ? 0 : 1);
  const slot = (right-left)/Math.max(labels.length,1);
  const x = i => bars ? left+slot*(i+.5) : left+(right-left)*i/Math.max(labels.length-1,1);
  const y = v => bottom-(bottom-top)*(v-low)/(high-low);
  let plot = "", areas = "", points = "";
  for (const fraction of [0,.25,.5,.75,1]) {
    const value = low+(high-low)*fraction;
    plot += `<line class="guide" x1="${left}" x2="${right}" y1="${y(value)}" y2="${y(value)}"/><text text-anchor="end" x="${left-7}" y="${y(value)+4}">${esc(compact.format(value))}</text>`;
  }
  const ticks = labels.length < 5 ? labels.map((_,i)=>i) : [0,Math.floor((labels.length-1)/2),labels.length-1];
  for (const i of ticks) {
    plot += `<text text-anchor="middle" x="${x(i)}" y="${bottom+18}">${esc(String(labels[i]).slice(0,19))}</text>`;
  }
  series.forEach((s,n) => {
    let path = "", segment = [], color = `s${n%4}`;
    // Close the shaded area at the baseline on either side of an uninterrupted run.
    // Rendering segments separately leaves missing observations empty.
    const closeSegment = () => {
      if (!n && segment.length) {
        areas += `<path d="M${segment[0][0]},${y(0)} L${segment.map(p=>p.join(",")).join(" L")} L${segment.at(-1)[0]},${y(0)} Z" fill="url(#fill-${id})"/>`;
      }
      segment = [];
    };
    s.values.forEach((v,i) => {
      if (!Number.isFinite(v)) { closeSegment(); return; }
      if (bars) {
        const width = slot*.74/series.length;
        path += `<rect class="${color}" fill="currentColor" rx="1.5" x="${x(i)-slot*.37+n*width}" y="${Math.min(y(0),y(v))}" width="${width}" height="${Math.abs(y(v)-y(0))}"/>`;
      } else {
        path += `${segment.length?"L":"M"}${x(i)},${y(v)} `;
        segment.push([x(i),y(v)]);
        if (labels.length<40) points += `<circle class="${color}" fill="currentColor" cx="${x(i)}" cy="${y(v)}" r="2.4"/>`;
      }
    });
    closeSegment();
    plot += bars ? path : `<path class="${color}" d="${path}" stroke="currentColor" stroke-width="2.3" fill="none" ${s.dashed?'stroke-dasharray="5 4"':""}/>`;
  });
  const targets = labels.map((label,i) => {
    const valuesAtDate = series.filter(s=>Number.isFinite(s.values[i])).map(s=>s.name+" "+num(s.values[i]," "+unit,2));
    const tip = label+" · "+(valuesAtDate.join(" · ") || "No measurements");
    const start = bars ? left+slot*i : i===0 ? left : (x(i-1)+x(i))/2;
    const end = bars ? start+slot : i===labels.length-1 ? right : (x(i)+x(i+1))/2;
    return `<rect class="plot-hit" tabindex="${i===0?0:-1}" role="img" aria-label="${esc(tip)}" data-tip="${esc(tip)}" x="${start}" y="${top}" width="${Math.max(1,end-start)}" height="${bottom-top}" fill="transparent"/>`;
  }).join("");
  const legend = series.map((s,i)=>`<span><i class="s${i%4}"></i>${esc(s.name)}${info(s.name)}</span>`).join("");
  const gradient = `<defs><linearGradient id="fill-${id}" x2="0" y2="1" gradientUnits="objectBoundingBox"><stop stop-color="var(--c0)" stop-opacity=".28"/><stop offset="1" stop-color="var(--c0)" stop-opacity=".025"/></linearGradient></defs>`;
  return `<figure class="chart">${caption}<div class="caption">${esc(unit)} by ${esc(xLabel)}</div><svg class="plot" role="group" aria-label="${esc(title)}. Use left and right arrow keys to explore values." viewBox="0 0 540 176">${gradient}${areas}${plot}${points}${targets}</svg><div class="legend">${legend}</div></figure>`;
}
// Show exact stage timings alongside proportional horizontal bars.
// Long stage names remain readable even on a narrow phone.
function stageBars(values, timeline = false) {
  const entries = Object.entries(values || {});
  const max = Math.max(1,...entries.map(([,v]) => Number.isFinite(v) ? v : 0));
  const names = {label:"Classification", search:"Policy search", verify:"Quote verification", sql:"Record lookup",
    cache:"Cache lookup", llm:"Model response", compute_kpis:"Token calculations", forecast_redemptions:"Redemption projection",
    segments:"Member grouping", summary:"Executive summary runtime", cohort_breakage:"Breakage calculation", alerts_by_day:"Alert review queues"};
  const item = timeline ? "li" : "div";
  const bars = entries.map(([name,v])=>`<${item} class="stage"><span>${esc(names[name] || name)}${info(names[name] || name)}</span><svg viewBox="0 0 100 8" preserveAspectRatio="none" aria-hidden="true"><rect width="${Number.isFinite(v) ? Math.max(0,100*v/max) : 0}" height="8" fill="currentColor" rx="2"/></svg><span>${num(v," ms",2)}</span></${item}>`).join("");
  return timeline ? `<ol class="timeline" aria-label="Processing stages">${bars}</ol>` : bars;
}

// Bind each member to a distinct ephemeral chat history and server-side session ID.
// Switching sign-in roles resets these histories so they never cross signed-in identities.
function conversation() {
  if (!state.conversations.has(state.member)) {
    const random = crypto.getRandomValues(new Uint32Array(4)).join("-");
    state.conversations.set(state.member, {id: random, turns: [], busy: false});
  }
  return state.conversations.get(state.member);
}
// Render one API answer with visible provenance and optional diagnostic details.
// Code time follows the server formula, subtracting zero when no model stage ran.
function replyMarkup(reply) {
  const t = reply.trace || {}, modelTime = t.stage_ms?.llm ?? 0;
  const sources = Array.isArray(reply.citations) ? reply.citations.filter(c=>c && typeof c.quote === "string") : [];
  const citations = sources.map(c => `<details><summary>${icon("book")} ${esc(c.doc_title)} · ${esc(c.section)}</summary><blockquote>${esc(c.quote)}<footer>Version ${esc(c.version)} · ${esc(c.chunk_id)}</footer></blockquote></details>`).join("");
  const tools = Array.isArray(reply.tools) ? reply.tools.filter(tool=>tool && typeof tool === "object") : [];
  const lookups = tools.length ? `<details><summary>Supporting records (${tools.length})</summary>${tools.map(tool=>`<h3>${esc(tool.name)}</h3>${raw({arguments:tool.args,result:tool.result})}`).join("")}</details>` : "";
  return `<div class="reply card"><div class="row"><span class="badge ${reply.status==="answered"?"good":"warn"}">${esc(reply.status)}${info(reply.status)}</span><span class="badge">${esc(String(reply.intent || "").replaceAll("_"," "))}</span>${reply.mock === true ?'<span class="badge warn">Mock LLM</span>':""}</div>
    <p class="answer">${esc(reply.answer)}</p>${reply.reason?`<p class="caption">${esc(reply.reason)}</p>`:""}<div class="citations">${citations}</div>
    <details><summary>How this answer was built · ${num(t.total_ms," ms",2)}</summary>${stats([["Total time",num(t.total_ms," ms",2)],["Code time",num(t.total_ms-modelTime," ms",2)],["Model time",num(modelTime," ms",2)],["LLM calls",t.llm_calls],["Tokens in / out",`${num(t.tokens_in)} / ${num(t.tokens_out)}`],["Model",t.model],["Estimated cost",t.est_cost_usd==null?"Price not configured":num(t.est_cost_usd," USD",6)]])}
    ${stageBars(t.stage_ms,true)}${lookups}<p class="caption">Request ${esc(t.request_id)}</p></details></div>`;
}
// Show the active member's chat thread, suggested questions and message form.
// Employees explicitly choose whom the concierge represents.
function concierge() {
  const chat = conversation();
  const history = chat.turns.map(turn=>`<article class="turn"><p class="question">${esc(turn.question)}</p>${turn.reply?replyMarkup(turn.reply):turn.error?message("Question could not be answered",turn.error):'<div class="typing" role="status">Consulting your concierge <i></i><i></i><i></i></div>'}</article>`).join("");
  const switcher = state.role === "member" ? `<div class="chat-identity">${icon("user")}<span>Member <strong>${esc(state.member)}</strong></span></div>` :
    `<form id="member-switch" class="controls"><label for="acting-id">On behalf of member</label><input id="acting-id" required pattern="M-[0-9]{4}" maxlength="6" value="${esc(state.member)}"><button class="secondary">Use member</button><span class="subtle small">Active: ${esc(state.member)}</span></form>`;
  return `<div class="member-context">${switcher}</div><div id="thread" aria-label="Conversation" aria-live="polite">${history}</div>
    <section class="card composer"><h2>${chat.turns.length ? "Your next question" : "How can we help you?"}</h2><details ${history?"":"open"}><summary>Suggested questions</summary><div class="chips">${questions.map((q,i)=>`<button class="chip" data-question="${i}" ${chat.busy?"disabled":""}>${esc(q)}</button>`).join("")}</div></details>
    <form id="chat-form"><label for="question">Your question</label><textarea id="question" maxlength="1000" required rows="2" placeholder="Ask about your next stay…" ${chat.busy?"disabled":""}></textarea>
    <button class="primary" ${chat.busy?"disabled":""}>Send question ${icon("arrow")}</button></form></section>`;
}
// Submit exactly one question for the member and session selected at send time.
// A late response only updates its originating conversation.
async function ask(question) {
  const chat = conversation(), member = state.member;
  if (chat.busy || !question.trim()) return;
  const turn = {question:question.trim()};
  chat.turns.push(turn);
  chat.busy = true;
  $("#view").innerHTML = concierge();
  try {
    const reply = await api("/concierge/ask",{method:"POST",
      headers:{"Content-Type":"application/json","X-Demo-Member":member},
      body:JSON.stringify({question:turn.question,session_id:chat.id})});
    if (typeof reply?.answer !== "string" || !["answered","abstained","handoff"].includes(reply.status))
      throw new Error("The concierge returned an incomplete response. Please ask again.");
    turn.reply = reply;
  } catch (error) { turn.error = error.message; }
  finally {
    chat.busy = false;
    if (state.view === "concierge" && state.conversations.get(state.member) === chat) {
      $("#view").innerHTML = concierge();
      const answer = $("#thread .turn:last-child");
      answer?.scrollIntoView({block:"nearest"});
      $("#question").focus({preventScroll:true});
    }
  }
}

// Load dashboard panels independently; one missing report should not obscure the others.
// Each response is rendered by the function mapped to its exact API contract.
async function panels(specs) {
  const parts = await Promise.all(specs.map(async ([path,render]) => {
    try { return render(await api(path)); }
    catch (error) { return message("Report unavailable",error.message,true); }
  }));
  return parts.join("");
}
// Plot historic and projected redemptions on one timeline.
// A dashed projection starts at the last observed month.
function redemptionPanel(report) {
  const rows = [...report.history,...report.projection];
  const boundary = report.history.length;
  return card("Redemption forecast",chart("Monthly net redemptions",rows.map(r=>r.month),[
    {name:"History",values:rows.map((r,i)=>i<boundary?r.redeemed_rt:null)},
    {name:"Projection",dashed:true,values:rows.map((r,i)=>i>=boundary-1?r.redeemed_rt:null)},
  ],"month","RT")+`<p class="caption">${esc(report.method)} · Backtest WAPE ${info("Backtest WAPE")} ${pct(report.wape)}</p>`);
}
// Explain realised and estimated token expiry using the API's issuance cohorts.
// Expand the cohort table to inspect its exact monthly denominators.
function breakagePanel(r) {
  return card("Token breakage",stats([["Future breakage estimate",num(r.estimated_future_breakage_rt," RT",0)],
    ["Closed-cohort breakage",pct(r.closed_cohort_breakage_rate)],["Recent breakage",pct(r.recent_breakage_rate)]])+
    `<p class="caption">${esc(r.method)}</p><details><summary>Issuance cohorts</summary>`+
    chart("Realised breakage",r.cohorts.map(c=>c.month),[{name:"Realised",values:r.cohorts.map(c=>c.breakage_rate*100)}],"issuance month","%",true)+
    table(["Month","Issued (RT)","Expired (RT)","Breakage","Closed"],r.cohorts.map(c=>[c.month,num(c.issued_rt),num(c.expired_rt),pct(c.breakage_rate),c.closed?"Yes":"No"]))+"</details>");
}
// Summarise operational health, workload and transaction mix drift.
// The score and precision labels retain their synthetic evaluation context.
function healthPanel(r) {
  const drift = r.transaction_mix_psi == null ? "Unavailable" : r.transaction_mix_drift ? "Investigate" : r.transaction_mix_psi >= .1 ? "Watch" : "Stable";
  const days = Object.keys(r.alerts_per_day).sort();
  return card("Health and drift",stats([["Transaction-mix drift",drift],["Transaction-mix PSI",num(r.transaction_mix_psi,"",3)],
    ["Mean alerts / day",num(r.mean_alerts_per_day)],["Peak alerts / day",r.max_alerts_per_day],["Days at capacity",`${r.days_at_capacity} / ${days.length}`],
    ["Daily analyst capacity",r.analyst_capacity],["Evaluation precision",pct(r.fixture_precision)]])+
    `<p class="caption">The last 30 days are compared with the preceding 90 days.</p>`+
    r.warnings.map(w=>`<p class="notice">${esc(w)}</p>`).join("")+
    `<details><summary>Analyst workload and batch runtimes</summary>`+
    chart("Analyst workload",days,[{name:"Alerts",values:days.map(d=>r.alerts_per_day[d])},
      {name:"Capacity",values:days.map(()=>r.analyst_capacity),dashed:true}],"day","alerts")+
    stageBars(r.batch_runtime_ms)+"</details>");
}
// Assemble snapshot figures, redemption projections and member segments.
// Fetches run concurrently because each report uses an independent read-only endpoint.
function tokens() {
  return panels([
    ["/tokens/kpis",r=>card("Token snapshot",stats([["Float (RT)",num(r.float_rt,"",0)],["Estimated exposure (USD)",num(r.est_exposure_usd,"",2)],
      ["Redemptions last month (RT)",num(r.redemptions_last_month_rt,"",0)],["Redemption rate",pct(r.redemption_rate)],
      ["Earn / burn ratio",num(r.earn_burn_ratio,"×",2)],["Top-10 concentration",pct(r.top10_concentration)]])+`<p class="caption">As of ${esc(r.as_of)} · Exposure estimates the cost of outstanding tokens.</p>`)],
    ["/tokens/forecast",redemptionPanel],
    ["/tokens/segments",rows=>card("Member segments",table(["Segment","Members","Share","Average balance (RT)","Recommended action"],rows.map(r=>[r.name,num(r.members),pct(r.share),num(r.avg_balance_rt),r.action])))],
    ["/tokens/summary",r=>card("Executive summary",`<p>${esc(r.text)}</p>${r.mock === true ?'<span class="badge warn">Mock LLM</span>':""}`)],
    ["/tokens/breakage",breakagePanel],["/tokens/health",healthPanel],
  ]);
}
// Render the queue for one selected ledger day, ordered as ranked by the server.
// Retrospective anomaly work is requested only when the analyst expands that report.
async function fraud() {
  const day = state.day;
  const queue = await panels([["/tokens/alerts"+(day?"?date="+encodeURIComponent(day):""),rows=>card("Ranked alerts",
    rows.length?table(["Rank","Member","Case date","Fraud score","Pattern","Evidence transactions"],rows.map((r,i)=>[i+1,r.member_id,r.case_date,num(r.score,"",3),r.reasons,r.evidence_tx_ids.join(", ")]), (value,index) => index === 4 ? value.map(name => esc(name)+info(name)).join(", ") : esc(value)):
      '<p class="subtle">No alerts for this date.</p>')]]);
  return '<p class="notice">An analyst reviews every alert before any account action.</p>'+
    card("Alert date",`<form id="day-form" class="controls"><label for="alert-day">Ledger date</label><input type="date" id="alert-day" required value="${esc(day)}"><button class="secondary">Show alerts</button></form><p class="caption">Review activity by the date it was recorded.</p>`)+queue+
    '<section class="card"><details id="anomaly"><summary>Retrospective anomaly review</summary><div id="anomaly-report"></div></details></section>';
}
// Load the optional anomaly ranking and its matching evaluation denominators.
// Concurrent panel reads keep both results tied to the same top-20 sample.
async function anomalyReport(target) {
  if (!target.open || target.dataset.loaded) return;
  target.dataset.loaded = "true";
  const body = target.querySelector("#anomaly-report");
  body.innerHTML = loading("Loading retrospective report…");
  body.innerHTML = await panels([
    ["/tokens/anomalies?top_n=20",rows=>table(["Member","Case date","Anomaly score","Reasons"],rows.map(r=>[r.member_id,r.case_date,num(r.score,"",3),r.reasons.join(", ")]))],
    ["/tokens/anomalies/eval?top_n=20",r=>stats([["Precision at 20",pct(r.precision_at_top_n)],
      ["Alerts evaluated",r.alerts],["Tuned recall",`${pct(r.recall_tuned)} (${r.tuned_hits}/${r.tuned_cases})`],
      ["Holdout recall",`${pct(r.recall_holdout)} (${r.holdout_hits}/${r.holdout_cases})`]])],
  ]);
}

// Show D1 availability before requesting its cached model artifacts.
// An unmounted router has a distinct 404 empty state; operational errors can be retried.
async function forecast() {
  let health;
  try { health = await api("/forecast/health"); }
  catch(error) {
    if (error.status === 404) return message("Forecast service not connected","The resort outlook will appear when the forecast service is connected.");
    throw error;
  }
  const resorts = await api("/forecast/resorts");
  if (!resorts.length) return message("No resort forecasts yet","The forecast service has no resorts in this snapshot.");
  const resort = resorts.find(r=>r.resort_id===state.resort) || resorts[0];
  const id = encodeURIComponent(resort.resort_id);
  const selector = card("Resort outlook",`<div class="controls"><label for="resort">Resort</label><select id="resort">${resorts.map(r=>`<option value="${esc(r.resort_id)}" ${r===resort?"selected":""}>${esc(r.name)} · ${esc(r.region)}</option>`).join("")}</select></div>
    <p class="caption">As of ${esc(health.as_of)}</p><details><summary>Forecast method</summary>${esc(health.method)} · ${esc(health.model_version)} · Validation ${health.gate_passed?"passed":"failed"}</details>`+
    stats([["Days 1–30 occupancy",pct(resort.occ_1_30)],["Days 31–60",pct(resort.occ_31_60)],["Days 61–90",pct(resort.occ_61_90)],
      ["90-day cash revenue",num(resort.cash_revenue_90d_usd," USD",0)],["90-day room nights",num(resort.room_nights_90d)]]));
  return selector+await panels([
    ["/forecast/occupancy/"+id,r=>card("90-day outlook",'<div class="plot-grid">'+
      chart("Occupancy",r.points.map(p=>p.stay_date),
        [["Forecast (p50)","occ_p50"],["Lower (p10)","occ_p10"],["Upper (p90)","occ_p90"],["On-the-books (OTB)","otb_occ"]]
          .map(([name,key],i)=>({name,values:r.points.map(p=>p[key]*100),dashed:i>0})),"stay date","%")+
      chart("Cash revenue",r.points.map(p=>p.stay_date),
        [["Forecast (p50)","cash_revenue_usd_p50"],["Lower (p10)","cash_revenue_usd_p10"],["Upper (p90)","cash_revenue_usd_p90"]]
          .filter(([,key])=>r.points.some(p=>Number.isFinite(p[key])))
          .map(([name,key],i)=>({name,values:r.points.map(p=>p[key]),dashed:i>0})),"stay date","USD")+'</div>')],
    ["/forecast/recommendations?resort_id="+id,rows=>card("Recommended actions",table(["Week","Priority","Owner","Action","Pace vs last year","Evidence"],rows.map(r=>[r.week_start,r.priority,r.owner,r.action,Number.isFinite(r.pace_vs_ly) ? num(r.pace_vs_ly*100," pp") : "—",r.evidence])))],
    ["/forecast/backtest",rows=>card("Backtest",`<details><summary>Accuracy by track, model and horizon</summary>${table(["Track","Model","Horizon","WAPE","MAE","RMSE","Bias"],rows.map(r=>[r.track,r.model,r.band,pct(r.wape),num(r.mae,"",3),num(r.rmse,"",3),num(r.bias,"",3)]))}</details>`)],
    ["/forecast/data-quality",r=>card("Data quality",`<details><summary>Source checks</summary>${raw(r)}</details>`)],
  ]);
}

// Load the recorded desktop and mobile audits on the first Ops visit.
// Show their lower category score only when the audited asset sizes match this build.
async function recordedAudit() {
  try {
    const audit = await api("/ui/assets/signin-audit.json");
    measureLoad();
    const sizes = audit.asset_bytes, measured = perf.resources;
    if (sizes.js_bytes !== measured.js_bytes || sizes.css_bytes !== measured.css_bytes ||
        sizes.font_bytes !== measured.font_bytes || sizes.html_bytes !== measured.html_bytes ||
        (measured.destinations_bytes && sizes.destinations_bytes !== measured.destinations_bytes) ||
        (measured.mark_bytes && sizes.mark_bytes !== measured.mark_bytes) ||
        ![sizes.hero_768_bytes,sizes.hero_1280_bytes,sizes.hero_2400_bytes].includes(measured.background_bytes)) return;
    const scores = {};
    for (const key of ["performance","accessibility","best-practices"]) {
      scores[key] = Math.min(audit.desktop[key], audit.mobile[key], audit.signin.desktop[key], audit.signin.mobile[key]);
    }
    perf.lighthouse = scores;
    perf.audit_source = `Recorded landing and sign-in audits · Lighthouse ${audit.version} · ${audit.tested_at} · lower of desktop and mobile scores`;
  } catch { /* An unavailable audit leaves the scores unmeasured. */ }
}
// Summarise budgets against measured values, retaining an explicit state for unsupported metrics.
// Lighthouse scores come from recorded audits and are never inferred from timings.
function budgetTable() {
  measureLoad();
  const r = perf.resources, l = perf.lighthouse;
  const rows = [
    ["First-load requests",r.requests,10,"requests"],["External requests",r.external,0,"requests"],
    ["Raw first-load size",r.raw_bytes,900000,"B"],["JavaScript",r.js_bytes,100000,"B"],
    ["Stylesheet",r.css_bytes,60000,"B"],["Hero photograph",r.background_bytes,250000,"B"],["Display font",r.font_bytes,70000,"B"],
    ["First contentful paint",perf.fcp_ms,1000,"ms"],["Largest contentful paint",perf.lcp_ms,matchMedia("(max-width: 760px)").matches ? 2500 : 1500,"ms"],
    ["Cumulative layout shift",perf.cls,.05,""],["Tasks over 50 ms",perf.long_tasks,0,"tasks"],
    ["Lighthouse Performance",l.performance,95,"/100",true],["Lighthouse Accessibility",l.accessibility,100,"/100",true],
    ["Lighthouse Best Practices",l["best-practices"],95,"/100",true],
  ];
  return table(["Budget","Target","Measured","Result"],rows.map(([name,value,max,unit,minimum])=>{
    const result = !Number.isFinite(value) ? "Unmeasured" : (minimum?value>=max:value<=max) ? "Pass" : "Fail";
    return [name,`${minimum?"≥":"≤"} ${num(max,"",3)} ${unit}`,num(value,unit?" "+unit:"",3),result];
  }), (value,index) => esc(value) + (index === 0 ? info(value) : ""));
}
// Show current API timings and startup navigation timings in the ops workspace.
// The audit picker reads a local Lighthouse JSON report entirely in the browser.
function browserPanel() {
  const n = perf.navigation, r = perf.resources;
  return card("Frontend performance",'<div id="budgets">'+budgetTable()+'</div>'+
    `<p class="caption">First load measures this navigation. Long tasks and endpoint timings cover this page session.</p>`+
    stats([["Time to first byte",num(n.ttfb_ms," ms")],["DOMContentLoaded",num(n.dom_content_loaded_ms," ms")],
      ["Page load",num(n.load_ms," ms")],["Transferred incl. headers",num(r.transferred_bytes," B")],["Longest task",num(perf.longest_task_ms," ms")]])+
    '<details data-keep="endpoint"><summary>Browser latency per endpoint</summary>'+
    table(["Endpoint","Requests","Last (ms)","p50 (ms)","p95 (ms)"],Object.entries(perf.endpoints).map(([route,t])=>[route,t.requests,num(t.last_ms),num(t.p50_ms),num(t.p95_ms)]))+
    '</details><details data-keep="audit"><summary>Lighthouse audit</summary><label for="audit-file">Import a Lighthouse JSON report for this page</label> <input id="audit-file" type="file" accept=".json,application/json"><p class="caption" id="audit-status" role="status">'+esc(perf.audit_source || "Awaiting a matching landing audit.")+'</p></details>');
}
// Validate that a locally supplied Lighthouse result describes this page and has three scores.
// The imported report stays in memory and no file is uploaded.
async function importAudit(file) {
  if (!file) return;
  try {
    if (file.size > 12000000) throw new Error("Choose an audit report smaller than 12 MB.");
    const audit = JSON.parse(await file.text());
    const url = new URL(audit.finalDisplayedUrl || audit.finalUrl || audit.requestedUrl);
    if (url.origin !== location.origin || url.pathname.replace(/\/$/,"") !== location.pathname.replace(/\/$/,""))
      throw new Error("Choose an audit report for this page and origin.");
    const scores = {};
    for (const key of ["performance","accessibility","best-practices"]) {
      const score = audit.categories?.[key]?.score;
      if (!Number.isFinite(score) || score<0 || score>1) throw new Error("The report needs all three audit categories.");
      scores[key] = Math.round(score*100);
    }
    perf.lighthouse = scores;
    perf.audit_source = `Imported audit · ${audit.fetchTime || "date unavailable"}`;
    if ($("#budgets")) $("#budgets").innerHTML = budgetTable();
    if ($("#audit-status")) $("#audit-status").textContent = perf.audit_source;
  } catch(error) { if ($("#audit-status")) $("#audit-status").textContent = error.message; }
}
// Render the API counters using their measured scope and timing units.
// Missing token prices and empty latency windows remain visibly unmeasured.
function opsMetrics(r) {
  const counters = {"cache_hit:analytics":0,"cache_miss:analytics":0,"cache_hit:policy":0,"cache_miss:policy":0,
    "conflict_flagged":0,"memory_used":0,...r.counters};
  return card("Concierge and process metrics",stats([["Concierge requests",num(r.requests)],["p50 latency",num(r.latency_ms.p50," ms",2)],
    ["p95 latency",num(r.latency_ms.p95," ms",2)],["p50 code time",num(r.code_ms.p50," ms",2)],["p95 code time",num(r.code_ms.p95," ms",2)],
    ["LLM calls since startup",num(r.llm_calls_total)],["Tokens in / out",`${num(r.tokens_in)} / ${num(r.tokens_out)}`],
    ["Estimated cost",r.est_cost_usd==null?"Price not configured":num(r.est_cost_usd," USD",6)],["Peak memory",num(r.peak_memory_mb," MB")],
    ["DB size",num(r.db_size_mb," MB",2)],["Uptime",num(r.uptime_s," s")],["CPU time",num(r.cpu_s," s",2)],["Threads",num(r.threads)],
    ["Analytics cache hits",num(counters["cache_hit:analytics"])],["Policy cache hits",num(counters["cache_hit:policy"])]])+
    `<p class="caption">Refreshes every 10 seconds while this view is visible.</p>`)+
    card("HTTP latency and errors by route",table(["Route","Requests","p50 (ms)","p95 (ms)","4xx","5xx"],Object.entries(r.http).map(([path,h])=>[path,h.count,num(h.p50_ms,"",2),num(h.p95_ms,"",2),h.errors_4xx,h.errors_5xx])))+
    card("Stage timings and counters",`<details data-keep="stages"><summary>p95 latency by stage</summary>${stageBars(r.stage_p95_ms)||'<p class="subtle">No recorded stages yet.</p>'}</details><details data-keep="counters"><summary>Event counters</summary>${table(["Event","Count"],Object.entries(counters))}</details><details data-keep="metrics"><summary>Raw metrics</summary>${raw(r)}</details>`);
}
// Present a recorded load-test run, guarding each optional level and percentile.
// The tables retain exact values while charts compare levels with matching units.
function loadRun(run) {
  const levels = Array.isArray(run?.levels) ? run.levels.filter(level=>level && typeof level === "object") : [];
  const labels = levels.map(l=>num(l.concurrency));
  const field = (name,key,sub) => ({name,values:levels.map(l=>sub?l[key]?.[sub]:l[key])});
  const plot = (title,series,unit) => chart(title,labels,series,"concurrency",unit,true);
  const metrics = [
    ["Concurrency",l=>l.concurrency],["Requests",l=>l.requests],["OK",l=>l.ok],["Errors",l=>l.errors],["HTTP 429",l=>l.http_429],
    ["Timeouts",l=>l.timeouts],["Wall (s)",l=>l.wall_s],["RPS",l=>l.rps],["p50 (ms)",l=>l.latency_ms?.p50],
    ["p95 (ms)",l=>l.latency_ms?.p95],["p99 (ms)",l=>l.latency_ms?.p99],["Code p95 (ms)",l=>l.code_ms?.p95],
    ["Model p95 (ms)",l=>l.llm_ms?.p95],["LLM calls",l=>l.llm_calls],["Tokens in",l=>l.tokens_in],["Tokens out",l=>l.tokens_out],["SLO",l=>typeof l.pass === "boolean" ? (l.pass ? "Pass" : "Breach") : "—"],
  ];
  return card(run?.label || "Load run",`<p class="subtle">${esc(run?.mode)} mode · ${esc(run?.model)} · ${esc(run?.db)} · ${num(run?.questions)} questions</p>`+
    stats([["Knee",num(run?.knee_concurrency)],["Max RPS within SLO",num(run?.max_rps_within_slo)],["Max concurrency within SLO",num(run?.max_concurrency_within_slo)]])+
    table(metrics.map(([label])=>label),levels.map(l=>metrics.map(([label,read])=>label === "SLO" ? read(l) : num(read(l),"",2))))+
    (levels.length ? '<div class="plot-grid">'+
      plot("Throughput",[field("Requests per second","rps")],"req/s")+
      plot("Request latency",["p50","p95","p99"].map(p=>field(p,"latency_ms",p)),"ms")+
      plot("Code and model time",[field("Code p95","code_ms","p95"),field("Model p95","llm_ms","p95")],"ms")+
      plot("Request failures",[field("Errors","errors"),field("HTTP 429","http_429"),field("Timeouts","timeouts")],"requests")+
      plot("Model calls",[field("LLM calls","llm_calls")],"calls")+
      plot("Token usage",[field("Input","tokens_in"),field("Output","tokens_out")],"tokens")+"</div>" : ""));
}
// Read the saved report without running a benchmark or generating traffic.
// A 404 is a valid state before the first load run.
async function loadTests() {
  try {
    const r = await api("/perf/load-report");
    if (!Array.isArray(r?.runs) || !r.runs.length) return message("No recorded runs","The load report contains no runs.");
    return `<p class="subtle small">Recorded ${esc(r.generated_at)}</p>` + r.runs.map(loadRun).join("");
  } catch(error) {
    if (error.status===404) return message("No load report yet","Saved runs will appear here after the first load test.");
    throw error;
  }
}

// Render fresh metrics in place while keeping expanded panels and the audit input intact.
// Pause background polling when the tab is hidden and discard responses after navigation.
async function refreshOps(epoch) {
  try {
    const metrics = await api("/metrics");
    if (epoch !== state.epoch) return;
    const open = [...$("#view").querySelectorAll("details[data-keep][open]")].map(d=>d.dataset.keep);
    const focused = document.activeElement;
    const focusedPanel = focused?.tagName==="SUMMARY" && focused.closest("[data-keep]")?.dataset.keep;
    $("#ops-server").innerHTML = opsMetrics(metrics);
    if (!$("#audit-file")) $("#ops-browser").innerHTML = browserPanel();
    else {
      // Keep the audit file picker mounted while refreshing the live numeric sections.
      const fresh = document.createElement("div");
      fresh.innerHTML = browserPanel();
      $("#budgets").innerHTML = fresh.querySelector("#budgets").innerHTML;
      const timing = $("#ops-browser .grid");
      timing.innerHTML = fresh.querySelector(".grid").innerHTML;
      const endpoint = $("#ops-browser [data-keep=endpoint]");
      endpoint.innerHTML = fresh.querySelector("[data-keep=endpoint]").innerHTML;
      if (perf.audit_source) $("#audit-status").textContent = perf.audit_source;
    }
    for (const key of open) $("#view").querySelector(`[data-keep="${key}"]`)?.setAttribute("open","");
    if (focusedPanel && !focused.isConnected) $("#view").querySelector(`[data-keep="${focusedPanel}"] summary`)?.focus({preventScroll:true});
  } catch (error) {
    if (epoch === state.epoch) $("#ops-server").innerHTML = message("Metrics unavailable",error.message,true);
  } finally {
    if (epoch === state.epoch && !document.hidden) state.timer = setTimeout(()=>refreshOps(epoch),10000);
  }
}
// Activate only views in the current role, with a generation counter for in-flight reads.
// Navigating away stops ops polling and prevents a slow response replacing the new view.
async function showView(key, moveFocus = true, record = true) {
  if (!roles[state.role]?.[1].includes(key)) return;
  if (record) recordPage({page:"view", view:key}, key !== state.view);
  clearTimeout(state.timer);
  const epoch = ++state.epoch;
  state.view = key;
  closeDrawer();
  $("#account").open = false;
  $("#nav-items").innerHTML = roles[state.role][1].map(k=>`<button class="nav-button" data-view="${k}" ${k===key?'aria-current="page"':""}>${icon(views[k][1])}${esc(views[k][0])}</button>`).join("");
  const [title,,intro] = views[key];
  $("#view-role").textContent = state.role === "member" ? "Member services" : roles[state.role][0];
  $("#view-title").textContent = title;
  $("#crumb-view").textContent = title;
  $("#view-intro").textContent = intro;
  document.title = title+" · GRI Resort Intelligence";
  if (moveFocus) $("#view-title").focus({preventScroll:true});
  const view = $("#view");
  if (key==="concierge") { view.innerHTML = concierge(); return; }
  if (key==="ops") {
    view.innerHTML = '<div id="ops-server" class="stack">'+loading("Loading operations…")+'</div><div id="ops-browser">'+browserPanel()+'</div>';
    auditRequest ??= recordedAudit();
    await auditRequest;
    if (epoch !== state.epoch) return;
    await refreshOps(epoch);
    return;
  }
  view.innerHTML = loading(`Loading ${title.toLowerCase()}…`);
  try {
    const content = await ({tokens, fraud, forecast, load:loadTests}[key])();
    if (epoch===state.epoch) view.innerHTML = content;
  } catch (error) { if (epoch===state.epoch) view.innerHTML = message(`${title} unavailable`,error.message,true); }
}
// Switch between member IDs and employee roles using the same sized sign-in form.
// Only the active input participates in native browser validation.
function entryFields() {
  const member = $("#entry-form").elements.path.value === "member";
  $("#member-field").hidden = !member;
  $("#entry-member").disabled = !member;
  $("#employee-field").hidden = member;
  $("#enter-label").textContent = member?"Open concierge":"Open workspace";
  $("#role-hint").textContent = roles[$("#employee-role").value][1].map(key=>views[key][0]).join(" · ");
}
// Open the first permitted view and read the backend snapshot and mode once per sign-in.
// An unavailable health check leaves the main views free to show their own error states.
async function signIn() {
  const member = $("#entry-form").elements.path.value === "member";
  if (state.role) clearSession();
  state.role = member?"member":$("#employee-role").value;
  state.member = member?$("#entry-member").value:"M-0001";
  state.day = "2026-11-30";
  $("#sign-in").close();
  showWorkspace();
  $("#account-label").textContent = member ? state.member : roles[state.role][0];
  const session = state.conversations;
  showView(roles[state.role][1][0]);
  try {
    const health = await api("/health");
    if (state.conversations !== session) return;
    state.health = health;
    const day = new Date(health.as_of+"T00:00:00Z");
    day.setUTCDate(day.getUTCDate()-1);
    if (state.day==="2026-11-30") state.day = day.toISOString().slice(0,10);
    $("#system-state").textContent = `Snapshot · ${health.as_of}${health.db_exists ? "" : " · Records unavailable"}`;
  } catch (error) { if (state.conversations===session) $("#system-state").textContent = "Snapshot date unavailable"; }
}
// Clear the current identity and in-memory member conversations on sign-out.
// Also used when an employee signs into a member account from the public FAQ.
function clearSession() {
  ++state.epoch;
  clearTimeout(state.timer);
  Object.assign(state,{role:"",member:"",view:"",health:null,resort:"",day:"",conversations:new Map()});
  $("#view").replaceChildren();
  $("#system-state").textContent = "";
}
// End the session and return focus to sign-in.
// The public landing page replaces the signed-in history entry.
function signOut() {
  clearSession();
  showLanding();
  try { history.replaceState({page:"home", depth:0}, "", location.pathname + location.search); } catch { /* sandboxed preview */ }
  $("#open-signin").focus({preventScroll:true});
}
// Show the signed-in workspace: hide the public collection and reveal the account menu.
// Shared by sign-in, the "Your workspace" button and browser forward navigation.
function showWorkspace() {
  document.querySelectorAll("dialog[open]").forEach(dialog => dialog.close());
  $("#faq").hidden = true;
  $("#landing").hidden = true;
  $("#public-nav").hidden = true;
  $("#mobile-nav").hidden = true;
  $("#open-signin").hidden = true;
  $("#account").hidden = false;
  $("#workspace").hidden = false;
  const source = $(".cover-image").currentSrc.match(/napali-(768|1280|2400)\.webp$/)?.[1] || "1280";
  $("#workspace").style.setProperty("--workspace-photo",`url("./assets/napali-${source}.webp")`);
  window.scrollTo(0,0);
}
// Show the public home page; a signed-in visitor keeps the session and gets a "Your workspace" button.
// Used by sign-out, the Back button, the Home breadcrumb, the logo and browser back navigation.
function showLanding() {
  ++state.epoch;
  clearTimeout(state.timer);
  document.querySelectorAll("dialog[open]").forEach(dialog => dialog.close());
  $("#workspace").hidden = true;
  $("#faq").hidden = true;
  $("#public-nav [data-faq]").removeAttribute("aria-current");
  closeDrawer();
  $("#account").open = false;
  $("#account").hidden = !state.role;
  $("#landing").hidden = false;
  $("#public-nav").hidden = false;
  $("#mobile-nav").hidden = false;
  $("#open-signin").hidden = false;
  $("#open-signin-label").textContent = state.role ? "Your workspace" : "Sign in";
  document.title = "Global Resorts International · The Collection";
  window.scrollTo(0,0);
}
// Push or replace one browser-history entry; depth counts in-app steps so Back knows whether a previous page exists.
// Example: home (depth 0) -> concierge (1) -> token health (2); Back from token health returns to concierge.
function recordPage(entry, push) {
  const depth = (history.state?.depth ?? 0) + (push ? 1 : 0);
  let url = location.pathname + location.search;
  if (entry.page === "view") url += `#/${entry.view}`;
  if (entry.page === "faq") url += "#/faq";
  if (entry.section) url += entry.section;
  try { history[push ? "pushState" : "replaceState"]({...entry, depth}, "", url); } catch { /* history can be unavailable in sandboxed previews */ }
}
// Filter the two local dimensions together and announce the result count.
// Hidden questions retain their native expanded state and feedback when a filter clears.
function filterFaq() {
  const query = $("#faq-search").value.trim().toLowerCase();
  const topic = $("#faq-topics [aria-pressed=true]").textContent;
  let count = 0;
  for (const group of $("#faq-answers").children) {
    const name = group.querySelector("h2").textContent;
    const inTopic = topic === "All topics" || topic === name;
    let matches = 0;
    for (const row of group.querySelectorAll("details")) {
      const words = name + " " + row.querySelector("summary").textContent + " " + row.querySelector("p").textContent;
      row.hidden = !inTopic || !words.toLowerCase().includes(query);
      if (!row.hidden) matches++;
    }
    group.hidden = !matches;
    count += matches;
  }
  $("#faq-status").textContent = count ? count + (count === 1 ? " question" : " questions") : "No matching questions. Try another search or topic.";
}
// Mount the public questions once and restore the FAQ when navigating history.
// The signed-in session remains available to the concierge action.
function showFaq(record = true) {
  const alreadyOpen = !$("#faq").hidden;
  showLanding();
  $("#landing").hidden = true;
  $("#faq").hidden = false;
  $("#public-nav [data-faq]").setAttribute("aria-current", "page");
  const photo = $(".cover-image").currentSrc;
  if (photo) $(".faq-header").style.setProperty("--faq-photo", `url("${photo}")`);
  if (!$("#faq-answers").childElementCount) {
    const content = $("#faq-answers");
    // Parse only the static FAQ markup shipped in this document, once on first visit.
    content.innerHTML = $("#faq-content").textContent;
    for (const row of content.querySelectorAll("details")) {
      row.append($("#faq-feedback").content.cloneNode(true));
    }
    filterFaq();
  }
  document.title = "Frequently asked questions · Global Resorts International";
  if (record && !alreadyOpen) recordPage({page:"faq"}, true);
  $("#faq-title").focus({preventScroll:true});
}
// Go to the home page and record it, so browser Back returns to the view the visitor left.
function goHome() {
  showLanding();
  recordPage({page:"home"}, true);
  $("#main").focus({preventScroll:true});
}
// The workspace Back button: previous in-app page when one exists, otherwise the home page.
function goBack() {
  if ((history.state?.depth ?? 0) > 0) history.back();
  else goHome();
}
// Browser back/forward: restore the recorded view for a signed-in visitor, otherwise show home.
window.addEventListener("popstate", event => {
  const entry = event.state || {page:"home"};
  if (entry.page === "faq" || location.hash === "#/faq") {
    showFaq(false);
  } else if (entry.page === "view" && roles[state.role]?.[1].includes(entry.view)) {
    showWorkspace();
    showView(entry.view, true, false);
  } else {
    showLanding();
    if (entry.section) document.getElementById(entry.section.slice(1))?.scrollIntoView();
  }
});

$("#faq-search").addEventListener("input", filterFaq);
$("#faq-topics").addEventListener("click", event => {
  const chip = event.target.closest("button");
  if (!chip) return;
  $("#faq-topics [aria-pressed=true]").setAttribute("aria-pressed", "false");
  chip.setAttribute("aria-pressed", "true");
  filterFaq();
});
$("#faq-answers").addEventListener("click", event => {
  const group = event.target.closest(".faq-feedback");
  if (!group || !event.target.closest("button")) return;
  for (const choice of group.querySelectorAll("button, span:first-child")) choice.hidden = true;
  const thanks = group.querySelector(".faq-thanks");
  thanks.textContent = "Thank you for your feedback.";
  thanks.focus({preventScroll:true});
});
$("#entry-form").addEventListener("change",entryFields);
document.addEventListener("submit", event => {
  event.preventDefault();
  const id = event.target.id;
  if (id==="entry-form") signIn();
  if (id==="chat-form") ask($("#question").value);
  if (id==="member-switch") {
    state.member = $("#acting-id").value;
    showView("concierge");
  }
  if (id==="day-form") {
    state.day = $("#alert-day").value;
    showView("fraud");
  }
});
document.addEventListener("click",event=>{
  const button = event.target.closest("button");
  if (!button) return;
  if (button.id==="sign-out") signOut();
  if (button.id==="menu") {
    openDrawer();
  }
  if (button.dataset.view) showView(button.dataset.view);
  if (button.hasAttribute("data-retry")) showView(state.view);
  if (button.dataset.question!==undefined) ask(questions[Number(button.dataset.question)]);
});
document.addEventListener("change",event=>{
  if (event.target.id==="resort") {
    state.resort = event.target.value;
    showView("forecast",false);
  }
  if (event.target.id==="audit-file") importAudit(event.target.files[0]);
});
document.addEventListener("toggle",event=>{
  if (event.target.id==="anomaly") anomalyReport(event.target);
},true);
document.addEventListener("visibilitychange",()=>{
  if (state.view!=="ops" || $("#workspace").hidden) return;
  clearTimeout(state.timer);
  if (!document.hidden) refreshOps(++state.epoch);
});

const scheme = matchMedia("(prefers-color-scheme: dark)");
// Follow the operating system until a reader explicitly chooses an appearance.
// Both storage operations tolerate restrictive privacy settings.
function updateTheme(change = false) {
  let active = document.documentElement.dataset.theme || (scheme.matches ? "dark" : "light");
  if (change) {
    active = active === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = active;
    try { localStorage.setItem("gri-theme", active); } catch { /* Keep the choice for this visit. */ }
  }
  const toggle = $("#theme-toggle");
  toggle.dataset.active = active;
  toggle.setAttribute("aria-label", "Switch to "+(active === "dark" ? "light" : "dark")+" mode");
}

// Toggle the small-screen workspace drawer and return focus when it closes.
// The navigation remains a persistent sidebar on larger screens.
function closeDrawer(restore = false) {
  $(".workspace-nav").classList.remove("open");
  $(".drawer-shade").hidden = true;
  $("#menu").setAttribute("aria-expanded","false");
  if (restore) $("#menu").focus();
}
// Give mobile keyboard users immediate access to the selected view.
// Tab containment and Escape apply only while the drawer is displayed.
function openDrawer() {
  $(".workspace-nav").classList.add("open");
  $(".drawer-shade").hidden = false;
  $("#menu").setAttribute("aria-expanded","true");
  $("#nav-items [aria-current]")?.focus();
}

let directory = null;
// Keep the live resort directory in memory for region lists and collection totals.
// An unavailable directory leaves the collection photography and concierge access usable.
async function loadDirectory() {
  try {
    const rows = await api("/forecast/resorts");
    if (!Array.isArray(rows)) throw new Error("Invalid resort directory");
    directory = rows.filter(r=>r && typeof r.region === "string" && typeof r.name === "string");
    const counts = new Map();
    for (const resort of directory) counts.set(resort.region,(counts.get(resort.region) || 0)+1);
    $("#resort-total").textContent = num(directory.length);
    $("#region-total").textContent = num(counts.size);
    $("#room-total").textContent = directory.every(r=>Number.isFinite(r.units)) ? num(directory.reduce((n,r)=>n+r.units,0)) : "—";
    document.querySelectorAll("[data-count]").forEach(item=>{
      const count = counts.get(item.dataset.count) || 0;
      item.textContent = num(count)+" "+(count === 1 ? "resort" : "resorts");
    });
    if ($("#region-detail").open) renderRegion($("#region-title").textContent);
  } catch {
    $("#resort-total").closest("section").setAttribute("aria-label","Collection totals unavailable");
  }
}
// Display the directory entries for one selected region.
// Every property label is escaped before rendering into the modal.
function renderRegion(region) {
  $("#region-title").textContent = region;
  const resorts = directory?.filter(r=>r.region === region) || [];
  $("#region-resorts").innerHTML = resorts.length ? `<ul class="resort-list">${resorts.map(r=>`<li>${icon("pin")}${esc(r.name)}</li>`).join("")}</ul>` :
    `<p class="subtle">${directory ? "No properties currently listed in this region." : "The resort directory is currently unavailable."}</p>`;
}

let tipAnchor = null, pinnedTip = false, tipTimer = 0;
// Dismiss the shared popover and clear its link to the current control.
// Chart points and definition buttons share both pointer and keyboard behaviour.
function closeTip() {
  clearTimeout(tipTimer);
  tipAnchor?.removeAttribute("aria-describedby");
  tipAnchor = null;
  pinnedTip = false;
  $("#definition-popover").hidden = true;
}
// Anchor the explanation beside the focused control, clamped to the visible viewport.
// Reading text from the definitions map keeps every view consistent.
function showTip(anchor) {
  if (!anchor) return;
  clearTimeout(tipTimer);
  if (anchor !== tipAnchor) closeTip();
  tipAnchor = anchor;
  const tip = $("#definition-popover"), label = anchor.dataset.info;
  tip.innerHTML = label ? `<strong>${esc(label)}</strong>${esc(definitions.get(label))}` : esc(anchor.dataset.tip);
  anchor.setAttribute("aria-describedby",tip.id);
  tip.hidden = false;
  const rect = anchor.getBoundingClientRect(), box = tip.getBoundingClientRect();
  const top = rect.bottom + box.height + 12 < window.innerHeight ? rect.bottom + 5 : rect.top - box.height - 5;
  const left = Math.max(10,Math.min(window.innerWidth-box.width-10,rect.left));
  tip.style.left = left+"px";
  tip.style.top = Math.max(8,Math.min(window.innerHeight-box.height-8,top))+"px";
}
// Allow moving the pointer from the control into the popover to finish reading.
// A click pins the text until another target is chosen or Escape is pressed.
function deferTipClose() {
  if (!pinnedTip) tipTimer = setTimeout(closeTip,180);
}

document.addEventListener("pointerover",event=>{
  if (event.pointerType === "touch") return;
  if (event.target.closest("#definition-popover")) { clearTimeout(tipTimer); return; }
  const anchor = event.target.closest("[data-info],[data-tip]");
  if (anchor && (!pinnedTip || anchor === tipAnchor)) showTip(anchor);
});
document.addEventListener("pointerout",event=>{
  if (event.target.closest("[data-info],[data-tip],#definition-popover")) deferTipClose();
});
document.addEventListener("focusin",event=>{
  const anchor = event.target.closest("[data-info],[data-tip]");
  if (anchor) showTip(anchor);
  else closeTip();
});
document.addEventListener("focusout",event=>{
  if (event.target === tipAnchor && !pinnedTip) deferTipClose();
});
document.addEventListener("click",event=>{
  const target = event.target, trigger = target.closest("[data-info],[data-tip]");
  if (trigger) {
    if (pinnedTip && trigger === tipAnchor) closeTip();
    else { showTip(trigger); pinnedTip = true; }
    return;
  }
  if (!target.closest("#definition-popover")) closeTip();
  if (!target.closest("#account")) $("#account").open = false;
  if (target.closest("#theme-toggle")) updateTheme(true);
  const faqLink = target.closest("[data-faq]");
  if (faqLink && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
    event.preventDefault();
    showFaq();
  }
  const sectionLink = target.closest("#public-nav a:not([data-faq])");
  if (sectionLink && !$("#faq").hidden) {
    event.preventDefault();
    showLanding();
    recordPage({page:"home", section:sectionLink.hash}, true);
    document.getElementById(sectionLink.hash.slice(1)).scrollIntoView();
  }
  if (target.closest("#back-button,[data-back]")) goBack();
  if (target.closest("#crumb-home,[data-home]") || ((state.role || !$("#faq").hidden) && target.closest(".masthead .brand"))) {
    event.preventDefault();
    goHome();
  }
  if (target.closest("[data-signin]")) {
    if ($("#region-detail").open) $("#region-detail").close();
    const conciergeRequested = !!target.closest("[data-concierge]");
    const allowed = roles[state.role]?.[1];
    if (allowed && (!conciergeRequested || allowed.includes("concierge"))) {
      const key = conciergeRequested ? "concierge" : state.view || allowed[0];
      state.view = "";  // force a new history entry, so Back returns to this home page
      showWorkspace();
      showView(key);
    } else {
      if (conciergeRequested) {
        $("#entry-form").elements.path.value = "member";
        entryFields();
      }
      $("#sign-in").showModal();
    }
  }
  if (target.closest("[data-close]")) target.closest("dialog").close();
  if (target instanceof HTMLDialogElement && target.matches(":modal")) {
    const rect = target.getBoundingClientRect();
    if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) target.close();
  }
  if (target.closest("[data-region]")) {
    renderRegion(target.closest("[data-region]").dataset.region);
    $("#region-detail").showModal();
  }
  const nav = $("#public-nav");
  if (target.closest("#mobile-nav")) $("#mobile-nav").setAttribute("aria-expanded",String(nav.classList.toggle("open")));
  else {
    nav.classList.remove("open");
    $("#mobile-nav").setAttribute("aria-expanded","false");
  }
  if (target.closest("#drawer-close,.drawer-shade")) closeDrawer(true);
});
document.addEventListener("keydown",event=>{
  if (event.key === "Escape") {
    closeTip();
    if ($(".workspace-nav").classList.contains("open")) closeDrawer(true);
    if ($("#account").open) { $("#account").open = false; $("#account summary").focus(); }
    if ($("#public-nav").classList.contains("open")) $("#mobile-nav").click();
  }
  if (event.key === "Tab" && $(".workspace-nav").classList.contains("open")) {
    const controls = [...$(".drawer").querySelectorAll("button,a[href]")];
    if (event.shiftKey && document.activeElement === controls[0]) { event.preventDefault(); controls.at(-1).focus(); }
    if (!event.shiftKey && document.activeElement === controls.at(-1)) { event.preventDefault(); controls[0].focus(); }
  }
  if (event.target.matches(".plot-hit") && ["ArrowLeft","ArrowRight","Home","End"].includes(event.key)) {
    event.preventDefault();
    const points = [...event.target.parentNode.querySelectorAll(".plot-hit")];
    const step = event.key === "ArrowLeft" ? -1 : 1;
    const i = event.key === "Home" ? 0 : event.key === "End" ? points.length-1 :
      Math.max(0,Math.min(points.length-1,points.indexOf(event.target)+step));
    event.target.setAttribute("tabindex","-1");
    points[i].setAttribute("tabindex","0");
    points[i].focus();
  }
});
window.addEventListener("scroll",closeTip,{passive:true});
window.addEventListener("resize",()=>{
  closeTip();
  if (window.innerWidth > 760 && $(".workspace-nav").classList.contains("open")) closeDrawer();
});
scheme.addEventListener("change",()=>updateTheme());
updateTheme();
if (location.hash === "#/faq") {
  recordPage({page:"faq"}, false);
  showFaq(false);
} else recordPage({page:"home"}, false);
if (new URLSearchParams(location.search).get("signin") === "1") $("#open-signin").click();
document.querySelectorAll("[data-term]").forEach(el=>el.insertAdjacentHTML("beforeend",info(el.dataset.term)));
loadDirectory();
