"use strict";

function tableEvents(card) {
  const panel = card.querySelector(".table-events");
  const buttons = panel.querySelector(".event-buttons");
  const ronForm = panel.querySelector(".ron-form");
  const discard = ronForm.querySelector("select");
  const status = panel.querySelector(".event-status");
  let sessionId;
  let playerId;
  let currentHand;
  let busy = false;
  let statusTimer;

  function closeRon() {
    ronForm.hidden = true;
    buttons.hidden = false;
  }

  function message(text = "", error = false) {
    clearTimeout(statusTimer);
    status.textContent = text;
    status.hidden = !text;
    status.dataset.error = String(error);
    if (text) statusTimer = setTimeout(() => message(), 3500);
  }

  async function record(kind, discardId) {
    if (busy || !sessionId) return;
    const session = sessionId;
    const player = playerId;
    const hand = currentHand;
    busy = true;
    const controls = panel.querySelectorAll("button, select");
    for (const control of controls) control.disabled = true;
    try {
      const result = await api("/api/table/events", "POST", {
        session_id: session, player_id: player, kind, discard_player_id: discardId, hand_label: hand.label, hand_started_at_ms: hand.started_at_ms,
      });
      if (result.hand_ended) {
        document.dispatchEvent(new CustomEvent("table-hand-ended", {
          detail: { session, kind, hand, ended: result.ended },
        }));
      } else if (session === sessionId && player === playerId) {
        closeRon();
        message(`${kind}を記録しました`);
      }
    } catch (error) {
      if (session === sessionId && player === playerId) message(error.message, true);
    } finally {
      busy = false;
      for (const control of controls) control.disabled = false;
    }
  }

  for (const button of buttons.querySelectorAll("button")) {
    button.addEventListener("click", () => {
      const kind = button.dataset.kind;
      if (kind === "ロン") {
        message();
        discard.value = "";
        buttons.hidden = true;
        ronForm.hidden = false;
        discard.focus();
      } else {
        record(kind, null);
      }
    });
  }
  ronForm.addEventListener("submit", (event) => {
    event.preventDefault();
    if (discard.value) record("ロン", Number(discard.value));
  });
  ronForm.querySelector(".cancel-ron").addEventListener("click", closeRon);

  return {
    update(session, player, players = [], drawing = false, hand) {
      const nextPlayer = player?.id;
      if (sessionId !== session || playerId !== nextPlayer || currentHand?.started_at_ms !== hand?.started_at_ms) {
        currentHand = hand;
        sessionId = session;
        playerId = nextPlayer;
        closeRon();
        message();
        options(discard, [["", "捨て牌を出した人"], ...players
          .filter((entry) => entry.id !== playerId)
          .map((entry) => [entry.id, `${entry.name}（${entry.current_wind || entry.initial_seat}家）`])]);
      }
      if (drawing) closeRon();
      setHidden(panel, !sessionId || !playerId || drawing);
    },
  };
}

function tableDraw(cards) {
  const start = $("#draw-start");
  const confirm = $("#draw-confirm");
  const cancel = $("#draw-cancel");
  const actions = start.parentElement;
  const result = $("#table-result");
  const handActions = $("#hand-actions");
  const resumeButton = handActions.querySelector("button");
  const choices = cards.map(({ card }) => card.querySelector(".draw-choice"));
  const selects = choices.map((choice) => choice.querySelector("select"));
  let state;
  let drawing = false;
  let busy = false;
  let finishedHand;

  function handIsComplete(current) {
    return Boolean(current?.hand?.complete || (finishedHand
      && finishedHand.session === current?.session_id
      && finishedHand.hand.started_at_ms === current.hand?.started_at_ms));
  }

  function canRecord(current) {
    return Boolean(current?.session_id && !handIsComplete(current));
  }

  function status(text = "") {
    result.textContent = text;
    result.hidden = !text;
  }

  function hasDrawChoices() {
    return state?.players.length > 0 && state.players.every((player) => selects[player.slot - 1].value);
  }

  function sync() {
    const active = canRecord(state);
    const betweenHands = Boolean(state?.session_id && state.hand?.complete);
    const nextLabel = state?.hand?.next_label;
    setHidden(handActions, !betweenHands || !nextLabel);
    setText(resumeButton, nextLabel ? `${nextLabel}を開始` : "対局開始");
    resumeButton.disabled = busy;
    setHidden(actions, !active);
    setHidden(start, drawing);
    setHidden(confirm, !drawing);
    setHidden(cancel, !drawing);
    confirm.disabled = busy || !hasDrawChoices();
    cancel.disabled = busy;
    for (const [index, choice] of choices.entries()) {
      setHidden(choice, !active || !drawing || index >= state.players.length);
      selects[index].disabled = busy;
    }
  }

  function refreshCards() {
    if (state) render(state);
    else sync();
  }

  start.addEventListener("click", () => {
    drawing = true;
    for (const select of selects) select.value = "";
    status(`${state.players.length}人それぞれの状態を選択`);
    refreshCards();
  });
  cancel.addEventListener("click", () => {
    drawing = false;
    status();
    refreshCards();
  });
  for (const select of selects) select.addEventListener("change", sync);

  document.addEventListener("table-hand-ended", ({ detail }) => {
    if (state?.session_id && state.session_id !== detail.session) return;
    finishedHand = detail;
    drawing = false;
    status(detail.ended ? "対局終了" : `${detail.kind}で一時停止`);
    refreshCards();
    refreshMonitor().catch(() => {});
  });

  handActions.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy || !state?.session_id || !state.hand?.complete) return;
    busy = true;
    sync();
    try {
      await resumeHand(state.session_id, state.hand);
      await refreshMonitor();
    } catch (error) {
      status(error.message);
    } finally {
      busy = false;
      sync();
    }
  });

  confirm.addEventListener("click", async () => {
    if (!drawing || busy || !state?.session_id || !hasDrawChoices()) return;
    const session = state.session_id;
    const hand = state.hand;
    const drawStates = Object.fromEntries(state.players.map((player) => [
      player.id, selects[player.slot - 1].value,
    ]));
    busy = true;
    sync();
    try {
      const response = await api("/api/table/events", "POST", {
        session_id: session, kind: "流局", draw_states: drawStates,
        hand_label: hand.label, hand_started_at_ms: hand.started_at_ms,
      });
      document.dispatchEvent(new CustomEvent("table-hand-ended", {
        detail: { session, kind: "流局", hand, ended: response.ended },
      }));
    } catch (error) {
      status(error.message);
    } finally {
      busy = false;
      sync();
    }
  });

  return {
    canRecord,
    update(next) {
      if (next?.session_id !== state?.session_id || next?.hand?.started_at_ms !== state?.hand?.started_at_ms) {
        drawing = false;
        if (!(finishedHand?.ended && !next?.session_id)) status();
      }
      state = next;
      sync();
      return drawing;
    },
  };
}
