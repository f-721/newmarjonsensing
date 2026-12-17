import json
import math
import sqlite3
import time
from datetime import datetime, timezone
from contextlib import contextmanager

WATCH_IDS = tuple(f"watch{number}" for number in range(1, 5))
SEATS = ("東", "南", "西", "北")
HAND_CYCLES = {"東風戦": 1, "半荘戦": 2}
FORMATS = ("東風戦", "半荘戦", "その他")
MODES = ("hidden", "absolute", "difference", "graph", "all")
TABLE_EVENTS = ("リーチ", "ツモ", "ロン", "流局")
DRAW_STATES = ("テンパイ", "ノーテン")
EVENTS = ("局の開始", "局の終了", "リーチ", "ツモ", "ロン", "放銃", "流局", "ポン", "チー", "カン", "その他")
WINDOWS = (30, 60, 120)
STALE_MS = 15_000
DEFAULT_BASELINE_SECONDS = 10
BASELINE_SEED_MAX_AGE_MS = 300_000


def now_ms():
    return time.time_ns() // 1_000_000


def iso_time(ms):
    if ms is not None:
        return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="milliseconds")


def watch_time(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        if isinstance(value, str):
            try:
                date = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if date.tzinfo is not None:
                    return int(date.timestamp() * 1000)
            except (ValueError, OverflowError, OSError):
                pass
        return None
    if math.isfinite(number) and 0 < number < 253402300800000:
        return int(number * 1000 if number < 100000000000 else number)
    return None


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


@contextmanager
def transaction(db, write=False):
    with db:
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield


def initialize(db):
    db.execute("PRAGMA journal_mode = WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            format TEXT NOT NULL,
            player_count INTEGER NOT NULL DEFAULT 4 CHECK(player_count IN (3, 4)),
            status TEXT NOT NULL CHECK(status IN ('draft', 'running', 'ended')),
            started_at_ms INTEGER,
            ended_at_ms INTEGER,
            display_mode TEXT NOT NULL,
            window_seconds INTEGER NOT NULL DEFAULT 60,
            baseline_started_at_ms INTEGER,
            baseline_duration_seconds INTEGER NOT NULL DEFAULT 10,
            hand_number INTEGER NOT NULL DEFAULT 1,
            honba INTEGER NOT NULL DEFAULT 0,
            hand_complete INTEGER NOT NULL DEFAULT 0,
            hand_started_at_ms INTEGER,
            paused_at_ms INTEGER,
            next_hand_number INTEGER,
            next_honba INTEGER,
            fill_cursor INTEGER NOT NULL DEFAULT 0
        );
        CREATE UNIQUE INDEX IF NOT EXISTS one_open_session ON sessions ((1)) WHERE status != 'ended';
        CREATE TABLE IF NOT EXISTS players (
            id INTEGER PRIMARY KEY,
            session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            slot INTEGER NOT NULL CHECK(slot BETWEEN 1 AND 4),
            device_id TEXT NOT NULL,
            name TEXT NOT NULL,
            initial_seat TEXT NOT NULL,
            baseline_bpm REAL,
            UNIQUE(session_id, slot),
            UNIQUE(session_id, device_id),
            UNIQUE(session_id, initial_seat)
        );
        CREATE TABLE IF NOT EXISTS heart_rates (
            id INTEGER PRIMARY KEY,
            session_id INTEGER REFERENCES sessions(id) ON DELETE CASCADE,
            player_id INTEGER REFERENCES players(id) ON DELETE CASCADE,
            device_id TEXT NOT NULL,
            acquired_at_ms INTEGER,
            received_at_ms INTEGER NOT NULL,
            bpm REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS heart_device_time ON heart_rates(device_id, received_at_ms, id);
        CREATE INDEX IF NOT EXISTS heart_session_time ON heart_rates(session_id, received_at_ms, id);
        CREATE INDEX IF NOT EXISTS heart_player_time ON heart_rates(session_id, player_id, received_at_ms, id);
        CREATE TABLE IF NOT EXISTS heart_rate_fills (
            session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
            elapsed_seconds INTEGER NOT NULL,
            filled_at_ms INTEGER NOT NULL,
            source_sample_id INTEGER NOT NULL REFERENCES heart_rates(id) ON DELETE CASCADE,
            bpm REAL NOT NULL,
            PRIMARY KEY (session_id, player_id, elapsed_seconds)
        );
        CREATE TABLE IF NOT EXISTS baseline_samples (
            player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
            elapsed_seconds INTEGER NOT NULL,
            sampled_at_ms INTEGER NOT NULL,
            source_sample_id INTEGER NOT NULL REFERENCES heart_rates(id),
            bpm REAL NOT NULL,
            filled INTEGER NOT NULL,
            PRIMARY KEY (player_id, elapsed_seconds)
        );
        CREATE TABLE IF NOT EXISTS display_mode_changes (
            id INTEGER PRIMARY KEY,
            session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            changed_at_ms INTEGER NOT NULL,
            mode TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS game_events (
            id INTEGER PRIMARY KEY,
            session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            player_id INTEGER REFERENCES players(id) ON DELETE CASCADE,
            discard_player_id INTEGER REFERENCES players(id) ON DELETE CASCADE,
            draw_states TEXT,
            occurred_at_ms INTEGER NOT NULL,
            kind TEXT NOT NULL,
            round_info TEXT NOT NULL,
            notes TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS watch_registrations (
            client_ip TEXT PRIMARY KEY,
            device_id TEXT NOT NULL UNIQUE
        );
        CREATE TABLE IF NOT EXISTS watch_reception (
            device_id TEXT PRIMARY KEY,
            blocked INTEGER NOT NULL CHECK(blocked IN (0, 1)),
            changed_at_ms INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS migrations (name TEXT PRIMARY KEY);
    """)
    with transaction(db, write=True):
        if db.execute("INSERT OR IGNORE INTO migrations VALUES ('baseline_default_10')").rowcount:
            db.execute("""
                UPDATE sessions SET baseline_duration_seconds = ?
                WHERE status = 'draft' AND baseline_started_at_ms IS NULL AND baseline_duration_seconds = 60
            """, (DEFAULT_BASELINE_SECONDS,))
        session_columns = {row["name"] for row in db.execute("PRAGMA table_info(sessions)")}
        for name, default in (("player_count", 4), ("hand_number", 1), ("honba", 0), ("hand_complete", 0), ("fill_cursor", 0)):
            if name not in session_columns:
                db.execute(f"ALTER TABLE sessions ADD COLUMN {name} INTEGER NOT NULL DEFAULT {default}")
        for name in ("hand_started_at_ms", "paused_at_ms", "next_hand_number", "next_honba"):
            if name not in session_columns:
                db.execute(f"ALTER TABLE sessions ADD COLUMN {name} INTEGER")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(game_events)")}
        if "discard_player_id" not in columns:
            db.execute("""
                ALTER TABLE game_events ADD COLUMN discard_player_id
                INTEGER REFERENCES players(id) ON DELETE CASCADE
            """)
        if "draw_states" not in columns:
            db.execute("ALTER TABLE game_events ADD COLUMN draw_states TEXT")
        if "next_hand_number" not in session_columns:
            paused = db.execute("SELECT * FROM sessions WHERE status = 'running' AND hand_complete").fetchone()
            if paused:
                result = db.execute("""
                    SELECT * FROM game_events WHERE session_id = ? AND kind IN ('ロン', 'ツモ', '流局')
                    ORDER BY id DESC LIMIT 1
                """, (paused["id"],)).fetchone()
                if result and (result["kind"] != "流局" or result["draw_states"]):
                    draw_states = json.loads(result["draw_states"]) if result["draw_states"] else None
                    pause_session(db, paused, paused["paused_at_ms"] or result["occurred_at_ms"],
                                  result["kind"], result["player_id"], draw_states)
                else:
                    db.execute("""
                        UPDATE sessions SET next_hand_number = hand_number, next_honba = honba WHERE id = ?
                    """, (paused["id"],))
        has_old_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='heart_samples'"
        ).fetchone()
        if has_old_table and db.execute(
            "INSERT OR IGNORE INTO migrations VALUES ('heart_samples_v1')"
        ).rowcount:
            db.execute("""
                INSERT INTO heart_rates (device_id, received_at_ms, bpm)
                SELECT device_id, received_at_ms, bpm FROM heart_samples ORDER BY id
            """)


def open_session(db):
    return db.execute("SELECT * FROM sessions WHERE status != 'ended'").fetchone()


def hand_label(hand, honba, player_count=4):
    wind = "東" if hand <= player_count else "南"
    number = (hand - 1) % player_count + 1
    return f"{wind}{number}局" + (f" {honba}本場" if honba else "")


def current_hand(session):
    hand = session["hand_number"]
    honba = session["honba"]
    return {
        "number": hand, "honba": honba, "complete": bool(session["hand_complete"]),
        "label": hand_label(hand, honba, session["player_count"]),
        "next_label": hand_label(session["next_hand_number"], session["next_honba"], session["player_count"])
        if session["next_hand_number"] is not None else None,
        "started_at_ms": session["hand_started_at_ms"] or session["started_at_ms"],
        "paused_at_ms": session["paused_at_ms"],
    }


def players_for(db, session_id):
    return [dict(row) for row in db.execute(
        "SELECT * FROM players WHERE session_id = ? ORDER BY slot", (session_id,)
    )]


def set_watch_reception(db, device_id, blocked, now):
    db.execute("""
        INSERT INTO watch_reception (device_id, blocked, changed_at_ms) VALUES (?, ?, ?)
        ON CONFLICT (device_id) DO UPDATE SET blocked = excluded.blocked,
            changed_at_ms = excluded.changed_at_ms
        WHERE watch_reception.blocked != excluded.blocked
    """, (device_id, blocked, now))


def append_heart(db, device_id, bpm, acquired_ms, received_ms):
    with transaction(db, write=True):
        reception = db.execute(
            "SELECT blocked, changed_at_ms FROM watch_reception WHERE device_id = ?", (device_id,)
        ).fetchone()
        if reception and (reception["blocked"] or received_ms < reception["changed_at_ms"]):
            return False
        session = open_session(db)
        player = None
        if (session and session["status"] == "running" and not session["hand_complete"]
                and received_ms >= (session["hand_started_at_ms"] or session["started_at_ms"])):
            player = db.execute(
                "SELECT id FROM players WHERE session_id = ? AND device_id = ?",
                (session["id"], device_id),
            ).fetchone()
        db.execute("""
            INSERT INTO heart_rates (session_id, player_id, device_id, acquired_at_ms, received_at_ms, bpm)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (session["id"] if player else None, player["id"] if player else None,
              device_id, acquired_ms, received_ms, bpm))

        if player:
            db.execute("""
                DELETE FROM heart_rate_fills
                WHERE session_id = ? AND player_id = ? AND elapsed_seconds = ?
            """, (session["id"], player["id"], (received_ms - session["started_at_ms"]) // 1000))
        return True


def save_filled_seconds(db, session, now):
    if session["hand_complete"]:
        return
    start = session["started_at_ms"]
    hand_start = session["hand_started_at_ms"] or start
    stop = (now - start) // 1000
    first = max((hand_start - start + 999) // 1000, min(session["fill_cursor"], stop - 15))
    if stop <= first:
        return
    earliest = start + first * 1000
    complete_until = start + stop * 1000
    for player in players_for(db, session["id"]):
        samples = db.execute("""
            SELECT id, received_at_ms, bpm FROM heart_rates
            WHERE session_id = ? AND player_id = ? AND received_at_ms >= ? AND received_at_ms < ?
            ORDER BY received_at_ms, id
        """, (session["id"], player["id"], earliest, complete_until)).fetchall()
        by_second = {(row["received_at_ms"] - start) // 1000: row for row in samples}
        previous = db.execute("""
            SELECT id, bpm FROM heart_rates
            WHERE session_id = ? AND player_id = ? AND received_at_ms < ?
            ORDER BY received_at_ms DESC, id DESC LIMIT 1
        """, (session["id"], player["id"], earliest)).fetchone()
        if previous is None:
            previous = db.execute("""
                SELECT source_sample_id AS id, bpm FROM baseline_samples WHERE player_id = ?
                ORDER BY elapsed_seconds DESC LIMIT 1
            """, (player["id"],)).fetchone()
        fills = []
        for second in range(first, stop):
            if second in by_second:
                previous = by_second[second]
            elif previous is not None:
                fills.append((session["id"], player["id"], second, start + second * 1000,
                              previous["id"], previous["bpm"]))
        db.executemany("""
            INSERT INTO heart_rate_fills
                (session_id, player_id, elapsed_seconds, filled_at_ms, source_sample_id, bpm)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (session_id, player_id, elapsed_seconds) DO UPDATE SET
                source_sample_id = excluded.source_sample_id, bpm = excluded.bpm
            WHERE heart_rate_fills.source_sample_id != excluded.source_sample_id
        """, fills)

    db.execute("UPDATE sessions SET fill_cursor = ? WHERE id = ?", (stop, session["id"]))


def current_wind(initial_seat, hand_number, player_count=4):
    return SEATS[(SEATS.index(initial_seat) - (hand_number - 1)) % player_count]


def pause_session(db, session, now, kind, winner_id, draw_states=None):
    save_filled_seconds(db, session, now)
    number = session["hand_number"]
    dealer = next(player for player in players_for(db, session["id"])
                  if current_wind(player["initial_seat"], number, session["player_count"]) == "東")
    draw = kind == "流局"
    repeats = draw_states[str(dealer["id"])] == "テンパイ" if draw else winner_id == dealer["id"]
    next_number = number if repeats else number + 1
    next_honba = session["honba"] + 1 if draw or repeats else 0
    cycles = HAND_CYCLES.get(session["format"])
    limit = cycles * session["player_count"] if cycles else 1
    ended = next_number > limit
    db.execute("""
        UPDATE sessions SET hand_complete = 1, paused_at_ms = ?,
            next_hand_number = ?, next_honba = ? WHERE id = ?
    """, (now, None if ended else next_number, None if ended else next_honba, session["id"]))
    if ended:
        db.execute("UPDATE sessions SET ended_at_ms = ?, status = 'ended' WHERE id = ?",
                   (now, session["id"]))
    return ended


def end_session(db, session, now):
    save_filled_seconds(db, session, now)
    db.execute("UPDATE sessions SET ended_at_ms = ?, status = 'ended' WHERE id = ?",
               (now, session["id"]))


def device_status(db, now, include_bpm=False):
    result = []
    controls = {row["device_id"]: row for row in db.execute("SELECT * FROM watch_reception")}
    for device_id in WATCH_IDS:
        control = controls.get(device_id)
        blocked = bool(control and control["blocked"])
        latest = db.execute("""
            SELECT bpm, received_at_ms FROM heart_rates WHERE device_id = ?
            ORDER BY received_at_ms DESC, id DESC LIMIT 1
        """, (device_id,)).fetchone()
        received = latest["received_at_ms"] if latest else None
        device = {
            "device_id": device_id,
            "received_at_ms": received,
            "blocked": blocked,
            "connected": not blocked and received is not None and now - received < STALE_MS
            and (control is None or received >= control["changed_at_ms"]),
        }
        if include_bpm:
            device["bpm"] = latest["bpm"] if device["connected"] else None
        result.append(device)
    return result


def baseline_seconds(db, device, start, stop):
    previous = db.execute("""
        SELECT id, bpm FROM heart_rates
        WHERE device_id = ? AND session_id IS NULL AND received_at_ms >= ? AND received_at_ms < ?
        ORDER BY received_at_ms DESC, id DESC LIMIT 1
    """, (device, start - BASELINE_SEED_MAX_AGE_MS, start)).fetchone()
    samples = db.execute("""
        SELECT id, bpm, received_at_ms FROM heart_rates
        WHERE device_id = ? AND session_id IS NULL AND received_at_ms >= ? AND received_at_ms < ?
        ORDER BY received_at_ms, id
    """, (device, start, start + stop * 1000))
    by_second = {(row["received_at_ms"] - start) // 1000: row for row in samples}
    if previous is None:
        previous = next(iter(by_second.values()), None)
    for second in range(stop):
        real = by_second.get(second)
        if real is not None:
            previous = real
        if previous is not None:
            yield (second, start + second * 1000, previous["id"], previous["bpm"], int(real is None))


def baseline_result(db, session, players, now, capture=False):
    start = session["baseline_started_at_ms"]
    if start is None:
        return None
    duration = session["baseline_duration_seconds"]
    elapsed = max(0, min(now - start, duration * 1000))
    complete = elapsed == duration * 1000
    result = {"progress": elapsed / (duration * 1000), "complete": complete, "duration": duration, "players": []}
    for player in players:
        if session["status"] == "draft":
            seconds = list(baseline_seconds(db, player["device_id"], start, elapsed // 1000))
            count = len(seconds)
            filled = sum(row[4] for row in seconds)
            bpm = math.fsum(row[3] for row in seconds) / duration if complete and count == duration else None
        else:
            counts = db.execute("""
                SELECT COUNT(*) AS count, COALESCE(SUM(filled), 0) AS filled
                FROM baseline_samples WHERE player_id = ?
            """, (player["id"],)).fetchone()
            count, filled = counts["count"], counts["filled"]
            bpm = player["baseline_bpm"]
        values = {"id": player["id"], "count": count, "filled": filled, "bpm": bpm}
        if capture and session["status"] == "draft":
            values["seconds"] = seconds
        result["players"].append(values)
    return result


def persist_baselines(db, result):
    for player in result["players"]:
        db.execute("UPDATE players SET baseline_bpm = ? WHERE id = ?", (player["bpm"], player["id"]))
        db.executemany("""
            INSERT INTO baseline_samples
                (player_id, elapsed_seconds, sampled_at_ms, source_sample_id, bpm, filled)
            VALUES (?, ?, ?, ?, ?, ?)
        """, [(player["id"], *second) for second in player["seconds"]])
