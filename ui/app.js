const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

const form = $("#run-form");
const queryInput = $("#query");
const regionInput = $("#region");
const vendorsInput = $("#vendors");
const runBtn = $("#run-btn");
const tracker = $("#tracker");
const stagesEl = $("#stages");
const trackerLog = $("#tracker-log");
const trackerClock = $("#tracker-clock");
const resultEl = $("#result");
const emptyEl = $("#empty");
const bestEl = $("#best");
const vendorsEl = $("#vendor-cards");
const receiptsEl = $("#receipts");
const monitorStrip = $("#monitor-strip");
const errorsEl = $("#errors");

const STAGE_ORDER = ["search", "fetch", "agent", "browser", "monitor"];
let clockTimer = null;
let startedAt = 0;
let currentSource = null;

const esc = (value) =>
  String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");

const money = (value) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return null;
  const n = Number(value);
  return n % 1 === 0 ? `$${n.toLocaleString("en-US")}` : `$${n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
};

const perLabel = (unit) => {
  const text = (unit || "").toLowerCase();
  if (!text) return "";
  if (text.includes("user") || text.includes("seat")) return "/user/mo";
  if (text.includes("year") || text.includes("annual")) return "/yr";
  if (text.includes("month")) return "/mo";
  return "";
};

const timeLabel = (iso) => {
  try {
    return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  } catch {
    return "";
  }
};

function resetStages() {
  $$("li", stagesEl).forEach((li) => {
    li.dataset.state = "pending";
  });
  trackerLog.textContent = "Warming up…";
}

function startClock() {
  startedAt = performance.now();
  clearInterval(clockTimer);
  trackerClock.textContent = "0.0s";
  clockTimer = setInterval(() => {
    trackerClock.textContent = `${((performance.now() - startedAt) / 1000).toFixed(1)}s`;
  }, 100);
}

function stopClock() {
  clearInterval(clockTimer);
  clockTimer = null;
}

function setStage(name, state, message) {
  const li = $(`li[data-stage="${name}"]`, stagesEl);
  if (li) li.dataset.state = state;
  if (message) trackerLog.textContent = message;
}

function mountResult(data, options = {}) {
  const { sample = false } = options;
  resultEl.classList.remove("hidden");
  emptyEl.classList.add("hidden");

  $("#result-kicker").textContent = sample ? "RECENT COMPARISON · SAMPLE" : data.cached ? "COMPARISON · CACHED" : "COMPARISON · LIVE";
  $("#result-title").textContent = data.query || "Comparison";

  const vendors = data.vendors || [];
  const priced = vendors.filter((v) => v.entry_price !== null && v.entry_price !== undefined);
  const stamp = timeLabel(data.checked_at);
  const bits = [
    `${vendors.length} vendor${vendors.length === 1 ? "" : "s"} compared`,
    `${priced.length} with a structured price`,
    stamp ? `checked at ${stamp}` : null,
  ].filter(Boolean);
  $("#result-meta").textContent = bits.join(" · ");

  renderBest(vendors, data.seats);
  renderVendors(vendors, data.seats);
  renderReceipt(data.screenshot);
  renderMonitor(data.monitor);
  renderErrors(data.errors || []);
}

function renderBest(vendors, seats) {
  seats = Number(seats) || 10;
  const candidates = vendors.filter((v) => v.at_usage !== null && v.at_usage !== undefined);
  const basis = candidates.length ? `at ${seats} users / month` : "lowest entry price";
  const pool = candidates.length ? candidates : vendors.filter((v) => v.entry_price !== null && v.entry_price !== undefined);
  if (!pool.length) {
    bestEl.classList.add("hidden");
    bestEl.innerHTML = "";
    return;
  }
  const winner = pool[0];
  const value = candidates.length ? winner.at_usage : winner.entry_price;
  bestEl.classList.remove("hidden");
  bestEl.innerHTML = `
    <div class="best-left">
      <div class="best-mark">✓</div>
      <div>
        <p class="best-title">${esc(winner.vendor)} is the cheapest ${esc(basis)}</p>
        <p class="best-sub">${esc(winner.entry_plan || "Entry plan")}${winner.entry_unit ? ` · ${esc(winner.entry_unit)}` : ""}</p>
      </div>
    </div>
    <div class="best-price">${money(value) || "—"}<small> ${candidates.length ? `AT ${seats} USERS` : "ENTRY"}</small></div>
  `;
}

function renderVendors(vendors, seats) {
  seats = Number(seats) || 10;
  if (!vendors.length) {
    vendorsEl.innerHTML = `<div class="vendor-card"><p class="note">No official pricing page could be read for this query. Try naming the vendors directly.</p></div>`;
    return;
  }
  vendorsEl.innerHTML = vendors.map((v) => vendorCard(v, seats)).join("");
}

function vendorCard(v, seats) {
  seats = Number(seats) || 10;
  const hasPlans = Array.isArray(v.plans) && v.plans.length > 0;
  const statusClass = hasPlans ? "live" : "partial";
  const statusLabel = hasPlans ? "PRICE FOUND" : "TEXT ONLY";
  const price = money(v.entry_price);
  const per = perLabel(v.entry_unit);
  const plans = (v.plans || []).slice(0, 5).map((plan) => {
    const monthly = money(plan.monthly_usd);
    const unit = perLabel(plan.unit) || (plan.unit ? esc(plan.unit) : "");
    const at = plan.at_usage && plan.at_usage !== plan.monthly_usd ? `<span class="plan-unit">${money(plan.at_usage)} at ${seats} users</span>` : "";
    return `
      <div class="plan-row">
        <div>
          <div class="plan-name">${esc(plan.name)}</div>
          ${plan.notes ? `<p class="plan-notes">${esc(plan.notes)}</p>` : ""}
        </div>
        <div>
          <div class="plan-price">${monthly || "—"}${monthly && unit ? `<span class="plan-unit">${unit}</span>` : ""}</div>
          ${at}
        </div>
      </div>`;
  }).join("");

  const fees = (v.hidden_fees || []).slice(0, 4).map((fee) => `<span class="fee">${esc(fee)}</span>`).join("");
  const signals = (v.signals || []).slice(0, 3).map((s) => `<p class="signal">${esc(s)}</p>`).join("");
  const note = v.source === "heuristic" ? `<p class="note">${esc(v.source_note || "Agent pass skipped; raw page signals shown below.")}</p>` : "";
  const free = v.free_tier ? `<p class="free-tier">Free tier: ${esc(v.free_tier)}</p>` : "";
  const sourceNote = v.source_note && v.source === "agent" ? `<p class="note">${esc(v.source_note)}</p>` : "";

  return `
    <article class="vendor-card">
      <div class="vendor-top">
        <div>
          <h3 class="vendor-name">${esc(v.vendor)}</h3>
          <p class="vendor-domain">${esc(v.domain)}</p>
        </div>
        <span class="status-pill ${statusClass}">${statusLabel}</span>
      </div>
      <div class="vendor-price">${price ? `<span class="cur">$</span>${price.slice(1)}` : "—"}${price && per ? `<span class="per">${per}</span>` : ""}</div>
      <p class="vendor-entry">${v.entry_plan ? `<strong>${esc(v.entry_plan)}</strong>${v.entry_unit ? ` · ${esc(v.entry_unit)}` : ""}` : "No structured entry price"}</p>
      ${hasPlans ? `<div class="plans">${plans}</div>` : ""}
      ${fees ? `<div class="fees">${fees}</div>` : ""}
      ${free}
      ${signals ? `<details class="signals"><summary>PRICE SIGNALS FROM PAGE</summary>${signals}</details>` : ""}
      ${note}
      ${sourceNote}
      <div class="vendor-foot">
        <a class="source-link" href="${esc(v.url)}" target="_blank" rel="noreferrer">Official source ↗</a>
        <span class="checked">CHECKED ${esc(timeLabel(v.checked_at))}</span>
      </div>
    </article>`;
}

function renderReceipt(src) {
  if (!src) {
    receiptsEl.classList.add("hidden");
    return;
  }
  receiptsEl.classList.remove("hidden");
  $("#receipt-img").src = src;
  $("#receipt-link").href = src;
}

function renderMonitor(monitor) {
  if (!monitor || monitor.error) {
    monitorStrip.classList.add("hidden");
    return;
  }
  monitorStrip.classList.remove("hidden");
  const short = String(monitor.id || "").slice(0, 8);
  $("#monitor-detail").textContent = `Watching ${monitor.domain} daily · monitor ${short}… · next check 09:00 UTC`;
}

function renderErrors(errors) {
  if (!errors || !errors.length) {
    errorsEl.classList.add("hidden");
    errorsEl.innerHTML = "";
    return;
  }
  errorsEl.classList.remove("hidden");
  errorsEl.innerHTML = errors.slice(0, 4).map((e) => `<p>${esc(e)}</p>`).join("");
}

function showTracker() {
  tracker.classList.remove("hidden");
  resultEl.classList.add("hidden");
  emptyEl.classList.add("hidden");
  resetStages();
  startClock();
}

function finishRun() {
  stopClock();
  runBtn.disabled = false;
  runBtn.querySelector(".btn-label").textContent = "Get proof";
}

function runComparison(query, region, vendors) {
  if (currentSource) currentSource.close();
  showTracker();
  runBtn.disabled = true;
  runBtn.querySelector(".btn-label").textContent = "Working…";

  const params = new URLSearchParams({ q: query, region, vendors });
  const source = new EventSource(`/api/run?${params.toString()}`);
  currentSource = source;

  source.onmessage = (event) => {
    let data;
    try {
      data = JSON.parse(event.data);
    } catch {
      return;
    }
    if (data.type === "stage") {
      const state = data.status === "warning" ? "warning" : data.status === "running" ? "running" : "done";
      setStage(data.stage, state, data.message || "");
      if (data.stage === "search" && data.pages) {
        trackerLog.textContent = data.message || "";
      }
    } else if (data.type === "log") {
      trackerLog.textContent = data.message || "";
    } else if (data.type === "error") {
      stopClock();
      trackerLog.textContent = data.message || "The run failed.";
      finishRun();
      currentSource = null;
      source.close();
    } else if (data.type === "done") {
      STAGE_ORDER.forEach((stage) => {
        const li = $(`li[data-stage="${stage}"]`, stagesEl);
        if (li && li.dataset.state === "pending") li.dataset.state = "done";
      });
      trackerLog.textContent = "Proof ready.";
      stopClock();
      mountResult(data.result);
      finishRun();
      currentSource = null;
      source.close();
      resultEl.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  };

  source.onerror = () => {
    // EventSource reports a normal stream close as an error; only surface it
    // when the run never produced a result.
    if (currentSource !== source) return;
    stopClock();
    trackerLog.textContent = "Connection lost. The run may still finish on the server — try again.";
    finishRun();
    source.close();
    currentSource = null;
  };
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  const query = queryInput.value.trim();
  if (!query) return;
  runComparison(query, regionInput.value, vendorsInput.value.trim());
});

$$(".chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    queryInput.value = chip.dataset.q || "";
    vendorsInput.value = chip.dataset.v || "";
    form.requestSubmit();
  });
});

$("#again-btn").addEventListener("click", () => {
  resultEl.classList.add("hidden");
  emptyEl.classList.remove("hidden");
  window.scrollTo({ top: 0, behavior: "smooth" });
  queryInput.focus();
});

async function loadSample() {
  try {
    const res = await fetch("/api/sample");
    if (!res.ok) return;
    const data = await res.json();
    if (data && data.query && data.vendors) {
      mountResult(data, { sample: true });
    }
  } catch {
    // no sample yet
  }
}

async function checkHealth() {
  const el = $("#health");
  try {
    const res = await fetch("/api/health");
    const data = await res.json();
    if (data.ok && data.has_key) {
      el.textContent = "API CONNECTED";
      el.className = "health ok";
    } else {
      el.textContent = "API KEY MISSING";
      el.className = "health bad";
    }
  } catch {
    el.textContent = "API OFFLINE";
    el.className = "health bad";
  }
}

resetStages();
checkHealth();
loadSample();
