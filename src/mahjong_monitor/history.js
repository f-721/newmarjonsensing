"use strict";

const selector = $("#sessions");
const lower = $("#range-start");
const upper = $("#range-end");
let chart;
let data;
let generation = 0;

function addRows(target, cells) {
  target.replaceChildren(...cells.map((columns) => {
    const row = element("tr");
    row.append(...columns.map((value) => element("td", value)));
    return row;
  }));
}

function updateGraph() {
  if (!data) return;
  chart ||= graph($("#history-chart"), true);
  const playerId = Number($("#series").value);
  chart.data.datasets = data.players.filter((player) => !playerId || player.id === playerId)
    .map((player) => dataSet(player.points, colors[player.slot - 1], player.name));
  chart.options.plugins.eventMarkers.events = data.events;
  const start = data.session.started_at_ms;
  const min = start + Number(lower.value);
  const max = start + Number(upper.value);
  graphRange(chart, min, max);
  chart.update("none");
  $("#range-label").textContent = `${clock(min)} – ${clock(max)}`;
}

function setRange(start, end) {
  const max = Number(upper.max);
  const span = Math.min(max, Math.max(Math.min(max, 1000), end - start));
  const clampedStart = Math.max(0, Math.min(Math.round(start), max - span));
  lower.value = clampedStart;
  upper.value = clampedStart + span;
  updateGraph();
}

function render(result) {
  data = result;
  const { session, players, events, display_changes: changes } = data;
  const duration = session.ended_at_ms - session.started_at_ms;
  const seconds = Math.floor(duration / 1000);
  $("#session-title").textContent = session.name;
  $("#session-meta").textContent = `${dateTime(session.started_at_ms)} 〜 ${dateTime(session.ended_at_ms)} · ${Math.floor(seconds / 60)}分${seconds % 60}秒 · ${session.format} · ${modeNames[session.display_mode]}モード（終了時）`;
  addRows($("#statistics"), players.map((p) => [p.name, p.initial_seat, fmt(p.average), fmt(p.maximum),
    fmt(p.minimum), fmt(p.baseline_bpm), fmt(p.standard_deviation), fmt(p.max_baseline_change)]));
  $("#changes").replaceChildren(...changes.map((change) => element("li",
    `${dateTime(change.changed_at_ms)} · ${modeNames[change.mode]}モード`)));
  const names = new Map(players.map((p) => [p.id, p.name]));
  addRows($("#events"), events.map((event) => [dateTime(event.occurred_at_ms), event.kind,
    names.get(event.player_id) || "—", names.get(event.discard_player_id) || "—", event.round_info, event.notes,
    event.draw_states ? players.map((player) => `${player.name} ${event.draw_states[player.id]}`).join(" / ") : "—"]));
  $("#events-table").hidden = !events.length;
  $("#no-events").hidden = Boolean(events.length);
  $("#downloads").replaceChildren(...[
    ["heart_rates", "生心拍CSV"], ["filled", "補填心拍CSV"], ["aligned_filled", "1秒心拍CSV（補填込み）"], ["baseline", "基準心拍CSV"], ["players", "プレイヤーCSV"], ["sessions", "対局CSV"],
    ["game_events", "イベントCSV"], ["aligned", "共通時間軸CSV"], ["display_modes", "表示モード履歴CSV"],
  ].map(([kind, label]) => {
    const link = element("a", label);
    link.href = `/api/history/${session.id}/csv/${kind}`;
    return link;
  }));
  options($("#series"), [["", `${players.length}人を重ねて表示`], ...players.map((player) => [player.id, player.name])]);
  lower.max = upper.max = Math.max(1, duration);
  $("#details").hidden = false;
  setRange(0, duration);
}

async function selectSession() {
  const ticket = ++generation;
  data = null;
  $("#details").hidden = true;
  if (!selector.value) {
    $("#history-status").textContent = "終了した対局はありません";
    return;
  }
  $("#history-status").textContent = "読み込み中";
  try {
    const result = await api(`/api/history/${selector.value}`);
    if (ticket !== generation) return;
    render(result);
    $("#history-status").textContent = "";
  } catch (error) {
    if (ticket === generation) $("#history-status").textContent = error.message;
  }
}

async function loadSessions() {
  try {
    const { sessions } = await api("/api/history");
    setOptions(selector, sessions.map((session) => [session.id, `${dateTime(session.started_at_ms)} · ${session.name}`]));
    await selectSession();
  } catch (error) {
    $("#history-status").textContent = error.message;
  }
}

selector.addEventListener("change", selectSession);
$("#reload").addEventListener("click", loadSessions);
$("#series").addEventListener("change", updateGraph);
lower.addEventListener("input", () => {
  lower.value = Math.min(Number(lower.value), Number(upper.value) - 1);
  updateGraph();
});
upper.addEventListener("input", () => {
  upper.value = Math.max(Number(upper.value), Number(lower.value) + 1);
  updateGraph();
});

function zoom(factor) {
  const start = Number(lower.value);
  const end = Number(upper.value);
  const change = (end - start) * (1 - factor) / 2;
  setRange(start + change, end - change);
}
$("#zoom-in").addEventListener("click", () => zoom(0.5));
$("#zoom-out").addEventListener("click", () => zoom(2));
$("#zoom-reset").addEventListener("click", () => setRange(0, Number(upper.max)));
$("#delete").addEventListener("click", async () => {
  if (!data || !confirm(`「${data.session.name}」の対局データを削除しますか？`)) return;
  try {
    await api(`/api/history/${data.session.id}`, "DELETE", { confirm: true });
    await loadSessions();
  } catch (error) {
    $("#history-status").textContent = error.message;
  }
});

loadSessions();
