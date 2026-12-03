const ids = {
  cost: document.querySelector("#cost"),
  costNote: document.querySelector("#costNote"),
  totalTokens: document.querySelector("#totalTokens"),
  requests: document.querySelector("#requests"),
  chats: document.querySelector("#chats"),
  replies: document.querySelector("#replies"),
  bots: document.querySelector("#bots"),
  toolCalls: document.querySelector("#toolCalls"),
  toolsUsed: document.querySelector("#toolsUsed"),
  scheduledRuns: document.querySelector("#scheduledRuns"),
  activityTiles: document.querySelectorAll("#highlights article[data-help]"),
  dailyChart: document.querySelector("#dailyChart"),
  seriesTitle: document.querySelector("#seriesTitle"),
  dailyRange: document.querySelector("#dailyRange"),
  modelsChart: document.querySelector("#modelsChart"),
  projectsChart: document.querySelector("#projectsChart"),
  providersChart: document.querySelector("#providersChart"),
  window: document.querySelector("#window"),
  host: document.querySelector("#host"),
  refresh: document.querySelector("#refresh"),
  costHelp: document.querySelector("#costHelp"),
  costDialog: document.querySelector("#costDialog"),
  costClose: document.querySelector("#costClose"),
  pricingMeta: document.querySelector("#pricingMeta"),
  rateRows: document.querySelector("#rateTable tbody"),
  unpricedNote: document.querySelector("#unpricedNote"),
  longPromptThreshold: document.querySelector("#longPromptThreshold"),
  usMultiplier: document.querySelector("#usMultiplier"),
  webSearchFee: document.querySelector("#webSearchFee"),
};

const fmt = new Intl.NumberFormat();
// Windows ("Today", "7 days") and chart buckets are computed in this timezone on the server.
const TIME_ZONE = (() => {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    return "";
  }
})();
const usd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });

// Whole numbers with separators up to 999,999,999; from one billion, "1.23B".
// Visible values use this so a card or row never grows wider than its box.
function count(value) {
  const n = Math.round(Number(value) || 0);
  if (Math.abs(n) < 1e9) return fmt.format(n);
  const billions = n / 1e9;
  const digits = Math.abs(billions) >= 100 ? 0 : Math.abs(billions) >= 10 ? 1 : 2;
  return `${billions.toFixed(digits)}B`;
}

function money(value) {
  return value == null ? "—" : usd.format(value);
}

// The time window and machine are button groups, not <select> elements: a native
// dropdown is drawn by the browser outside the page and closes immediately in some
// embedded browsers (for example editor previews). Choices are remembered per browser.
const WINDOWS = [...ids.window.querySelectorAll("button[data-value]")].map((button) => button.dataset.value);
const state = {
  window: readPref("window", "7d", (value) => WINDOWS.includes(value)),
  host: readPref("host", "", () => true),
};

function readPref(key, fallback, valid) {
  try {
    const value = localStorage.getItem(`tokentracker.${key}`);
    return value !== null && valid(value) ? value : fallback;
  } catch {
    return fallback;
  }
}

function savePref(key, value) {
  try {
    localStorage.setItem(`tokentracker.${key}`, value);
  } catch {
    // Storage can be unavailable (private window, blocked site data); the choice just isn't remembered.
  }
}

function markPressed(group, value) {
  group.querySelectorAll("button[data-value]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.value === value));
  });
}

function onGroupClick(group, key) {
  group.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-value]");
    if (!button || button.dataset.value === state[key]) return;
    state[key] = button.dataset.value;
    savePref(key, state[key]);
    markPressed(group, state[key]);
    load().catch(showError);
  });
}

async function get(path) {
  const params = new URLSearchParams();
  if (state.window) params.set("window", state.window);
  if (state.host) params.set("host", state.host);
  if (TIME_ZONE) params.set("tz", TIME_ZONE);
  const query = params.toString();
  const response = await fetch(`/api/${path}${query ? `?${query}` : ""}`);
  if (!response.ok) throw new Error(`Failed to load ${path}`);
  return response.json();
}

