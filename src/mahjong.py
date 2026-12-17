import ipaddress
import json
import math
import sqlite3
import threading
from pathlib import Path

from flask import Flask, abort, g, jsonify, request

if __package__:
    from . import mahjong_store as store
    from .mahjong_admin import admin
else:
    import mahjong_store as store
    from mahjong_admin import admin

WATCH_IDS = store.WATCH_IDS


def create_app(database_path=None):
    app = Flask(__name__, static_folder="mahjong_monitor", static_url_path="/monitor")
    default_path = Path(__file__).resolve().parent.parent / "instance" / "mahjong.sqlite3"
    database_path = default_path if database_path is None else Path(database_path)
    database_path.parent.mkdir(parents=True, exist_ok=True)

    def get_db():
        if "db" not in g:
            g.db = store.connect(database_path)
        return g.db

    app.extensions["mahjong_db"] = get_db

    @app.teardown_appcontext
    def close_db(_error):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    with app.app_context():
        store.initialize(get_db())

    @app.before_request
    def restrict_management():
        if (request.blueprint or "").split(".")[0] == "mahjong_admin" or request.path in {
            "/monitor/admin.html", "/monitor/history.html",
        }:
            try:
                address = ipaddress.ip_address(request.remote_addr or "")
                if not address.is_loopback:
                    abort(403)
            except ValueError:
                abort(403)
            host = request.host.lower()
            local_hosts = ("localhost", "127.0.0.1", "[::1]")
            if not any(host == allowed or host.startswith(allowed + ":") for allowed in local_hosts):
                abort(403)
            # Prevent requests from other websites to the local management API.
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                origin = request.headers.get("Origin")
                if origin and origin != request.host_url.rstrip("/"):
                    abort(403)

    @app.after_request
    def disable_api_cache(response):
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def monitor():
        return app.send_static_file("index.html")

    @app.get("/table")
    def table_monitor():
        return app.send_static_file("table.html")

    def assign_watch():
        db = get_db()
        with store.transaction(db, write=True):
            current = db.execute(
                "SELECT device_id FROM watch_registrations WHERE client_ip = ?",
                (request.remote_addr,),
            ).fetchone()
            if current:
                return current["device_id"]
            occupied = {row["device_id"] for row in db.execute(
                "SELECT device_id FROM watch_registrations"
            )}
            available = next((watch for watch in WATCH_IDS if watch not in occupied), None)
            if available:
                db.execute("INSERT INTO watch_registrations VALUES (?, ?)",
                           (request.remote_addr, available))
            return available

    @app.get("/assign_id")
    @app.post("/register")
    def register_watch():
        device_id = assign_watch()
        if device_id is None:
            return jsonify(status="error", message="接続できるWatchは4台までです"), 403
        if request.path == "/register":
            return jsonify(status="ok", assigned_id=device_id)
        return jsonify(device_id=device_id)

    @app.post("/heart")
    def receive_heart():
        received = store.now_ms()
        payload = request.get_json(force=True, silent=True)
        if not isinstance(payload, dict):
            return jsonify(status="error", message="JSONオブジェクトが必要です"), 400
        device_id = payload.get("device_id")
        data = payload.get("data")
        data = data if isinstance(data, dict) else {}
        bpm = data.get("heartbeat")
        try:
            bpm = float(bpm) if not isinstance(bpm, bool) else None
        except (TypeError, ValueError, OverflowError):
            bpm = None
        if device_id not in WATCH_IDS or bpm is None or not math.isfinite(bpm) or bpm <= 0:
            return jsonify(status="error", message="device_id または heartbeat が無効です"), 400

        acquired = store.watch_time(payload.get("timestamp", data.get("timestamp")))
        if not store.append_heart(get_db(), device_id, bpm, acquired, received):
            return jsonify(status="error", message="管理画面でこのWatchの受信を停止しています"), 403
        return jsonify(status="ok")

    @app.get("/api/live")
    def live():
        db = get_db()
        with store.transaction(db):
            session = store.open_session(db)
            now = store.now_ms()
            devices = store.device_status(db, now)
            by_device = {item["device_id"]: item for item in devices}
            running = session and session["status"] == "running"
            mode = session["display_mode"] if running else "hidden"
            chart_time = (session["paused_at_ms"] or now) if running else now
            players = []
            if session:
                for player in store.players_for(db, session["id"]):
                    public = live_player(db, session, player, by_device[player["device_id"]], mode, chart_time)
                    if running:
                        public["current_wind"] = store.current_wind(player["initial_seat"], session["hand_number"], session["player_count"])
                    players.append(public)
            return jsonify(
                watches=devices, players=players, mode=mode,
                player_count=session["player_count"] if session else len(WATCH_IDS),
                session_name=session["name"] if running else None,
                session_id=session["id"] if running else None,
                hand=store.current_hand(session) if running else None,
                window_seconds=session["window_seconds"] if session else 60,
                server_time_ms=now, graph_time_ms=chart_time, stale_after_ms=store.STALE_MS,
                graph_started_at_ms=session["started_at_ms"] if running else None,
            )

    @app.post("/api/table/events")
    def table_event():
        origin = request.headers.get("Origin")
        if origin and origin != request.host_url.rstrip("/"):
            return jsonify(error="この画面からは記録できません"), 403
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="イベントの入力を確認してください"), 400
        kind = data.get("kind")
        player_id = data.get("player_id")
        discard_id = data.get("discard_player_id")
        session_id = data.get("session_id")
        draw_states = data.get("draw_states")
        if kind not in store.TABLE_EVENTS or type(session_id) is not int:
            return jsonify(error="イベントまたはプレイヤーの指定が無効です"), 400
        db = get_db()
        with store.transaction(db, write=True):
            session = store.open_session(db)
            if not session or session["status"] != "running" or session["id"] != session_id:
                return jsonify(error="現在の対局には記録できません"), 409
            hand = store.current_hand(session)
            if (hand["complete"] or data.get("hand_label") not in (None, hand["label"])
                    or data.get("hand_started_at_ms") not in (None, hand["started_at_ms"])):
                return jsonify(error="次の局を開始してください"), 409
            player_ids = {player["id"] for player in store.players_for(db, session_id)}
            if kind == "流局":
                if player_id is not None or discard_id is not None:
                    return jsonify(error="流局に発生者や捨て牌の指定は不要です"), 400
                if (not isinstance(draw_states, dict)
                        or draw_states.keys() != {str(item) for item in player_ids}
                        or any(value not in store.DRAW_STATES for value in draw_states.values())):
                    return jsonify(error="参加者全員のテンパイ・ノーテンを選んでください"), 400
            else:
                if type(player_id) is not int or player_id not in player_ids:
                    return jsonify(error="プレイヤーが現在の対局に参加していません"), 400
                if draw_states is not None:
                    return jsonify(error="テンパイ・ノーテンは流局時に指定してください"), 400
                if kind == "ロン":
                    if type(discard_id) is not int or discard_id == player_id or discard_id not in player_ids:
                        return jsonify(error="捨て牌を出したプレイヤーを選んでください"), 400
                elif discard_id is not None:
                    return jsonify(error="捨て牌を出したプレイヤーはロンのときに指定できます"), 400
            now = store.now_ms()
            db.execute("""
                INSERT INTO game_events
                    (session_id, player_id, discard_player_id, occurred_at_ms, kind, round_info, notes, draw_states)
                VALUES (?, ?, ?, ?, ?, ?, '', ?)
            """, (session_id, player_id, discard_id, now, kind, hand["label"],
                  json.dumps(draw_states, ensure_ascii=False) if draw_states else None))
            hand_ended = kind != "リーチ"
            ended = hand_ended and store.pause_session(db, session, now, kind, player_id, draw_states)
        return jsonify(ok=True, ended=ended, hand_ended=hand_ended), 201

    @app.post("/api/table/hand")
    def table_hand():
        origin = request.headers.get("Origin")
        if origin and origin != request.host_url.rstrip("/"):
            return jsonify(error="この画面からは記録できません"), 403
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="局と本場を指定してください"), 400
        db = get_db()
        with store.transaction(db, write=True):
            session = store.open_session(db)
            if not session or session["status"] != "running" or session["id"] != data.get("session_id"):
                return jsonify(error="現在の対局には記録できません"), 409
            hand = store.current_hand(session)
            if not hand["complete"] or hand["paused_at_ms"] != data.get("paused_at_ms"):
                return jsonify(error="局の終了を確認してから対局を開始してください"), 409
            number = session["next_hand_number"]
            honba = session["next_honba"]
            if number is None:
                return jsonify(error="開始できる次局がありません"), 409
            now = store.now_ms()
            db.execute("""
                UPDATE sessions SET hand_number = ?, honba = ?, hand_complete = 0,
                    paused_at_ms = NULL, hand_started_at_ms = ?,
                    next_hand_number = NULL, next_honba = NULL WHERE id = ?
            """, (number, honba, now, session["id"]))
            db.execute("""
                INSERT INTO game_events (session_id, occurred_at_ms, kind, round_info, notes)
                VALUES (?, ?, '局の開始', ?, '')
            """, (session["id"], now, store.hand_label(number, honba, session["player_count"])))
        return jsonify(ok=True)

    app.register_blueprint(admin)
    return app


