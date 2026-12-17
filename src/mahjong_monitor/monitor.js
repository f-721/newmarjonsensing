"use strict";

const adminLink = $("#admin-link");
if (adminLink && ["localhost", "127.0.0.1", "[::1]"].includes(location.hostname)) {
  adminLink.hidden = false;
}

const tableLayout = Boolean($(".table-monitor"));
const initialSeats = ["東", "南", "西", "北"];

const cards = colors.map((color, index) => {
  const card = $("#player-card").content.firstElementChild.cloneNode(true);
  card.dataset.seat = initialSeats[index];
  card.style.setProperty("--player-color", color);
  card.querySelector("h2").textContent = `プレイヤー${index + 1}`;
  const chartBox = card.querySelector(".chart");
  chartBox.hidden = true;
  card.querySelectorAll(".metric").forEach((metric) => { metric.hidden = true; });
  $("#cards").append(card);
  const metrics = Array.from(card.querySelectorAll(".metric"), (node) => ({
    node, field: node.dataset.field, valueNode: node.querySelector("strong"),
  }));
  return {
    card, chartBox, metrics, chart: null, range: null,
    title: card.querySelector("h2"), seat: card.querySelector(".seat"),
    dealerBadge: card.querySelector(".dealer-badge"), badge: card.querySelector(".connection-badge"),
    events: tableLayout ? tableEvents(card) : null,
  };
});

const draw = tableLayout ? tableDraw(cards) : null;

function setDataFlag(node, field, value) {
  if (node.dataset[field] !== value) node.dataset[field] = value;
}

function updateSeries(current, next) {
  if (!current.length || !next.length) {
    if (!current.length && !next.length) return false;
    current.splice(0, current.length, ...next);
    return true;
  }

  // Keep Chart.js elements for the samples that stay in the scrolling window.
  const drop = current.findIndex((point) => point.x >= next[0].x);
  let common = 0;
  if (drop >= 0) {
    while (drop + common < current.length && common < next.length
           && current[drop + common].x === next[common].x
           && current[drop + common].y === next[common].y
           && current[drop + common].filled === next[common].filled) {
      common++;
    }
  }
  if (!common) {
    current.splice(0, current.length, ...next);
    return true;
  }
  if (drop === 0 && common === current.length && common === next.length) return false;
  if (drop > 0) current.splice(0, drop);
  if (common !== current.length || common !== next.length) {
    current.splice(common, current.length - common, ...next.slice(common));
  }
  return true;
}

function showCard(cardInfo, player, slot, mode, start, now, low, high) {
  const { card, chartBox, title, seat, dealerBadge, badge, metrics } = cardInfo;
  setDataFlag(card, "seat", player?.initial_seat || initialSeats[slot - 1]);
  setText(title, player?.name || `プレイヤー${slot}`);
  setText(seat, tableLayout && player?.current_wind
    ? `${player.current_wind}家` : player?.initial_seat ? `初期席 ${player.initial_seat}` : "");
  if (dealerBadge) {
    const dealer = player?.current_wind === "東";
    setHidden(dealerBadge, !dealer);
    setDataFlag(card, "dealer", String(dealer));
  }
  setDataFlag(badge, "connected", String(Boolean(player?.connected)));
  setText(badge, player?.blocked ? "切断中" : player?.connected ? "受信中" : player?.received_at_ms ? "受信途絶" : "受信待ち");
  for (const { node, field, valueNode } of metrics) {
    const hidden = !player || !(field in player);
    setHidden(node, hidden);
    if (hidden) continue;
    const value = player[field];
    const trend = value > 0 ? "↑ " : value < 0 ? "↓ " : value === 0 ? "→ " : "";
    setText(valueNode,
      field === "change_10s" ? trend + signed(value) : field === "difference" ? signed(value) : fmt(value));
  }

  setHidden(chartBox, mode !== "graph" && mode !== "all");
  if (chartBox.hidden) {
    if (cardInfo.chart) {
      cardInfo.chart.destroy();
      cardInfo.chart = null;
      cardInfo.range = null;
    }
    return;
  }

  const points = (player?.points || []).filter(([x]) => x >= start);
  const next = dataSet(points, colors[slot - 1], player?.name || "", 1500);
  const previousRange = cardInfo.range;
  if (!cardInfo.chart) {
    cardInfo.chart = graph(chartBox.querySelector("canvas"), false, true);
    if (tableLayout) cardInfo.chart.options.events = [];
    next.stepped = "after";
    next.segment = { borderDash: ({ p0DataIndex, p1DataIndex }) => {
      const points = cardInfo.chart.data.datasets[0].data;
      return points[p0DataIndex]?.filled || points[p1DataIndex]?.filled ? [4, 3] : [];
    } };
    next.pointRadius = ({ dataIndex, dataset }) => dataIndex === dataset.data.length - 1 ? 3 : 0;
    cardInfo.chart.data.datasets = [next];
  }
  const chart = cardInfo.chart;
  const series = chart.data.datasets[0];
  const changed = updateSeries(series.data, next.data) || series.label !== next.label;
  series.label = next.label;
  const range = [start, now, low, high];
  if (!changed && previousRange?.every((value, index) => value === range[index])) return;

  cardInfo.range = range;
  graphRange(chart, start, now, low, high);
  const scroll = previousRange && now > previousRange[1] && now - previousRange[1] < 2500
    && now - start === previousRange[1] - previousRange[0]
    && low === previousRange[2] && high === previousRange[3];
  if (!scroll) chart.stop();
  chart.update(scroll ? undefined : "none");
}

