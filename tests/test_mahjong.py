import csv
import io
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src import mahjong
from src import mahjong_store as store


class MahjongTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.sqlite3"
        self.app = mahjong.create_app(self.path)
        self.client = self.app.test_client()
        self.time = 1_800_000_000_000
        timer = patch.object(store, "now_ms", lambda: self.time)
        timer.start()
        self.addCleanup(timer.stop)
        self.players = [
            {"name": f"参加者{i}", "device_id": device, "initial_seat": seat}
            for i, (device, seat) in enumerate(zip(store.WATCH_IDS, store.SEATS), 1)
        ]

    def send(self, device, bpm=70, timestamp=None):
        with self.app.test_client() as client:
            payload = {"device_id": device, "data": {"heartbeat": bpm}}
            if timestamp is not None:
                payload["timestamp"] = timestamp
            response = client.post("/heart", json=payload)
            self.assertEqual(response.json, {"status": "ok"})

    def prepare(self, format_name="その他"):
        response = self.client.put("/api/admin/session", json={
            "name": "対局A", "format": format_name, "players": self.players,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.post("/api/admin/baseline", json={}).status_code, 200)
        return response.json["id"]

    def set_mode(self, mode):
        response = self.client.put("/api/admin/display", json={"mode": mode, "window_seconds": 30})
        self.assertEqual(response.status_code, 200)

    def test_watch_contract_and_concurrent_writes(self):
        for i, device in enumerate(store.WATCH_IDS, 1):
            ip = {"REMOTE_ADDR": f"192.168.0.{i}"}
            self.assertEqual(self.client.get("/assign_id", environ_overrides=ip).json, {"device_id": device})
            self.assertEqual(self.client.post("/register", environ_overrides=ip).json,
                             {"status": "ok", "assigned_id": device})
        self.assertEqual(self.client.get("/assign_id").status_code, 403)
        work = [(device, 70 + i) for device in store.WATCH_IDS for i in range(15)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda data: self.send(*data), work))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM heart_rates").fetchone()[0], 60)
        for bpm in (True, -1, "nan", None):
            self.assertEqual(self.client.post("/heart", json={
                "device_id": "watch1", "data": {"heartbeat": bpm},
            }).status_code, 400)
        for url in ("/", "/table", "/monitor/table.css", "/monitor/vendor/chart.min.js", "/admin", "/history"):
            with self.client.get(url) as response:
                self.assertEqual(response.status_code, 200)

    def test_session_baseline_modes_events_history_and_csv(self):
        session = self.prepare()
        self.assertEqual(self.client.post("/api/admin/start").status_code, 409)
        self.time += 5000
        for device in store.WATCH_IDS[:-1]:
            self.send(device, 60)
        self.time += 5000
        self.assertEqual(self.client.post("/api/admin/start").status_code, 409)
        self.assertEqual(self.client.post("/api/admin/baseline", json={"duration_seconds": 2}).status_code, 200)
        self.time += 500
        for device in store.WATCH_IDS:
            self.send(device, 60)
            self.send(device, 62)
        self.time += 1600
        self.set_mode("hidden")
        self.assertEqual(self.client.post("/api/admin/start").status_code, 200)
        started = self.time
        watch_time = "2026-01-05T10:50:00+09:00"
        self.send("watch1", 70, watch_time)
        for device in store.WATCH_IDS[1:]:
            self.send(device, 72)
        public = self.client.get("/api/live").json
        self.assertEqual(public["mode"], "hidden")
        self.assertNotIn("bpm", public["players"][0])
        self.assertNotIn("points", public["players"][0])
        self.time += 10_000
        self.send("watch1", 80)
        expected_fields = {
            "absolute": {"bpm"}, "difference": {"difference"}, "graph": {"points"},
            "all": {"bpm", "difference", "points", "baseline_bpm", "change_10s"},
        }
        all_fields = expected_fields["all"]
        for mode, fields in expected_fields.items():
            self.set_mode(mode)
            player = self.client.get("/api/live").json["players"][0]
            self.assertEqual(all_fields & player.keys(), fields)
        self.assertEqual(player["change_10s"], 10)
        self.assertEqual(player["difference"], 18)
        player_id = self.client.get("/api/admin/state").json["players"][0]["id"]
        event = self.client.post("/api/admin/events", json={
            "kind": "リーチ", "player_id": player_id, "round_info": "東1局",
            "occurred_at_ms": started + 7000,
        })
        self.assertEqual(event.status_code, 201)
        self.time += 16_000
        player = self.client.get("/api/live").json["players"][0]
        self.assertFalse(player["connected"])
        self.assertIsNone(player["bpm"])
        self.send("watch1", 68)
        player = self.client.get("/api/live").json["players"][0]
        self.assertTrue(player["connected"])
        self.assertIsNone(player["change_10s"])
        self.assertEqual(self.client.post("/api/admin/end").status_code, 200)
        self.time += 1000
        self.send("watch1", 65)
        rebuilt = mahjong.create_app(self.path).test_client()
        self.assertEqual(rebuilt.get("/api/admin/state").json["devices"][0]["bpm"], 65)
        path = f"/api/history/{session}"
        result = rebuilt.get(path).json
        self.assertEqual(result["players"][0]["baseline_bpm"], 62)
        self.assertEqual(result["players"][0]["max_baseline_change"], 18)
        self.assertEqual(result["players"][0]["average"], (70 + 80 + 68) / 3)
        self.assertEqual(result["events"][0]["occurred_at_ms"], started + 7000)
        self.assertEqual([item["mode"] for item in result["display_changes"]],
                         ["hidden", "absolute", "difference", "graph", "all"])

        def read_csv(kind):
            response = rebuilt.get(f"{path}/csv/{kind}")
            self.assertEqual(response.status_code, 200)
            return list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))

        aligned = read_csv("aligned")
        self.assertEqual(aligned[0]["player_1_diff"], "8.0")
        self.assertEqual(aligned[1]["player_1"], "")
        self.assertEqual(aligned[10]["player_1"], "80.0")
        samples = read_csv("heart_rates")
        self.assertEqual(len(samples), 6)
        self.assertEqual(samples[0]["acquired_at_ms"], str(store.watch_time(watch_time)))
        self.assertEqual(samples[0]["received_at_ms"], str(started))
        self.assertEqual(samples[-1]["acquired_at_ms"], "")
        for kind in ("players", "sessions", "game_events", "display_modes"):
            self.assertTrue(read_csv(kind))
        self.assertEqual(rebuilt.get(path, environ_overrides={"REMOTE_ADDR": "192.168.0.8"}).status_code, 403)
        self.assertEqual(rebuilt.delete(path).status_code, 400)
        self.assertEqual(rebuilt.delete(path, json={"confirm": True}).status_code, 200)
        self.assertEqual(rebuilt.get(path).status_code, 404)

    def test_one_second_fills_keep_provenance_during_silence(self):
        session_id = self.prepare()
        self.time += 1000
        for device in store.WATCH_IDS:
            self.send(device, 62)
        self.time += 9000
        self.assertEqual(self.client.post("/api/admin/start").status_code, 200)
        start = self.time
        self.send("watch1", 70)
        self.time = start + 3000
        with closing(store.connect(self.path)) as connection:
            with store.transaction(connection, write=True):
                store.save_filled_seconds(connection, store.open_session(connection), self.time)
                store.save_filled_seconds(connection, store.open_session(connection), self.time)
            fills = connection.execute(
                "SELECT elapsed_seconds, bpm, source_sample_id FROM heart_rate_fills WHERE bpm = 70 ORDER BY elapsed_seconds"
            ).fetchall()
            self.assertEqual([tuple(row)[:2] for row in fills], [(1, 70), (2, 70)])
            self.assertEqual(fills[0]["source_sample_id"], fills[1]["source_sample_id"])
        # A real packet with the same BPM remains a real sample and supersedes a fill.
        self.time = start + 2500
        self.send("watch1", 70)
        self.time = start + 4000
        self.send("watch2", 80)
        self.time = start + 18_000
        self.assertEqual(self.client.post("/api/admin/end").status_code, 200)
        response = self.client.get(f"/api/history/{session_id}/csv/filled")
        fills = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
        watch1 = [int(row["elapsed_seconds"]) for row in fills if row["bpm"] == "70.0"]
        watch2 = [int(row["elapsed_seconds"]) for row in fills if row["bpm"] == "80.0"]
        self.assertEqual(watch1, [1, *range(3, 18)])
        self.assertEqual(watch2, list(range(5, 18)))
        real = self.client.get(f"/api/history/{session_id}").json["players"]
        self.assertEqual([len(player["points"]) for player in real], [2, 1, 0, 0])
        self.assertEqual(self.client.delete(f"/api/history/{session_id}", json={"confirm": True}).status_code, 200)

    def test_constant_baseline_seed_and_long_silence_aligned_csv(self):
        for device in store.WATCH_IDS:
            self.send(device, 72)
        self.time += 20_000
        session = self.prepare()
        self.time += 10_000
        baseline = self.client.get("/api/admin/state").json["baseline"]
        self.assertTrue(baseline["complete"])
        self.assertEqual([(p["count"], p["filled"], p["bpm"]) for p in baseline["players"]],
                         [(10, 10, 72)] * 4)
        self.assertEqual(self.client.post("/api/admin/start").status_code, 200)
        self.send("watch1", 72)
        self.time += 1000
        self.send("watch1", 72)
        self.time += 40_000
        self.assertEqual(self.client.post("/api/admin/end").status_code, 200)

        def read_export(kind):
            response = self.client.get(f"/api/history/{session}/csv/{kind}")
            self.assertEqual(response.status_code, 200)
            return list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))

        raw = read_export("heart_rates")
        self.assertEqual([row["bpm"] for row in raw], ["72.0", "72.0"])
        baseline = read_export("baseline")
        self.assertEqual(len(baseline), 40)
        self.assertEqual({row["filled"] for row in baseline}, {"1"})
        values = read_export("aligned_filled")
        self.assertEqual([row["player_1_source"] for row in values[:3]], ["measured", "measured", "filled"])
        self.assertEqual(values[40]["player_1"], "72.0")
        self.assertEqual(values[40]["player_4_source"], "filled")
        self.assertEqual(read_export("aligned")[40]["player_1"], "")

    def test_baseline_averages_one_value_per_configured_second(self):
        self.prepare()
        self.assertEqual(self.client.get("/api/admin/state").json["session"]["baseline_duration_seconds"], 10)
        self.assertEqual(self.client.post("/api/admin/baseline", json={"duration_seconds": 5}).status_code, 200)
        self.time += 1200
        for device in store.WATCH_IDS:
            self.send(device, 70)
        self.time += 800
        counts = self.client.get("/api/admin/state").json["baseline"]["players"]
        self.assertEqual([(p["count"], p["filled"]) for p in counts], [(2, 1)] * 4)
        self.time += 1400
        for device in store.WATCH_IDS:
            self.send(device, 75)
            self.send(device, 80)
        self.time += 1600
        result = self.client.get("/api/admin/state").json["baseline"]
        self.assertEqual([(p["count"], p["filled"], p["bpm"]) for p in result["players"]],
                         [(5, 3, 74)] * 4)
        self.assertEqual(self.client.post("/api/admin/start").status_code, 200)

    def test_live_graph_plots_each_second_and_keeps_a_pause_gap(self):
        session = self.prepare()
        for device in store.WATCH_IDS:
            self.send(device, 72)
        self.time += 10_000
        self.assertEqual(self.client.post("/api/admin/start").status_code, 200)
        start = self.time
        self.send("watch1", 74)
        self.time += 20_300
        self.send("watch1", 76)
        live = self.client.get("/api/live").json
        self.assertEqual(live["graph_started_at_ms"], start)
        expected = [[start, 74, False]]
        expected.extend([start + second * 1000, 74, True] for second in range(1, 20))
        expected.append([start + 20_000, 76, False])
        self.assertEqual(live["players"][0]["points"], expected)
        after_tsumo = self.client.post("/api/table/events", json={
            "session_id": session, "kind": "ツモ", "player_id": live["players"][0]["id"],
        })
        self.assertEqual(after_tsumo.status_code, 201)
        self.time += 6000
        self.assertEqual(self.client.get("/api/live").json["players"][0]["points"], expected)
        paused = self.client.get("/api/live").json["hand"]["paused_at_ms"]
        resumed = self.client.post("/api/table/hand", json={"session_id": session, "paused_at_ms": paused})
        self.assertEqual(resumed.status_code, 200)
        self.time = start + 28_100
        points = self.client.get("/api/live").json["players"][0]["points"]
        self.assertEqual(points, [*expected, [start + 27_000, 76, True], [start + 28_000, 76, True]])
        self.set_mode("hidden")
        self.assertNotIn("points", self.client.get("/api/live").json["players"][0])

    def test_table_events_require_active_session_and_valid_ron_discarder(self):
        session = self.prepare()
        player, discarder, *_ = self.client.get("/api/admin/state").json["players"]
        endpoint = "/api/table/events"
        riichi = {"session_id": session, "player_id": player["id"], "kind": "リーチ"}
        self.assertEqual(self.client.post(endpoint, json=riichi).status_code, 409)
        self.time += 1000
        for device in store.WATCH_IDS:
            self.send(device)
        self.time += 9000
        self.assertEqual(self.client.post("/api/admin/start").status_code, 200)
        public = self.client.get("/api/live").json
        self.assertEqual(public["session_id"], session)
        self.assertEqual(public["players"][0]["id"], player["id"])
        lan = {"REMOTE_ADDR": "192.168.0.8"}
        ron = {**riichi, "kind": "ロン"}
        for payload, status in (
            ({**riichi, "kind": "ポン"}, 400),
            ({**riichi, "session_id": session + 1}, 409),
            ({**riichi, "discard_player_id": discarder["id"]}, 400),
            (ron, 400),
            ({**ron, "discard_player_id": player["id"]}, 400),
            ({**ron, "discard_player_id": 9999}, 400),
            (riichi, 201),
            ({**ron, "discard_player_id": discarder["id"]}, 201),
        ):
            response = self.client.post(endpoint, json=payload, environ_overrides=lan)
            self.assertEqual(response.status_code, status)
        self.assertTrue(self.client.get("/api/live").json["hand"]["complete"])
        self.assertEqual(self.client.post(endpoint, json=riichi).status_code, 409)
        self.assertEqual(self.client.post("/api/admin/end").status_code, 200)
        history = self.client.get(f"/api/history/{session}").json["events"]
        self.assertEqual([event["kind"] for event in history], ["リーチ", "ロン"])
        self.assertEqual(history[-1]["discard_player_id"], discarder["id"])
        response = self.client.get(f"/api/history/{session}/csv/game_events")
        rows = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
        self.assertEqual(rows[-1]["discard_player_id"], str(discarder["id"]))

    def test_table_tsumo_and_draw_pause_sessions(self):
        endpoint = "/api/table/events"
        for kind, source in (("ツモ", "ipad"), ("流局", "ipad"), ("ツモ", "pc")):
            with self.subTest(kind=kind, source=source):
                session = self.prepare()
                self.time += 1000
                for device in store.WATCH_IDS:
                    self.send(device)
                self.time += 9000
                self.assertEqual(self.client.post("/api/admin/start").status_code, 200)
                players = self.client.get("/api/admin/state").json["players"]
                payload = {"session_id": session, "kind": kind}
                if kind == "流局":
                    states = {str(p["id"]): ("テンパイ" if p["slot"] == 1 else "ノーテン")
                              for p in players}
                    partial = {key: value for key, value in list(states.items())[:-1]}
                    self.assertEqual(self.client.post(endpoint, json={
                        **payload, "draw_states": partial,
                    }).status_code, 400)
                    self.assertEqual(self.client.get("/api/live").json["session_id"], session)
                    payload["draw_states"] = states
                else:
                    payload["player_id"] = players[0]["id"]
                path = endpoint if source == "ipad" else "/api/admin/events"
                response = self.client.post(path, json=payload)
                self.assertEqual(response.status_code, 201)
                self.assertFalse(response.json.get("ended", False))
                live = self.client.get("/api/live").json
                self.assertEqual(live["session_id"], session)
                self.assertTrue(live["hand"]["complete"])
                self.assertEqual(self.client.post(endpoint, json=payload).status_code, 409)
                self.assertEqual(self.client.post("/api/admin/end").status_code, 200)
                history = self.client.get(f"/api/history/{session}").json
                self.assertEqual(history["session"]["ended_at_ms"], self.time)
                self.assertEqual(len(history["events"]), 1)
                event = history["events"][0]
                self.assertEqual(event["kind"], kind)
                self.assertEqual(event["draw_states"], payload.get("draw_states"))
                self.assertEqual(self.client.post(endpoint, json=payload).status_code, 409)

    def test_duplicate_seats_and_watches_cannot_be_saved(self):
        session = self.prepare()
        for key in ("initial_seat", "device_id"):
            with self.subTest(key=key):
                players = [player.copy() for player in self.players]
                players[1][key] = players[0][key]
                response = self.client.put("/api/admin/session", json={
                    "name": "重複あり", "format": "東風戦", "players": players,
                })
                self.assertEqual(response.status_code, 400)
        state = self.client.get("/api/admin/state").json
        self.assertEqual(state["session"]["id"], session)
        self.assertEqual(state["session"]["name"], "対局A")
        self.assertEqual([p["initial_seat"] for p in state["players"]], ["東", "南", "西", "北"])
        self.assertEqual([p["device_id"] for p in state["players"]], list(store.WATCH_IDS))

    def test_east_rounds_rotate_winds_and_apply_honba_automatically(self):
        session = self.prepare("東風戦")
        self.time += 1000
        for device in store.WATCH_IDS:
            self.send(device, 65)
        self.time += 9000
        self.assertEqual(self.client.post("/api/admin/start").status_code, 200)
        players = self.client.get("/api/admin/state").json["players"]
        self.send("watch1", 78)

        def live():
            return self.client.get("/api/live").json

        def result(kind, label, winner=None, tenpai=(), ended=False):
            payload = {"session_id": session, "kind": kind, "hand_label": label}
            if winner is not None:
                payload["player_id"] = players[winner]["id"]
                if kind == "ロン":
                    payload["discard_player_id"] = players[(winner + 1) % 4]["id"]
            else:
                payload["draw_states"] = {
                    str(p["id"]): "テンパイ" if i in tenpai else "ノーテン"
                    for i, p in enumerate(players)
                }
            response = self.client.post("/api/table/events", json=payload)
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json, {"ok": True, "hand_ended": True, "ended": ended})

        def advance(expected, winds):
            hand = live()["hand"]
            self.assertEqual(hand["next_label"], expected)
            self.time += 3000
            response = self.client.post("/api/table/hand", json={
                "session_id": session, "paused_at_ms": hand["paused_at_ms"],
            })
            self.assertEqual(response.status_code, 200)
            state = live()
            self.assertEqual(state["hand"]["label"], expected)
            self.assertEqual([p["current_wind"] for p in state["players"]], list(winds))
            self.assertEqual([p["initial_seat"] for p in state["players"]], list("東南西北"))
            self.assertEqual(state["players"][0]["baseline_bpm"], 65)

        self.assertEqual(live()["hand"]["label"], "東1局")
        self.assertEqual([p["current_wind"] for p in live()["players"]], list("東南西北"))
        result("ロン", "東1局", winner=0)
        self.assertEqual(live()["session_id"], session)
        self.assertTrue(live()["hand"]["complete"])
        paused_time = live()["graph_time_ms"]
        self.time += 4000
        self.send("watch1", 95)
        self.assertEqual(live()["graph_time_ms"], paused_time)
        self.assertEqual([point[1] for point in live()["players"][0]["points"]], [78])

        advance("東1局 1本場", "東南西北")
        self.send("watch1", 82)
        result("流局", "東1局 1本場", tenpai=(0,))
        advance("東1局 2本場", "東南西北")
        result("ツモ", "東1局 2本場", winner=1)
        advance("東2局", "北東南西")
        result("流局", "東2局", tenpai=(0, 2, 3))
        advance("東3局 1本場", "西北東南")
        result("ツモ", "東3局 1本場", winner=0)
        advance("東4局", "南西北東")
        result("ツモ", "東4局", winner=3)
        advance("東4局 1本場", "南西北東")
        result("ツモ", "東4局 1本場", winner=0, ended=True)
        self.assertIsNone(live()["session_id"])
        history = self.client.get(f"/api/history/{session}").json
        self.assertEqual(history["players"][0]["baseline_bpm"], 65)
        self.assertEqual([point[1] for point in history["players"][0]["points"]], [78, 82])
        self.assertEqual(history["events"][-1]["round_info"], "東4局 1本場")

    def test_sanma_uses_three_watches_and_finishes_after_east_three(self):
        session = self.prepare("東風戦")
        payload = {"name": "三麻", "format": "東風戦", "player_count": 3, "players": self.players[:3]}
        invalid = [player.copy() for player in payload["players"]]
        invalid[2]["initial_seat"] = "北"
        self.assertEqual(self.client.put("/api/admin/session", json={**payload, "players": invalid}).status_code, 400)
        self.assertEqual(self.client.put("/api/admin/session", json=payload).json["id"], session)
        self.assertIsNone(self.client.get("/api/admin/state").json["baseline"])
        self.assertEqual(self.client.post("/api/admin/baseline", json={}).status_code, 200)
        for device in store.WATCH_IDS[:3]:
            self.send(device, 72)
        self.time += 10_000
        self.assertEqual(self.client.post("/api/admin/start").status_code, 200)
        live = self.client.get("/api/live").json
        self.assertEqual(live["player_count"], 3)
        ids = [player["id"] for player in live["players"]]
        self.assertEqual([player["current_wind"] for player in live["players"]], list("東南西"))
        draw = {"session_id": session, "kind": "流局",
                "draw_states": {str(player_id): "ノーテン" for player_id in ids}}
        self.assertEqual(self.client.post("/api/table/events", json=draw).status_code, 201)

        def advance(label, winds):
            current = self.client.get("/api/live").json
            self.assertEqual(current["hand"]["next_label"], label)
            self.time += 1000
            response = self.client.post("/api/table/hand", json={
                "session_id": session, "paused_at_ms": current["hand"]["paused_at_ms"],
            })
            self.assertEqual(response.status_code, 200)
            current = self.client.get("/api/live").json
            self.assertEqual([player["current_wind"] for player in current["players"]], list(winds))

        advance("東2局 1本場", "西東南")
        response = self.client.post("/api/table/events", json={
            "session_id": session, "kind": "ロン", "player_id": ids[0], "discard_player_id": ids[1],
        })
        self.assertEqual(response.status_code, 201)
        advance("東3局", "南西東")
        response = self.client.post("/api/table/events", json={
            "session_id": session, "kind": "ツモ", "player_id": ids[0],
        })
        self.assertTrue(response.json["ended"])
        self.assertEqual(len(self.client.get(f"/api/history/{session}").json["players"]), 3)

    def test_individual_watch_disconnect_requires_confirmation_and_persists(self):
        self.send("watch1", 70)
        endpoint = "/api/admin/watches/watch1/reception"
        self.time += 1000
        self.assertEqual(self.client.put(endpoint, json={"blocked": True}).status_code, 400)
        self.assertEqual(self.client.put(endpoint, json={"blocked": True, "confirmed": True},
                                        environ_overrides={"REMOTE_ADDR": "192.168.0.8"}).status_code, 403)
        self.assertEqual(self.client.put(endpoint, json={"blocked": True, "confirmed": True}).status_code, 200)
        rebuilt = mahjong.create_app(self.path).test_client()
        payload = {"device_id": "watch1", "data": {"heartbeat": 91}}
        self.assertEqual(rebuilt.post("/heart", json=payload).status_code, 403)
        self.send("watch2", 71)
        watches = rebuilt.get("/api/live").json["watches"]
        self.assertTrue(watches[0]["blocked"])
        self.assertFalse(watches[0]["connected"])
        self.assertTrue(watches[1]["connected"])
        self.assertEqual(rebuilt.put(endpoint, json={"blocked": False}).status_code, 200)
        self.assertFalse(rebuilt.get("/api/live").json["watches"][0]["connected"])
        self.send("watch1", 72)
        self.assertTrue(rebuilt.get("/api/live").json["watches"][0]["connected"])
        with closing(store.connect(self.path)) as db:
            self.assertEqual([row["bpm"] for row in db.execute(
                "SELECT bpm FROM heart_rates WHERE device_id = 'watch1' ORDER BY id"
            )], [70, 72])

    def test_migrates_previous_database_once(self):
        old_path = self.path.with_name("old.sqlite3")
        with sqlite3.connect(old_path) as db:
            db.executescript("""
                CREATE TABLE heart_samples (id INTEGER PRIMARY KEY, device_id TEXT, bpm REAL, received_at_ms INTEGER);
                INSERT INTO heart_samples VALUES (1, 'watch1', 78, 1000);
            """)
        mahjong.create_app(old_path)
        mahjong.create_app(old_path)
        with sqlite3.connect(old_path) as db:
            self.assertEqual(db.execute("SELECT device_id, bpm, acquired_at_ms FROM heart_rates").fetchall(),
                             [("watch1", 78, None)])


if __name__ == "__main__":
    unittest.main()