def live_player(db, session, player, device, mode, now):
    public = {**device, **{key: player[key] for key in ("id", "slot", "name", "initial_seat")}}
    if mode == "hidden":
        return public
    rows = db.execute("""
        SELECT received_at_ms, bpm FROM heart_rates
        WHERE session_id = ? AND player_id = ? AND received_at_ms >= ?
        ORDER BY received_at_ms, id
    """, (player["session_id"], player["id"], now - 135_000)).fetchall()
    latest = rows[-1] if rows and now - rows[-1]["received_at_ms"] < store.STALE_MS else None
    if device["blocked"]:
        latest = None
    bpm = latest["bpm"] if latest else None
    baseline = player["baseline_bpm"]
    if mode in ("all", "absolute"):
        public["bpm"] = bpm
    if mode in ("all", "difference"):
        public["difference"] = bpm - baseline if bpm is not None and baseline is not None else None
    if mode in ("all", "graph"):
        public["points"] = live_graph_points(db, session, player, rows, now)
    if mode == "all":
        public["baseline_bpm"] = baseline
        public["change_10s"] = None
        if latest:
            target = latest["received_at_ms"] - 10_000
            previous_time = latest["received_at_ms"]
            for row in reversed(rows[:-1]):
                timestamp = row["received_at_ms"]
                if previous_time - timestamp >= store.STALE_MS:
                    break
                if timestamp <= target:
                    if target - timestamp <= 5000:
                        public["change_10s"] = bpm - row["bpm"]
                    break
                previous_time = timestamp
    return public