function render(state) {
  const { mode, graph_time_ms: now, graph_started_at_ms: started, players, watches } = state;
  const seconds = Number($("#window").value) || state.window_seconds;
  const start = Math.max(now - seconds * 1000, Math.min(started ?? now, now - 5000));
  let low = 60;
  let high = 100;
  for (const player of players) {
    for (const [x, bpm] of player.points || []) {
      if (x >= start) {
        low = Math.min(low, Math.floor((bpm - 5) / 10) * 10);
        high = Math.max(high, Math.ceil((bpm + 5) / 10) * 10);
      }
    }
  }
  const drawing = draw?.update(state);
  const count = state.player_count || cards.length;
  setDataFlag($("#cards"), "playerCount", String(count));
  const connecting = (players.length ? players : watches).filter((watch) => watch.connected).length;
  setText($("#connection"), `${state.session_name || "対局開始待ち"}${state.hand ? ` · ${state.hand.label}${state.hand.complete ? "（一時停止）" : ""}` : ""} · ${connecting}/${count} 台受信中`);
  setHidden($("#window-control"), !["all", "graph"].includes(mode));
  for (let index = 0; index < cards.length; index++) {
    setHidden(cards[index].card, index >= count);
    if (index >= count) {
      showCard(cards[index], null, index + 1, "hidden");
      cards[index].events?.update(null);
      continue;
    }
    const player = players.find((item) => item.slot === index + 1) || watches[index];
    showCard(cards[index], player, index + 1, mode, start, now, low, high);
    cards[index].events?.update(draw?.canRecord(state) ? state.session_id : null, player, players, drawing, state.hand);
  }
}

let state;
$("#window").addEventListener("change", () => { if (state) render(state); });
$("#fullscreen").addEventListener("click", async () => {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await document.documentElement.requestFullscreen();
  } catch {
    $("#connection").textContent = "全画面表示を開始できませんでした";
  }
});
document.addEventListener("fullscreenchange", () => {
  $("#fullscreen").textContent = document.fullscreenElement ? "全画面を終了" : "全画面";
});
async function refreshMonitor() {
  state = await api("/api/live");
  render(state);
}
poll(refreshMonitor, () => {
  state = null;
  draw?.update(null);
  $("#connection").textContent = "サーバーとの通信が途絶えました";
  for (const [index, card] of cards.entries()) {
    showCard(card, null, index + 1, "hidden");
    card.events?.update(null);
    setText(card.badge, "確認できません");
  }
});
