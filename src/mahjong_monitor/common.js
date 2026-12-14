"use strict";

const colors = ["#65dfb3", "#7fb3ff", "#f6c675", "#ec95c8"];
const modeNames = {
  hidden: "非表示", absolute: "絶対値", difference: "差分", graph: "グラフ", all: "全情報",
};
const numberFormat = new Intl.NumberFormat("ja-JP", { maximumFractionDigits: 1 });
const clockFormat = new Intl.DateTimeFormat("ja-JP", { timeStyle: "medium" });
const dateFormat = new Intl.DateTimeFormat("ja-JP", { dateStyle: "short", timeStyle: "medium" });
const fmt = (value) => value == null ? "—" : numberFormat.format(value);
const signed = (value) => value == null ? "—" : (value > 0 ? "+" : "") + fmt(value);
const clock = (value) => value == null ? "—" : clockFormat.format(value);
const dateTime = (value) => value == null ? "—" : dateFormat.format(value);
const $ = (selector) => document.querySelector(selector);

async function api(url, method = "GET", data) {
  const response = await fetch(url, {
    method, cache: "no-store", signal: AbortSignal.timeout(8000),
    ...(data === undefined ? {} : {
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
    }),
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.error || `通信エラー (${response.status})`);
  }
  return response.json();
}

function poll(update, onError) {
  async function tick() {
    try {
      await update();
    } catch (error) {
      onError(error);
    } finally {
      setTimeout(tick, 1000);
    }
  }
  tick();
}

function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

function setHidden(node, hidden) {
  if (node.hidden !== hidden) node.hidden = hidden;
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function options(select, pairs) {
  select.replaceChildren(...pairs.map(([value, label]) => new Option(label, value)));
}

function setOptions(select, pairs, value = select.value) {
  options(select, pairs);
  if (pairs.some(([key]) => String(key) === String(value))) select.value = value;
}

function dataSet(points, color, label, stale = 15000) {
  const data = [];
  let previous;
  for (const [x, y, filled] of points) {
    if (previous !== undefined && x - previous >= stale) {
      data.push({ x: previous + 1, y: null });
    }
    data.push(filled ? { x, y, filled } : { x, y });
    previous = x;
  }
  return { label, data, borderColor: color, backgroundColor: color, pointRadius: 0,
    pointHoverRadius: 4, borderWidth: 2, spanGaps: false };
}

const eventMarkers = {
  id: "eventMarkers",
  afterDatasetsDraw(chart, _args, config) {
    if (!config.events?.length) return;
    const { ctx, chartArea, scales } = chart;
    if (!chartArea) return;
    ctx.save();
    ctx.beginPath();
    ctx.rect(chartArea.left, chartArea.top, chartArea.width, chartArea.height);
    ctx.clip();
    ctx.font = "12px system-ui";
    ctx.strokeStyle = "#9caac1";
    ctx.fillStyle = "#e6ebf3";
    let previousLabel = -Infinity;
    for (const event of config.events || []) {
      const x = scales.x.getPixelForValue(event.occurred_at_ms);
      if (x < chartArea.left || x > chartArea.right) continue;
      ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(x, chartArea.top);
      ctx.lineTo(x, chartArea.bottom);
      ctx.stroke();
      if (x - previousLabel >= 68) {
        ctx.fillText(event.kind, x + 3, chartArea.top + 14);
        previousLabel = x;
      }
    }
    ctx.restore();
  },
};

function graph(canvas, legend = false, live = false) {
  const animate = live && !matchMedia("(prefers-reduced-motion: reduce)").matches;
  return new Chart(canvas, {
    type: "line", data: { datasets: [] }, plugins: [eventMarkers],
    options: {
      responsive: true, maintainAspectRatio: false, parsing: false,
      animation: animate ? { duration: 280, easing: "easeOutQuad" } : false,
      ...(live ? {
        devicePixelRatio: Math.min(window.devicePixelRatio || 1, 1.5),
        resizeDelay: 100,
        animations: {
          numbers: { type: "number", properties: ["x", "y"] },
          colors: { duration: 0 },
        },
      } : {}),
      interaction: { mode: "nearest", intersect: false },
      plugins: {
        legend: { display: legend, labels: { color: "#e6ebf3" } },
        tooltip: { callbacks: { title: (items) => clock(items[0]?.parsed.x) } },
        eventMarkers: { events: [] },
      },
      scales: {
        x: { type: "linear", ticks: { callback: clock, color: "#a9b8ca", maxTicksLimit: 5 },
          grid: { color: "#263243" } },
        y: { ticks: { color: "#a9b8ca", maxTicksLimit: 5 }, grid: { color: "#263243" },
          title: { display: true, text: "BPM", color: "#a9b8ca" } },
      },
    },
  });
}

function graphRange(chart, min, max, lower, upper) {
  Object.assign(chart.options.scales.x, { min, max: Math.max(max, min + 1) });
  Object.assign(chart.options.scales.y, { min: lower, max: upper });
}


function resumeHand(sessionId, hand) {
  return api("/api/table/hand", "POST", { session_id: sessionId, paused_at_ms: hand.paused_at_ms });
}
