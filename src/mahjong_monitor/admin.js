"use strict";

const sessionForm = $("#session-form");
const resumeForm = $("#resume-form");
const baselineForm = $("#baseline-form");
const displayForm = $("#display-form");
const eventForm = $("#event-form");
const playerInputs = [];
const watches = [1, 2, 3, 4].map((index) => `watch${index}`);
const seats = ["東", "南", "西", "北"];
let state;
let hydratedSession;
let busy = false;
let revision = 0;

function row(table, cells) {
  const tr = table.insertRow();
  for (const value of cells) {
    const cell = tr.insertCell();
    if (value instanceof Node) cell.append(value);
    else cell.textContent = value;
  }
  return tr;
}

for (let index = 0; index < 4; index++) {
  const name = element("input");
  name.required = true;
  name.maxLength = 60;
  name.value = `プレイヤー${index + 1}`;
  const device = element("select");
  const seat = element("select");
  for (const [control, label] of [[name, "名前"], [device, "Watch"], [seat, "初期席"]]) {
    control.setAttribute("aria-label", `プレイヤー${index + 1}の${label}`);
  }
  options(device, watches.map((watch) => [watch, watch]));
  options(seat, seats.map((wind) => [wind, wind]));
  device.value = watches[index];
  seat.value = seats[index];
  const entry = row($("#player-inputs"), [index + 1, name, device, seat]);
  playerInputs.push({ name, device, seat, entry });
}
options(displayForm.elements.mode, Object.entries(modeNames).map(([key, label]) => [key, `${label}モード`]));
options(eventForm.elements.kind, ["局の開始", "局の終了", "リーチ", "ツモ", "ロン", "放銃", "流局",
  "ポン", "チー", "カン", "その他"].map((kind) => [kind, kind]));

function message(text, error = false) {
  $("#message").textContent = text;
  $("#message").dataset.error = String(error);
}

function activeInputs() {
  return playerInputs.slice(0, Number(sessionForm.elements.player_count.value));
}

function updatePlayerInputs() {
  const count = activeInputs().length;
  for (const [index, input] of playerInputs.entries()) {
    input.entry.hidden = index >= count;
    if (index < count) {
      const winds = seats.slice(0, count);
      const value = winds.includes(input.seat.value) ? input.seat.value : winds[index];
      setOptions(input.seat, winds.map((wind) => [wind, wind]), value);
    }
  }
}

function checkAssignments() {
  const messages = [];
  for (const [field, label] of [["device", "Watch番号"], ["seat", "初期席"]]) {
    const controls = activeInputs().map((input) => input[field]);
    const selected = controls.map((control) => control.value);
    const duplicates = new Set(selected.filter((value, index) => selected.indexOf(value) !== index));
    for (const control of controls) {
      control.setAttribute("aria-invalid", String(duplicates.has(control.value)));
    }
    if (duplicates.size) messages.push(`${label}が重複しています（${[...duplicates].join("、")}）`);
  }
  const error = $("#assignment-error");
  const text = messages.join("。");
  if (error.textContent !== text) error.textContent = text;
  error.hidden = !text;
  $("#save").disabled = busy || state?.session?.status === "running" || Boolean(text);
  return !text;
}

function render(next) {
  state = next;
  const { session, players, baseline, devices, hand } = state;
  const running = session?.status === "running";
  const draft = session?.status === "draft";
  $("#state-label").textContent = running
    ? `${hand.complete ? "一時停止中" : "対局中"} · ${session.name} · ${hand.label}`
    : draft ? "対局準備中" : "対局なし";
  const paused = Boolean(hand?.complete);
  resumeForm.hidden = !paused || !hand.next_label;
  const resumeButton = resumeForm.querySelector("button");
  resumeButton.textContent = hand?.next_label ? `${hand.next_label}を開始` : "対局開始";
  resumeButton.disabled = busy;
  $("#start").hidden = paused;
  $("#devices").replaceChildren();
  for (const device of devices) {
    const button = element("button", device.blocked ? "再接続" : "切断", device.blocked ? "" : "danger");
    button.type = "button";
    button.disabled = busy;
    button.setAttribute("aria-label", `${device.device_id}を${button.textContent}`);
    button.addEventListener("click", () => changeWatchReception(device));
    const status = device.blocked ? "切断中" : device.connected ? "受信中" : device.received_at_ms ? "受信途絶" : "受信待ち";
    row($("#devices"), [device.device_id, status, dateTime(device.received_at_ms), fmt(device.bpm), button]);
  }

  if (hydratedSession !== (session?.id ?? null)) {
    hydratedSession = session?.id ?? null;
    if (session) {
      sessionForm.elements.session_name.value = session.name;
      sessionForm.elements.format.value = session.format;
      sessionForm.elements.player_count.value = session.player_count;
      updatePlayerInputs();
      baselineForm.elements.duration.value = session.baseline_duration_seconds;
      displayForm.elements.mode.value = session.display_mode;
      displayForm.elements.window_seconds.value = session.window_seconds;
      players.forEach((player, index) => {
        const controls = playerInputs[index];
        controls.name.value = player.name;
        controls.device.value = player.device_id;
        controls.seat.value = player.initial_seat;
      });
    }
  }

  for (const control of sessionForm.querySelectorAll("input:not(#consent), select")) {
    control.disabled = running || Boolean(control.closest("tr")?.hidden);
  }
  const ready = baseline?.complete && baseline.players.every((player) => player.count === baseline.duration);
  const progress = baseline?.progress || 0;
  $("#progress").value = progress;
  $("#baseline-status").textContent = baseline
    ? (baseline.complete ? (ready ? `${players.length}人の基準心拍数を取得済み` : "未受信のプレイヤーがいます。再取得してください")
      : `取得中 · ${Math.floor(progress * 100)}%`)
    : session ? "安静状態で基準心拍数を取得してください" : "対局設定を保存してください";
  $("#baseline-data").replaceChildren();
  for (const player of players) {
    const result = baseline?.players.find((sample) => sample.id === player.id);
    row($("#baseline-data"), [player.name, result ? `${result.count} / ${baseline.duration}` : "—",
      result ? result.count - result.filled : "—", result?.filled ?? "—", fmt(player.baseline_bpm)]);
  }
  $("#baseline").textContent = baseline ? "基準心拍数を再取得" : "基準心拍数を取得";
  checkAssignments();
  $("#baseline").disabled = busy || !draft || !$("#consent").checked;
  $("#start").disabled = busy || !draft || !ready || !$("#consent").checked;
  $("#end").disabled = busy || !running;
  $("#display").disabled = busy || !session;
  $("#event").disabled = busy || !running;
  setOptions(eventForm.elements.player_id, [["", "指定なし"], ...players.map((p) => [p.id, p.name])]);
}