async function loadHosts() {
  const response = await fetch("/api/hosts");
  if (!response.ok) return;
  const hosts = (await response.json()).map((row) => row.host).filter(Boolean).sort();
  if (!hosts.includes(state.host) && state.host !== "") {
    state.host = "";
    savePref("host", "");
  }
  const signature = hosts.join("\n");
  if (ids.host.dataset.hosts !== signature) {
    // Rebuild only when the set of machines changes, so the controls stay still.
    ids.host.dataset.hosts = signature;
    ids.host.innerHTML = ["", ...hosts]
      .map((host) => `<button type="button" data-value="${escapeHtml(host)}">${host ? escapeHtml(host) : "All machines"}</button>`)
      .join("");
  }
  markPressed(ids.host, state.host);
  ids.host.hidden = hosts.length < 2;
}

let loadSequence = 0;

async function load() {
  // Quick clicks start overlapping loads; only the newest one may render, so a
  // slow earlier response can never overwrite the window that is now selected.
  const sequence = ++loadSequence;
  await loadHosts();
  const [stats, highlights, series, models, projects, providers] = await Promise.all([
    get("stats"),
    get("highlights"),
    get("series"),
    get("models"),
    get("projects"),
    get("providers"),
  ]);
  if (sequence !== loadSequence) return;
  renderStats(stats);
  renderHighlights(highlights);
  renderSeries(series);
  renderBars(ids.modelsChart, models, "model");
  renderBars(ids.projectsChart, projects, "project");
  renderBars(ids.providersChart, providers, "provider");
}

function renderStats(stats) {
  ids.cost.textContent = money(stats.cost_usd || 0);
  const requests = stats.requests || 0;
  const priced = stats.priced_requests || 0;
  ids.costNote.textContent = requests
    ? priced === requests
      ? "every request priced"
      : `${fmt.format(requests - priced)} of ${fmt.format(requests)} requests unpriced (local models)`
    : "";
  ids.totalTokens.textContent = count(stats.total_tokens);
  ids.totalTokens.title = `${fmt.format(stats.total_tokens || 0)} tokens`;
  ids.requests.textContent = count(stats.requests);
}

function renderHighlights(highlights) {
  ids.chats.textContent = count(highlights.chats);
  ids.replies.textContent = count(highlights.replies);
  ids.bots.innerHTML = `${count(highlights.bots_used)} <small>of ${count(highlights.bots_total)}</small>`;
  ids.toolCalls.textContent = count(highlights.tool_calls);
  ids.toolsUsed.textContent = count(highlights.tools_used);
  ids.scheduledRuns.textContent = count(highlights.scheduled_runs);
  // Replies, tool calls and scheduled runs exist only from the oldest transcript that
  // was still on disk when activity collection started, so each tile says from when.
  const since = Object.entries(highlights.activity_since || {})
    .map(([provider, start]) => `${provider} since ${new Date(start).toLocaleDateString()}`)
    .join(", ");
  ids.activityTiles.forEach((tile) => {
    tile.title = `${tile.dataset.help} ${since ? `Counted for ${since}.` : "No activity is recorded yet."}`;
  });
}

const UNIT_LABEL = { hour: "Hour", day: "Day", week: "Week", month: "Month" };
const MAX_AXIS_LABELS = 12;

function periodLabel(period, unit) {
  const text = String(period);
  if (unit === "hour") return text.slice(11, 16);
  if (unit === "month") return text.slice(0, 7);
  return text.slice(5, 10);
}

function periodTitle(period, unit) {
  const text = String(period);
  if (unit === "hour") return `${text.slice(0, 10)} ${text.slice(11, 16)}`;
  if (unit === "week") return `week of ${text.slice(0, 10)}`;
  if (unit === "month") return text.slice(0, 7);
  return text.slice(0, 10);
}

function renderSeries(series) {
  const unit = series.unit || "day";
  const rows = series.rows || [];
  ids.seriesTitle.textContent = `Tokens / ${UNIT_LABEL[unit] || "Day"}`;
  ids.dailyChart.innerHTML = "";
  if (!rows.length) {
    ids.dailyChart.innerHTML = '<div class="empty">No usage events found yet</div>';
    ids.dailyRange.textContent = "";
    return;
  }
  const max = Math.max(...rows.map((row) => row.total_tokens || 0), 1);
  const unitName = (UNIT_LABEL[unit] || "Day").toLowerCase();
  ids.dailyRange.textContent = `${rows.length} ${unitName}${rows.length === 1 ? "" : "s"}`;
  // Label at most MAX_AXIS_LABELS bars so labels never collide, whatever the bar count.
  const step = Math.max(1, Math.ceil(rows.length / MAX_AXIS_LABELS));
  rows.forEach((row, index) => {
    const bar = document.createElement("div");
    const tokens = row.total_tokens || 0;
    bar.className = tokens ? "bar" : "bar zero";
    bar.style.height = tokens ? `${Math.max(2, (tokens / max) * 100)}%` : "2px";
    bar.title = `${periodTitle(row.period, unit)}: ${fmt.format(row.total_tokens || 0)} tokens, ${money(row.cost_usd)}, ${fmt.format(row.requests || 0)} requests`;
    if (index % step === 0) {
      const label = document.createElement("span");
      label.textContent = periodLabel(row.period, unit);
      bar.appendChild(label);
    }
    ids.dailyChart.appendChild(bar);
  });
}

