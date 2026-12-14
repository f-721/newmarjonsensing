import csv
import io
import json
from statistics import fmean, pstdev

from flask import Blueprint, Response, abort, current_app, jsonify, request

if __package__:
    from . import mahjong_store as store
else:
    import mahjong_store as store

history = Blueprint("history", __name__)


def db():
    return current_app.extensions["mahjong_db"]()


def ended_session(connection, session_id):
    session = connection.execute(
        "SELECT * FROM sessions WHERE id = ? AND status = 'ended'", (session_id,)
    ).fetchone()
    if session is None:
        abort(404, "終了した対局が見つかりません")
    return dict(session)


def samples_for(connection, session_id):
    return [dict(row) for row in connection.execute(
        "SELECT * FROM heart_rates WHERE session_id = ? ORDER BY received_at_ms, id", (session_id,)
    )]


def related(connection, table, order, session_id):
    # Table and ordering are internal constants supplied by the history routes.
    return [dict(row) for row in connection.execute(
        f"SELECT * FROM {table} WHERE session_id = ? ORDER BY {order}, id", (session_id,)
    )]


@history.get("/api/history")
def list_sessions():
    return jsonify(sessions=[dict(row) for row in db().execute("""
        SELECT * FROM sessions WHERE status = 'ended' ORDER BY started_at_ms DESC, id DESC
    """)])


@history.get("/api/history/<int:session_id>")
def detail(session_id):
    connection = db()
    with store.transaction(connection):
        session = ended_session(connection, session_id)
        players = store.players_for(connection, session_id)
        points = {player["id"]: [] for player in players}
        for row in samples_for(connection, session_id):
            points[row["player_id"]].append([row["received_at_ms"], row["bpm"]])
        for player in players:
            series = points[player["id"]]
            values = [point[1] for point in series]
            baseline = player["baseline_bpm"]
            player.update(
                points=series,
                average=fmean(values) if values else None,
                minimum=min(values) if values else None,
                maximum=max(values) if values else None,
                standard_deviation=pstdev(values) if values else None,
                max_baseline_change=max(abs(bpm - baseline) for bpm in values)
                if values and baseline is not None else None,
            )
        events = related(connection, "game_events", "occurred_at_ms", session_id)
        for event in events:
            event["draw_states"] = json.loads(event["draw_states"]) if event["draw_states"] else None
        return jsonify(
            session=session, players=players, events=events,
            display_changes=related(connection, "display_mode_changes", "changed_at_ms", session_id),
        )


@history.delete("/api/history/<int:session_id>")
def delete_session(session_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or payload.get("confirm") is not True:
        abort(400, "削除の確認が必要です")
    connection = db()
    with store.transaction(connection, write=True):
        ended_session(connection, session_id)
        connection.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
    return jsonify(ok=True)


def aligned_rows(session, players, samples, fills=None):
    start = session["started_at_ms"]
    end = session["ended_at_ms"]
    slots = {player["id"]: player["slot"] - 1 for player in players}
    baselines = {player["slot"] - 1: player["baseline_bpm"] for player in players}
    buckets = {}
    sources = {}
    if fills is not None:
        for sample in fills:
            second = sample["elapsed_seconds"]
            slot = slots[sample["player_id"]]
            buckets.setdefault(second, [None] * 4)[slot] = sample["bpm"]
            sources.setdefault(second, [None] * 4)[slot] = "filled"
    for sample in samples:
        second = (sample["received_at_ms"] - start) // 1000
        if 0 <= second <= (end - start) // 1000:
            values = buckets.setdefault(second, [None] * 4)
            slot = slots[sample["player_id"]]
            values[slot] = sample["bpm"]
            if fills is not None:
                sources.setdefault(second, [None] * 4)[slot] = "measured"
    for second in range((end - start) // 1000 + 1):
        values = buckets.get(second, [None] * 4)
        differences = [
            bpm - baselines[index] if bpm is not None and baselines.get(index) is not None else None
            for index, bpm in enumerate(values)
        ]
        row = [store.iso_time(start + second * 1000), second, *values, *differences]
        if fills is not None:
            row.extend(sources.get(second, [None] * 4))
        yield row


CSV_COLUMNS = {
    "heart_rates": ("id", "session_id", "player_id", "device_id", "acquired_at_ms", "received_at_ms", "bpm"),
    "filled": ("session_id", "player_id", "elapsed_seconds", "filled_at_ms", "source_sample_id", "bpm"),
    "baseline": ("player_id", "elapsed_seconds", "sampled_at_ms", "source_sample_id", "bpm", "filled"),
    "players": ("id", "session_id", "slot", "device_id", "name", "initial_seat", "baseline_bpm"),
    "sessions": ("id", "name", "format", "status", "started_at_ms", "ended_at_ms", "display_mode",
                 "window_seconds", "baseline_started_at_ms", "baseline_duration_seconds", "player_count"),
    "game_events": ("id", "session_id", "player_id", "occurred_at_ms", "kind", "round_info", "notes", "discard_player_id", "draw_states"),
    "display_modes": ("id", "session_id", "changed_at_ms", "mode"),
}


def csv_value(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


@history.get("/api/history/<int:session_id>/csv/<kind>")
def download_csv(session_id, kind):
    if kind not in CSV_COLUMNS and kind not in ("aligned", "aligned_filled"):
        abort(404)
    connection = db()
    with store.transaction(connection):
        session = ended_session(connection, session_id)
        output = io.StringIO()
        writer = csv.writer(output)
        if kind in ("aligned", "aligned_filled"):
            columns = ["timestamp", "elapsed_seconds", *[f"player_{i}" for i in range(1, 5)],
                       *[f"player_{i}_diff" for i in range(1, 5)]]
            fills = None
            if kind == "aligned_filled":
                columns.extend(f"player_{i}_source" for i in range(1, 5))
                fills = connection.execute(
                    "SELECT * FROM heart_rate_fills WHERE session_id = ?", (session_id,)
                )
            writer.writerow(columns)
            writer.writerows(aligned_rows(session, store.players_for(connection, session_id),
                                         samples_for(connection, session_id), fills))
        else:
            columns = CSV_COLUMNS[kind]
            if kind == "heart_rates":
                rows = samples_for(connection, session_id)
            elif kind == "filled":
                rows = connection.execute("""
                    SELECT * FROM heart_rate_fills WHERE session_id = ?
                    ORDER BY elapsed_seconds, player_id
                """, (session_id,))
            elif kind == "baseline":
                rows = connection.execute("""
                    SELECT baseline_samples.* FROM baseline_samples JOIN players
                    ON players.id = baseline_samples.player_id WHERE players.session_id = ?
                    ORDER BY elapsed_seconds, players.slot
                """, (session_id,))
            elif kind == "players":
                rows = store.players_for(connection, session_id)
            elif kind == "sessions":
                rows = [session]
            elif kind == "game_events":
                rows = related(connection, "game_events", "occurred_at_ms", session_id)
            else:
                rows = related(connection, "display_mode_changes", "changed_at_ms", session_id)
            writer.writerow(columns)
            writer.writerows([csv_value(row[column]) for column in columns] for row in rows)
    return Response("\ufeff" + output.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="mahjong-{session_id}-{kind}.csv"'})
