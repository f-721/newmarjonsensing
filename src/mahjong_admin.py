from flask import Blueprint, abort, current_app, jsonify, request
from werkzeug.exceptions import HTTPException

if __package__:
    from . import mahjong_store as store
    from .mahjong_history import history
else:
    import mahjong_store as store
    from mahjong_history import history

admin = Blueprint("mahjong_admin", __name__)
admin.register_blueprint(history)


@admin.errorhandler(HTTPException)
def api_error(error):
    if request.path.startswith("/api/"):
        return jsonify(error=error.description), error.code
    return error


def db():
    return current_app.extensions["mahjong_db"]()


def body():
    value = request.get_json(silent=True)
    if not isinstance(value, dict):
        abort(400, "JSONオブジェクトが必要です")
    return value


def string(value, limit, required=True):
    if not isinstance(value, str) or len(value.strip()) > limit or (required and not value.strip()):
        abort(400, "入力内容を確認してください")
    return value.strip()


@admin.get("/admin")
def admin_page():
    return current_app.send_static_file("admin.html")


@admin.get("/history")
def history_page():
    return current_app.send_static_file("history.html")


@admin.get("/api/admin/state")
def state():
    connection = db()
    with store.transaction(connection):
        session = store.open_session(connection)
        now = store.now_ms()
        players = store.players_for(connection, session["id"]) if session else []
        baseline = store.baseline_result(connection, session, players, now) if session else None
        if baseline and baseline["complete"]:
            baselines = {p["id"]: p["bpm"] for p in baseline["players"]}
            for p in players:
                p["baseline_bpm"] = baselines[p["id"]]
        return jsonify(
            session=dict(session) if session else None, players=players, baseline=baseline,
            hand=store.current_hand(session) if session and session["status"] == "running" else None,
            devices=store.device_status(connection, now, include_bpm=True), server_time_ms=now,
        )


@admin.put("/api/admin/watches/<device_id>/reception")
def watch_reception(device_id):
    if device_id not in store.WATCH_IDS:
        abort(404, "Watchが見つかりません")
    data = body()
    blocked = data.get("blocked")
    if type(blocked) is not bool or (blocked and data.get("confirmed") is not True):
        abort(400, "切断の確認が必要です")
    connection = db()
    with store.transaction(connection, write=True):
        store.set_watch_reception(connection, device_id, blocked, store.now_ms())
    return jsonify(ok=True)


def validate_players(raw, count):
    if not isinstance(raw, list) or len(raw) != count:
        abort(400, f"{count}人分の設定が必要です")
    players = []
    for player in raw:
        if not isinstance(player, dict):
            abort(400, "プレイヤー設定が無効です")
        name = string(player.get("name"), 60)
        device = player.get("device_id")
        seat = player.get("initial_seat")
        if device not in store.WATCH_IDS or seat not in store.SEATS[:count]:
            abort(400, "デバイスIDまたは初期座席が無効です")
        players.append((device, name, seat))
    if len({p[0] for p in players}) != count or len({p[2] for p in players}) != count:
        abort(400, "デバイスIDと初期座席はそれぞれ重複できません")
    return players


@admin.put("/api/admin/session")
def save_session():
    data = body()
    name = string(data.get("name"), 120)
    format_name = data.get("format")
    count = data.get("player_count", 4)
    if type(count) is not int or count not in (3, 4):
        abort(400, "三麻または四麻を選んでください")
    players = validate_players(data.get("players"), count)
    if format_name not in store.FORMATS:
        abort(400, "対局形式が無効です")
    connection = db()
    with store.transaction(connection, write=True):
        session = store.open_session(connection)
        if session and session["status"] != "draft":
            abort(409, "対局中は設定を変更できません")
        if session:
            session_id = session["id"]
            previous = store.players_for(connection, session_id)
            changed_count = session["player_count"] != count
            assignments_changed = changed_count or any(
                old["device_id"] != player[0] for old, player in zip(previous, players)
            )
            connection.execute("UPDATE sessions SET name = ?, format = ?, player_count = ? WHERE id = ?",
                               (name, format_name, count, session_id))
            if assignments_changed:
                connection.execute("UPDATE sessions SET baseline_started_at_ms = NULL WHERE id = ?",
                                   (session_id,))
            if changed_count:
                connection.execute("DELETE FROM players WHERE session_id = ?", (session_id,))
            else:
                # Temporarily release uniqueness constraints while swapping seats or devices.
                connection.execute("""
                    UPDATE players SET device_id = 'temp' || id, initial_seat = 'temp' || id
                    WHERE session_id = ?
                """, (session_id,))
                connection.executemany("""
                    UPDATE players SET device_id = ?, name = ?, initial_seat = ?, baseline_bpm = ?
                    WHERE id = ?
                """, [(*player, None if assignments_changed else old["baseline_bpm"], old["id"])
                      for player, old in zip(players, previous)])
        else:
            session_id = connection.execute("""
                INSERT INTO sessions (name, format, status, display_mode, baseline_duration_seconds, player_count)
                VALUES (?, ?, 'draft', 'all', ?, ?)
            """, (name, format_name, store.DEFAULT_BASELINE_SECONDS, count)).lastrowid
        if not session or changed_count:
            connection.executemany("""
                INSERT INTO players (session_id, slot, device_id, name, initial_seat)
                VALUES (?, ?, ?, ?, ?)
            """, [(session_id, index, *player) for index, player in enumerate(players, 1)])
    return jsonify(id=session_id)


