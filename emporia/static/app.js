"use strict";

const UNITS = {
  kw:    { label: "Power (kW)",   pick: "Watts", fmt: v => v.toFixed(3) },
  amps:  { label: "Current (A)",  pick: "Amps",  fmt: v => v.toFixed(1) },
  volts: { label: "Voltage (V)",  pick: "Volts", fmt: v => v.toFixed(1) },
  kwh:   { label: "Energy (kWh)", pick: "Energy (kWh)", fmt: v => v.toFixed(3) },
  cost:  { label: "Cost ($)",     pick: "Cost",  fmt: v => "$" + v.toFixed(2) },
};
const RANGE_UNITS = { live: ["kw", "amps", "volts"], other: ["kwh", "cost"] };
const LINE_RANGES = new Set(["live", "min"]);

const ICONS = [
  [/fridge|refrig|freezer/i, "🧊"], [/a\/?c|air|compressor|ahu|hvac|heat ?pump|furnace/i, "❄️"],
  [/ev|car|charger|tesla/i, "🚗"], [/water ?heater/i, "🚿"], [/dryer/i, "🌀"], [/washer|laundry/i, "🧺"],
  [/dish/i, "🍽️"], [/microwave/i, "📟"], [/stove|oven|range|cook/i, "🍳"], [/kitchen/i, "🍳"],
  [/bed/i, "🛏️"], [/office|desk|computer/i, "💻"], [/family|living|tv|media/i, "📺"],
  [/garage/i, "🚪"], [/pool|pump/i, "💧"], [/light/i, "💡"], [/solar/i, "☀️"],
];
const iconFor = name => (ICONS.find(([re]) => re.test(name || "")) || [, "🔌"])[1];

const state = {
  range: "live", offset: 0, unit: "kw", channel: "total", stacked: false,
  meta: null, chart: null, timer: null, busy: false,
};
const lastUnit = { live: "kw", other: "kwh" };
const $ = id => document.getElementById(id);

async function getJSON(url) {
  const r = await fetch(url, { cache: "no-store" });
  if (!r.ok) throw new Error(`${r.status} ${r.statusText} for ${url}`);
  return r.json();
}

function channelName(key) {
  if (key === "total") return "Total Usage";
  const [gid, num] = key.split(":");
  const c = state.meta.channels.find(c => String(c.gid) === gid && c.num === num);
  return c ? (c.mains ? "Total Usage" : c.name) : key;
}

// ---------------------------------------------------------- period labels
function fmt(d, opts) {
  return new Intl.DateTimeFormat(undefined, { timeZone: state.meta.timezone, ...opts }).format(d);
}
function periodLabel(t) {
  if (state.range === "live") {
    if (state.offset === 0) return "Live";
    const ls = new Date(t.start), le = new Date(t.end);
    return `${fmt(ls, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })} – ${fmt(le, { hour: "numeric", minute: "2-digit" })}`;
  }
  const s = new Date(t.start), e = new Date(new Date(t.end).getTime() - 1);
  switch (state.range) {
    case "min": return fmt(s, { weekday: "short", hour: "numeric", minute: "2-digit" });
    case "hr":  return `${fmt(s, { weekday: "short", month: "short", day: "numeric", hour: "numeric" })} – ${fmt(new Date(t.end), { hour: "numeric" })}`;
    case "day": return fmt(s, { weekday: "long", month: "short", day: "numeric", year: "numeric" });
    case "wk":  return `${fmt(s, { month: "short", day: "numeric" })} – ${fmt(e, { month: "short", day: "numeric", year: "numeric" })}`;
    case "mo":  return fmt(s, { month: "long", year: "numeric" });
    case "yr":  return fmt(s, { year: "numeric" });
  }
}