def live_graph_points(db, session, player, rows, now):
    start = session["started_at_ms"]
    last = (now - start) // 1000
    first = max(0, last - 120)
    fills = db.execute("""
        SELECT elapsed_seconds, bpm FROM heart_rate_fills
        WHERE session_id = ? AND player_id = ? AND elapsed_seconds BETWEEN ? AND ?
    """, (session["id"], player["id"], first, last))
    seconds = {row["elapsed_seconds"]: (row["bpm"], True) for row in fills}
    for row in rows:
        second = (row["received_at_ms"] - start) // 1000
        if first <= second <= last:
            seconds[second] = (row["bpm"], False)

    if not session["hand_complete"]:
        # Preview seconds the one-second storage worker has not closed yet.
        hand_start = session["hand_started_at_ms"] or start
        tail = max(first, session["fill_cursor"], (hand_start - start + 999) // 1000)
        if tail <= last:
            previous = db.execute("""
                SELECT bpm FROM heart_rates
                WHERE session_id = ? AND player_id = ? AND received_at_ms < ?
                ORDER BY received_at_ms DESC, id DESC LIMIT 1
            """, (session["id"], player["id"], start + tail * 1000)).fetchone()
            bpm = previous["bpm"] if previous else player["baseline_bpm"]
            for second in range(tail, last + 1):
                if second in seconds:
                    bpm = seconds[second][0]
                elif bpm is not None:
                    seconds[second] = (bpm, True)

    return [[start + second * 1000, *seconds[second]] for second in sorted(seconds)]


def fill_each_second(app):
    delay = threading.Event()
    while not delay.wait(1):
        try:
            with app.app_context():
                db = app.extensions["mahjong_db"]()
                session = store.open_session(db)
                if session and session["status"] == "running":
                    with store.transaction(db, write=True):
                        session = store.open_session(db)
                        if session and session["status"] == "running" and not session["hand_complete"]:
                            store.save_filled_seconds(db, session, store.now_ms())
        except sqlite3.Error:
            app.logger.exception("心拍数の補填保存に失敗しました")


if __name__ == "__main__":
    app = create_app()
    threading.Thread(target=fill_each_second, args=(app,), daemon=True).start()
    print("対局管理 http://localhost:8080/admin", flush=True)
    app.run(host="0.0.0.0", port=8080)