def require_session(connection, status=None):
    session = store.open_session(connection)
    if not session or (status and session["status"] != status):
        abort(409, "現在の対局状態では実行できません")
    return session


@admin.post("/api/admin/baseline")
def baseline():
    duration = body().get("duration_seconds", store.DEFAULT_BASELINE_SECONDS)
    if type(duration) is not int or not 1 <= duration <= 3600:
        abort(400, "取得時間は1〜3600秒で指定してください")
    connection = db()
    with store.transaction(connection, write=True):
        session = require_session(connection, "draft")
        connection.execute("""
            UPDATE sessions SET baseline_started_at_ms = ?, baseline_duration_seconds = ? WHERE id = ?
        """, (store.now_ms(), duration, session["id"]))
        connection.execute("UPDATE players SET baseline_bpm = NULL WHERE session_id = ?", (session["id"],))
    return jsonify(ok=True)


@admin.post("/api/admin/start")
def start():
    connection = db()
    with store.transaction(connection, write=True):
        session = require_session(connection, "draft")
        players = store.players_for(connection, session["id"])
        now = store.now_ms()
        result = store.baseline_result(connection, session, players, now, capture=True)
        if not result or not result["complete"] or len(players) != session["player_count"] or any(
            p["bpm"] is None for p in result["players"]
        ):
            abort(409, "全員の基準心拍数の取得が必要です")
        store.persist_baselines(connection, result)
        connection.execute("""
            UPDATE sessions SET started_at_ms = ?, hand_started_at_ms = ?, status = 'running' WHERE id = ?
        """, (now, now, session["id"]))
        connection.execute("""
            INSERT INTO display_mode_changes (session_id, changed_at_ms, mode) VALUES (?, ?, ?)
        """, (session["id"], now, session["display_mode"]))
    return jsonify(ok=True)


@admin.post("/api/admin/end")
def end():
    connection = db()
    with store.transaction(connection, write=True):
        session = require_session(connection, "running")
        store.end_session(connection, session, store.now_ms())
    return jsonify(ok=True)


@admin.put("/api/admin/display")
def display():
    data = body()
    mode = data.get("mode")
    window = data.get("window_seconds")
    if mode not in store.MODES or type(window) is not int or window not in store.WINDOWS:
        abort(400, "表示モードまたは表示範囲が無効です")
    connection = db()
    with store.transaction(connection, write=True):
        session = require_session(connection)
        connection.execute("UPDATE sessions SET display_mode = ?, window_seconds = ? WHERE id = ?",
                           (mode, window, session["id"]))
        if session["status"] == "running" and mode != session["display_mode"]:
            connection.execute("""
                INSERT INTO display_mode_changes (session_id, changed_at_ms, mode) VALUES (?, ?, ?)
            """, (session["id"], store.now_ms(), mode))
    return jsonify(ok=True)


@admin.post("/api/admin/events")
def add_event():
    data = body()
    kind = data.get("kind")
    if kind not in store.EVENTS:
        abort(400, "イベント種別が無効です")
    round_info = string(data.get("round_info", ""), 100, required=False)
    notes = string(data.get("notes", ""), 1000, required=False)
    if kind == "その他" and not notes:
        abort(400, "その他のイベントは備考に内容を入力してください")
    player_id = data.get("player_id")
    connection = db()
    with store.transaction(connection, write=True):
        session = require_session(connection, "running")
        if player_id is not None and (type(player_id) is not int or not any(
            p["id"] == player_id for p in store.players_for(connection, session["id"])
        )):
            abort(400, "プレイヤーが無効です")
        ends_hand = kind in ("ロン", "ツモ")
        if ends_hand:
            if session["hand_complete"]:
                abort(409, "次の局を開始してください")
            if player_id is None:
                abort(400, "和了したプレイヤーを選んでください")
            round_info = store.current_hand(session)["label"]
        now = store.now_ms()
        occurred = data.get("occurred_at_ms", now)
        if type(occurred) is not int or not session["started_at_ms"] <= occurred <= now:
            abort(400, "対局開始から現在までの発生時刻を指定してください")
        connection.execute("""
            INSERT INTO game_events (session_id, player_id, occurred_at_ms, kind, round_info, notes)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (session["id"], player_id, occurred, kind, round_info, notes))
        if ends_hand:
            store.pause_session(connection, session, now, kind, player_id)
    return jsonify(ok=True), 201