// ------------------------------------------------------------------ table
function rowHTML(icon, name, val, pct, sub = "") {
  return `<span class="icon">${icon}</span><span class="name">${name}${sub ? `<span class="sub">${sub}</span>` : ""}</span>` +
         `<span class="val">${val}</span><span class="pct">${pct}</span>`;
}
const esc = s => String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function renderTable(t) {
  const u = UNITS[t.unit];
  const showPct = !["amps", "volts"].includes(t.unit);
  // total row
  const total = $("totalRow");
  let totalVal = t.total == null ? "" : u.fmt(t.total);
  let sub = "";
  const lines = Object.entries(t.extra || {}).sort();
  if (lines.length) {
    sub = lines.map(([k, v]) => `${k}: ${u.fmt(v)}`).join(" · ");
    if (t.unit === "volts") totalVal = u.fmt(lines.reduce((a, [, v]) => a + v, 0) / lines.length);
  }
  total.innerHTML = rowHTML("🏠", "Total Usage", totalVal, showPct && t.total != null ? "100%" : "", sub);
  total.classList.toggle("selected", state.channel === "total" && !state.stacked);
  total.onclick = () => selectChannel("total");

  $("rows").innerHTML = t.rows.map(r => {
    const key = `${r.gid}:${r.num}`;
    const zero = Math.abs(r.value) < 0.0005 ? " zero" : "";
    const sel = state.channel === key && !state.stacked ? " selected" : "";
    const pct = showPct && r.pct != null ? `${Math.round(r.pct)}%` : "";
    const share = showPct && r.pct != null ? ` style="--p:${Math.max(0, Math.min(100, r.pct)).toFixed(1)}"` : "";
    return `<div class="row${zero}${sel}" data-key="${key}" role="button" tabindex="0"${share}>` +
      rowHTML(iconFor(r.name), esc(r.name), u.fmt(r.value), pct) + `</div>`;
  }).join("");
  $("rows").querySelectorAll(".row").forEach(el => el.onclick = () => selectChannel(el.dataset.key));

  const um = $("unmonitored");
  if (t.unmonitored && t.unmonitored.value != null && t.unit !== "volts") {
    um.hidden = false;
    um.style.setProperty("--p", t.unmonitored.pct != null ? Math.max(0, Math.min(100, t.unmonitored.pct)).toFixed(1) : 0);
    um.innerHTML = rowHTML("⚡", "Unmonitored", u.fmt(t.unmonitored.value),
      t.unmonitored.pct != null ? `${Math.round(t.unmonitored.pct)}%` : "");
  } else um.hidden = true;

  $("periodLabel").textContent = periodLabel(t);
  $("updated").textContent = state.range === "live" && state.offset > 0
    ? "10-minute average"
    : t.updated
    ? `updated ${fmt(new Date(t.updated), { hour: "numeric", minute: "2-digit", second: "2-digit" })}`
    : (state.range === "live" ? "waiting for data…" : "");
  $("next").disabled = state.offset === 0;
  $("prev").disabled = t.has_older === false;
}

// ------------------------------------------------------------------ chart
const PALETTE = ["#b9c3ff", "#95c93d", "#ffb74d", "#4dd0e1", "#f06292", "#9575cd", "#4db6ac", "#e57373",
                 "#aed581", "#ffd54f", "#64b5f6", "#ba68c8", "#81c784", "#ff8a65", "#7986cb", "#a1887f", "#90a4ae"];

function chartUnitLabel(unit) {
  return { kw: "kW", kwh: "kWh", cost: "$", amps: "A", volts: "V" }[unit];
}

function renderChart(s) {
  const line = LINE_RANGES.has(state.range);
  const keys = Object.keys(s.series);
  const unitFor = state.range === "live" || state.range === "min" ? state.unit
                : state.unit; // kwh/cost per bucket
  const datasets = keys.map((k, i) => {
    const color = state.stacked ? PALETTE[i % PALETTE.length] : getComputedStyle(document.documentElement).getPropertyValue("--bar").trim();
    return {
      label: k.includes("Mains_") ? k.split(":")[1].replace("Mains_", "L") : channelName(k),
      data: s.series[k].map(([t, v]) => ({ x: new Date(t), y: v })),
      borderColor: color, backgroundColor: line && !state.stacked ? color + "33" : color,
      fill: line && !state.stacked, pointRadius: 0, borderWidth: line ? 2 : 0, tension: 0.2,
      stack: state.stacked ? "s" : undefined,
      spanGaps: line ? 5000 : false,   // don't draw across missing data (ms)
      barPercentage: 0.9, categoryPercentage: 0.95,
    };
  });
  const timeUnit = { live: "minute", min: "second", hr: "minute", day: "hour", wk: "day", mo: "day", yr: "month" }[state.range];
  const text = getComputedStyle(document.documentElement).getPropertyValue("--muted").trim();
  const grid = getComputedStyle(document.documentElement).getPropertyValue("--border").trim();
  const cfg = {
    type: line ? "line" : "bar",
    data: { datasets },
    options: {
      responsive: true, maintainAspectRatio: false, animation: false, parsing: false, normalized: true,
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: { display: state.stacked || keys.length > 1, labels: { color: text, boxWidth: 10 } },
        tooltip: { callbacks: { label: c => `${c.dataset.label}: ${UNITS[unitFor].fmt(c.parsed.y)} ${state.unit === "cost" ? "" : chartUnitLabel(unitFor)}` } },
      },
      scales: {
        x: { type: "time", time: { unit: timeUnit,
               displayFormats: { second: "h:mm:ss", minute: "h:mm", hour: "ha", day: "MMM d", month: "MMM" }, tooltipFormat: state.range === "yr" ? "MMM yyyy" : (["mo", "wk"].includes(state.range) ? "EEE, MMM d" : "MMM d, HH:mm:ss") },
             stacked: state.stacked, ticks: { color: text, maxRotation: 0, autoSkip: true }, grid: { color: grid },
             min: new Date(s.start), max: new Date(s.end) },
        y: { stacked: state.stacked, beginAtZero: state.unit !== "volts", ticks: { color: text }, grid: { color: grid },
             title: { display: true, text: chartUnitLabel(unitFor), color: text } },
      },
    },
  };
  if (state.chart) state.chart.destroy();
  state.chart = new Chart($("chart"), cfg);
}