function renderBars(target, rows, labelKey) {
  target.innerHTML = "";
  if (!rows.length) {
    target.innerHTML = '<div class="empty">No data</div>';
    return;
  }
  const max = Math.max(...rows.map((row) => row.total_tokens || 0), 1);
  rows.slice(0, 8).forEach((row) => {
    const item = document.createElement("div");
    item.className = "row";
    const pct = Math.max(2, ((row.total_tokens || 0) / max) * 100);
    item.innerHTML = `
      <div>
        <div class="label">${escapeHtml(row[labelKey] || "unknown")}</div>
        <div class="track"><div class="fill"></div></div>
      </div>
      <strong title="${fmt.format(row.total_tokens || 0)} tokens">${count(row.total_tokens)}<small>${row.cost_usd == null ? "unpriced" : money(row.cost_usd)}</small></strong>
    `;
    // Set through the DOM: the Content-Security-Policy blocks a style attribute in HTML text.
    item.querySelector(".fill").style.width = `${pct}%`;
    target.appendChild(item);
  });
}

async function openCostHelp() {
  ids.costDialog.showModal();
  try {
    const response = await fetch("/api/pricing");
    if (!response.ok) throw new Error("Failed to load pricing");
    renderPricing(await response.json());
  } catch (error) {
    ids.pricingMeta.textContent = error.message;
  }
}

function renderPricing(info) {
  ids.longPromptThreshold.textContent = fmt.format(info.long_prompt_threshold || 100000);
  ids.usMultiplier.textContent = String(info.us_inference_multiplier || 1.1);
  ids.webSearchFee.textContent = money(info.web_search_usd_per_request || 0.01);
  const override = info.override_active
    ? `Overrides from ${info.override_file} are applied.`
    : `No override file found at ${info.override_file}.`;
  ids.pricingMeta.textContent = `Rates copied from Anthropic's pricing page on ${info.source_date}. ${override} Run "tracker reprice" after changing rates.`;
  const rate = (value) => (value == null ? "—" : `$${Number(value).toLocaleString("en-US", { maximumFractionDigits: 4 })}`);
  ids.rateRows.innerHTML = Object.entries(info.rates || {})
    .map(
      ([model, rates]) => `<tr>
        <td>${escapeHtml(model)}${rates.fast ? ' <span class="tag">fast</span>' : ""}${rates.over_100k ? ' <span class="tag">tiered</span>' : ""}</td>
        <td>${rate(rates.input)}</td><td>${rate(rates.output)}</td><td>${rate(rates.cache_read)}</td>
        <td>${rate(rates.cache_write_5m)}</td><td>${rate(rates.cache_write_1h)}</td>
      </tr>`
    )
    .join("");
  const unpriced = info.unpriced_models || [];
  ids.unpricedNote.textContent = unpriced.length
    ? `Unpriced models in this database: ${unpriced
        .map((row) => `${row.model} (${count(row.total_tokens)} tokens)`)
        .join(", ")}. Add a rate card to the override file to estimate them.`
    : "Every model in this database has a rate card.";
}

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function showError(error) {
  if (!error) return;
  ids.dailyChart.innerHTML = `<div class="empty">${escapeHtml(error.message)}</div>`;
}

markPressed(ids.window, state.window);
onGroupClick(ids.window, "window");
onGroupClick(ids.host, "host");
ids.refresh.addEventListener("click", () => load().catch(showError));
ids.costHelp.addEventListener("click", () => openCostHelp().catch(() => {}));
ids.costClose.addEventListener("click", () => ids.costDialog.close());
ids.costDialog.addEventListener("click", (event) => {
  if (event.target === ids.costDialog) ids.costDialog.close();
});
load().catch(showError);