async function refresh() {
  const previous = revision;
  const next = await api("/api/admin/state");
  if (previous === revision) render(next);
}

async function action(task, success) {
  if (busy) return;
  busy = true;
  revision++;
  if (state) render(state);
  try {
    await task();
    await refresh();
    message(success);
  } catch (error) {
    message(error.message, true);
  } finally {
    busy = false;
    if (state) render(state);
  }
}

function changeWatchReception(device) {
  const blocked = !device.blocked;
  if (blocked && !confirm(`${device.device_id}の受信を停止しますか？`)) return;
  action(() => api(`/api/admin/watches/${device.device_id}/reception`, "PUT", {
    blocked, confirmed: blocked,
  }), blocked ? `${device.device_id}を切断しました` : `${device.device_id}の受信を再開しました`);
}

$("#consent").addEventListener("change", () => { if (state) render(state); });
sessionForm.elements.player_count.addEventListener("change", () => {
  updatePlayerInputs();
  if (state) render(state);
  else checkAssignments();
});
for (const { device, seat } of playerInputs) {
  device.addEventListener("change", checkAssignments);
  seat.addEventListener("change", checkAssignments);
}
sessionForm.addEventListener("submit", (event) => {
  event.preventDefault();
  if (!checkAssignments()) return;
  action(() => api("/api/admin/session", "PUT", {
    name: sessionForm.elements.session_name.value,
    format: sessionForm.elements.format.value,
    player_count: Number(sessionForm.elements.player_count.value),
    players: activeInputs().map(({ name, device, seat }) => ({
      name: name.value, device_id: device.value, initial_seat: seat.value,
    })),
  }), "対局設定を保存しました");
});
baselineForm.addEventListener("submit", (event) => {
  event.preventDefault();
  action(() => api("/api/admin/baseline", "POST", {
    duration_seconds: Number(baselineForm.elements.duration.value),
  }), "基準心拍数の取得を開始しました");
});
$("#start").addEventListener("click", () => action(() => api("/api/admin/start", "POST"), "対局を開始しました"));
resumeForm.addEventListener("submit", (event) => {
  event.preventDefault();
  if (state?.hand?.complete) {
    action(() => resumeHand(state.session.id, state.hand), "対局を再開しました");
  }
});
$("#end").addEventListener("click", () => {
  if (confirm("現在の対局を終了しますか？")) {
    action(async () => {
      await api("/api/admin/end", "POST");
      $("#consent").checked = false;
    }, "対局を終了しました");
  }
});
displayForm.addEventListener("submit", (event) => {
  event.preventDefault();
  action(() => api("/api/admin/display", "PUT", {
    mode: displayForm.elements.mode.value, window_seconds: Number(displayForm.elements.window_seconds.value),
  }), "表示設定を適用しました");
});
eventForm.addEventListener("submit", (event) => {
  event.preventDefault();
  action(async () => {
    const fields = eventForm.elements;
    await api("/api/admin/events", "POST", {
      kind: fields.kind.value, player_id: fields.player_id.value ? Number(fields.player_id.value) : null,
      round_info: fields.round_info.value, notes: fields.notes.value,
      ...(fields.occurred_at.value ? { occurred_at_ms: new Date(fields.occurred_at.value).getTime() } : {}),
    });
    fields.notes.value = "";
    fields.occurred_at.value = "";
  }, "イベントを記録しました");
});

poll(refresh, (error) => message(error.message, true));