// ------------------------------------------------------------------- load
function chartChannels() {
  if (state.stacked) return "all";
  return state.channel;
}

async function load() {
  if (state.busy) return;
  state.busy = true;
  try {
    const qs = `range=${state.range}&unit=${state.unit}&offset=${state.offset}`;
    const [t, s] = await Promise.all([
      getJSON(`/api/table?${qs}`),
      getJSON(`/api/series?${qs}&channels=${encodeURIComponent(chartChannels())}`),
    ]);
    renderTable(t);
    renderChart(s);
    $("channelChip").textContent = state.stacked ? "All circuits" : channelName(state.channel);
    $("csv").href = `/api/export.csv?range=${state.range}&unit=${state.unit === "kw" ? "kw" : state.unit}&offset=${state.offset}&channels=all`;
    $("error").hidden = true;
  } catch (e) {
    $("error").textContent = e.message;
    $("error").hidden = false;
  } finally {
    state.busy = false;
  }
}

function schedule() {
  clearInterval(state.timer);
  const ms = state.offset !== 0 ? 0 : (state.range === "live" ? 2000 : 60000);
  if (ms) state.timer = setInterval(load, ms);
}

function setUnitLabel() { $("unitLabel").textContent = UNITS[state.unit].label; }

function setRange(r) {
  const group = r === "live" ? "live" : "other";
  const prevGroup = state.range === "live" ? "live" : "other";
  lastUnit[prevGroup] = state.unit;
  state.range = r; state.offset = 0;
  if (group !== prevGroup) state.unit = lastUnit[group];
  document.querySelectorAll("#rangebar button").forEach(b => b.classList.toggle("active", b.dataset.r === r));
  setUnitLabel(); save(); load(); schedule();
}

function selectChannel(key) {
  state.channel = state.channel === key && key !== "total" ? "total" : key;
  state.stacked = false; $("stacked").checked = false;
  save(); load();
}

function save() {
  localStorage.setItem("emporia-ui", JSON.stringify({ range: state.range, unit: state.unit, channel: state.channel, lastUnit }));
}

function openUnits() {
  const opts = RANGE_UNITS[state.range === "live" ? "live" : "other"];
  $("unitOptions").innerHTML = opts.map(u =>
    `<label><input type="radio" name="unit" value="${u}" ${u === state.unit ? "checked" : ""}> ${UNITS[u].pick}</label>`).join("");
  $("unitSheet").showModal();
}

async function init() {
  const saved = JSON.parse(localStorage.getItem("emporia-ui") || "{}");
  Object.assign(lastUnit, saved.lastUnit || {});
  if (saved.range) state.range = saved.range;
  if (saved.unit) state.unit = saved.unit;
  if (saved.channel) state.channel = saved.channel;
  const theme = localStorage.getItem("emporia-theme");
  if (theme) document.documentElement.dataset.theme = theme;

  state.meta = await getJSON("/api/meta");
  $("device").textContent = state.meta.devices.map(d => d.name).filter(n => n && n !== "Energy Monitor").join(", ");
  if (!RANGE_UNITS[state.range === "live" ? "live" : "other"].includes(state.unit))
    state.unit = state.range === "live" ? "kw" : "kwh";

  document.querySelectorAll("#rangebar button").forEach(b => {
    b.classList.toggle("active", b.dataset.r === state.range);
    b.onclick = () => setRange(b.dataset.r);
  });
  $("prev").onclick = () => { state.offset++; load(); schedule(); };
  $("next").onclick = () => { if (state.offset > 0) { state.offset--; load(); schedule(); } };
  $("unitBtn").onclick = openUnits;
  $("unitSheet").addEventListener("close", () => {
    if ($("unitSheet").returnValue !== "apply") return;
    const v = document.querySelector('#unitOptions input[name=unit]:checked');
    if (v) { state.unit = v.value; setUnitLabel(); save(); load(); }
  });
  $("stacked").onchange = e => { state.stacked = e.target.checked; load(); };
  $("channelChip").onclick = () => selectChannel("total");
  $("themeBtn").onclick = () => {
    const t = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = t; localStorage.setItem("emporia-theme", t); load();
  };
  document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
  setUnitLabel(); load(); schedule();
}

init().catch(e => { $("error").textContent = e.message; $("error").hidden = false; });
