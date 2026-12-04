"""Contract tests for the mixing-desk paste board.

Covers the spec's invariants: coverage-first / fewest-switch arrangement,
durable confirmed intervals, re-record invalidation with pending-removal
intervals that stay occupied until unpaste, other gaps still being planned,
ledger-ordered races, idempotent confirmation retries, and version/pending
read-back.
"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError
from service.scenario import load_steps, play

STAMP = 600000
DESK = "operator"
BOARD = "main-board"
FPS = 24
TICKS_PER_FRAME = 1200 // FPS  # 50 at 24 fps


def frame(seconds, fps=FPS):
    return int(round(seconds * fps))


def tick(seconds, fps=FPS):
    return frame(seconds, fps) * (1200 // fps)


class MixBoardCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "mix-board.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        self.call("grant-desk", {"desk": DESK, "revision": 1, "allow": ["field"]})

    def call(self, action, data, key=None):
        return self.app.dispatch(action, data, key)[0]

    def error(self, action, data, key=None):
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch(action, data, key)
        return caught.exception

    def publish(self, name, version, in_frame, out_frame, *, track="effects",
                take="approved", fps=FPS, audience="field", scene="hall-1",
                asset=None, artist="Ari Voss"):
        return self.call("publish-source", {
            "source": name, "version": version, "caption": f"recording {name}",
            "effective": 0, "expires": 7_500_000, "audience": audience,
            "details": {"scene": scene, "fps": fps, "in": in_frame, "out": out_frame,
                        "track": track, "take": take, "artist": artist,
                        "asset": asset or name},
        })

    def publish_seconds(self, name, version, in_sec, out_sec, **kwargs):
        fps = kwargs.get("fps", FPS)
        return self.publish(name, version, frame(in_sec, fps), frame(out_sec, fps), **kwargs)

    def query(self, in_frame=None, out_frame=None, *, track="effects", tracks=None,
              fps=FPS, scene="hall-1", board=BOARD, seconds=(10, 12)):
        if in_frame is None:
            in_frame = frame(seconds[0], fps)
        if out_frame is None:
            out_frame = frame(seconds[1], fps)
        q = {"scene": scene, "fps": fps, "in": in_frame, "out": out_frame}
        if tracks is not None:
            q["tracks"] = tracks
        elif track is not None:
            q["track"] = track
        return {"desk": DESK, "at": STAMP, "board": board, "query": q}

    def plan(self, **kwargs):
        return self.call("plan-mix-pastes", self.query(**kwargs))

    def confirm(self, paste, segment, *, board=BOARD, at=STAMP, extra=None):
        data = {"desk": DESK, "at": at, "board": board, "paste": paste,
                "source": segment["source"], "version": segment["version"],
                "start_tick": segment["start_tick"], "end_tick": segment["end_tick"]}
        if extra:
            data.update(extra)
        return self.call("confirm-paste", data)

    def unpaste(self, paste, *, board=BOARD, at=STAMP):
        return self.call("confirm-unpaste", {"desk": DESK, "at": at,
                                              "board": board, "paste": paste})

    def read(self, board=BOARD):
        return self.call("read-mix-board", {"desk": DESK, "at": STAMP, "board": board})

    def row_count(self, table="mix_paste"):
        with self.app.storage.connection() as db:
            return db.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]


class PlannerContracts(MixBoardCase):
    def test_single_approved_recording_covers_the_whole_selection(self):
        self.publish_seconds("take-1", 1, 10, 12)
        plan = self.plan()
        self.assertEqual(plan["status"], "complete")
        self.assertEqual(plan["selection_ticks"], tick(2))
        self.assertEqual(plan["covered_ticks"], tick(2))
        self.assertEqual(plan["segment_count"], 1)
        self.assertEqual(plan["switches"], 0)
        segment = plan["segments"][0]
        self.assertEqual((segment["source"], segment["version"]), ("take-1", 1))
        self.assertEqual(segment["recording_version"], 1)
        self.assertEqual((segment["start_tick"], segment["end_tick"]),
                         (tick(10), tick(12)))

    def test_coverage_is_primary_and_fewer_segments_breaks_ties(self):
        # One long clip covers the whole window; two abutting halves also do.
        self.publish_seconds("long", 1, 10, 12)
        self.publish_seconds("half-a", 1, 10, 11)
        self.publish_seconds("half-b", 1, 11, 12)
        plan = self.plan()
        self.assertEqual(plan["complete"], True)
        self.assertEqual(plan["segment_count"], 1)
        self.assertEqual(plan["segments"][0]["source"], "long")

    def test_overlapping_recordings_splice_to_full_coverage_with_one_switch(self):
        # A spans frames 240..272 (ticks 12000..13600), B spans 268..288
        # (13400..14400); trimmed splicing covers every tick with two runs.
        self.publish("clip-a", 1, frame(10), 272)
        self.publish("clip-b", 1, 268, frame(12))
        plan = self.plan()
        self.assertEqual(plan["status"], "complete")
        self.assertEqual(plan["covered_ticks"], tick(2))
        self.assertEqual(plan["segment_count"], 2)
        self.assertEqual(plan["switches"], 1)
        ordered = sorted(plan["segments"], key=lambda s: s["start_tick"])
        self.assertEqual(ordered[0]["start_tick"], tick(10))
        self.assertEqual(ordered[-1]["end_tick"], tick(12))
        self.assertLessEqual(ordered[0]["end_tick"], ordered[1]["start_tick"])

    def test_rejected_provisional_other_track_scene_and_audience_are_excluded(self):
        # Split regions so the multi-track plan tiles two distinct recordings.
        self.publish_seconds("effects-a", 1, 10, 11)
        self.publish_seconds("music-b", 1, 11, 12, track="music")
        self.publish_seconds("rejected", 1, 10, 12, take="rejected")
        self.publish_seconds("provisional", 1, 10, 12, take="provisional")
        self.publish_seconds("other-scene", 1, 10, 12, scene="river-9")
        self.publish_seconds("hidden-audience", 1, 10, 12, audience="commercial")

        both = self.plan(tracks=["effects", "music"])
        self.assertEqual(both["status"], "complete")
        self.assertEqual({s["source"] for s in both["segments"]},
                         {"effects-a", "music-b"})

        effects_only = self.plan(track="effects")
        self.assertEqual([s["source"] for s in effects_only["segments"]], ["effects-a"])
        # The [11,12) region has no approved effects recording.
        self.assertEqual(effects_only["status"], "partial")

        # The commercial-audience take is invisible under the field grant.
        field_only = self.plan(tracks=["effects", "music"])
        self.assertNotIn("hidden-audience",
                         {s["source"] for s in field_only["segments"]})

        # Widening the grant revision exposes it; its single full-window clip
        # then wins the fewest-segments objective.
        self.call("grant-desk", {"desk": DESK, "revision": 2,
                                  "allow": ["field", "commercial"]})
        widened = self.plan(tracks=["effects", "music"])
        self.assertEqual([s["source"] for s in widened["segments"]],
                         ["hidden-audience"])
        self.assertEqual(widened["segment_count"], 1)

    def test_frame_rate_conversion_matches_on_the_tick_scale(self):
        # 30 fps frames 300..360 are exactly 10s..12s on the 24 fps query.
        self.publish("converted", 1, 300, 360, fps=30)
        plan = self.call("plan-mix-pastes", {
            "desk": DESK, "at": STAMP, "board": BOARD,
            "query": {"scene": "hall-1", "fps": 24,
                      "in": "00:00:10:00", "out": "00:00:12:00", "track": "effects"}})
        self.assertEqual(plan["status"], "complete")
        self.assertEqual(plan["segments"][0]["source"], "converted")

    def test_confirmed_intervals_remain_fixed_and_only_gaps_are_planned(self):
        self.publish_seconds("gap-a", 1, 10, 11)
        self.publish_seconds("gap-b", 1, 11, 12)
        full = self.plan()
        first = sorted(full["segments"], key=lambda s: s["start_tick"])[0]
        self.confirm("p-a", first)
        again = self.plan()
        # The confirmed [10,11) stays occupied; the new plan only proposes [11,12).
        self.assertEqual(again["occupied_ticks"], tick(1))
        self.assertEqual([(s["source"], s["start_tick"], s["end_tick"])
                          for s in again["segments"]],
                         [("gap-b", tick(11), tick(12))])
        self.assertEqual(again["gaps"], [])

    def test_pending_removal_interval_still_blocks_refill(self):
        self.publish_seconds("old-a", 1, 10, 11)
        self.publish_seconds("other-b", 1, 11, 12)
        plan = self.plan()
        first = sorted(plan["segments"], key=lambda s: s["start_tick"])[0]
        self.confirm("p-a", first)
        # Re-record invalidates p-a; it becomes pending but keeps occupying.
        self.publish_seconds("old-a", 2, 10, 11)
        pending_plan = self.plan()
        self.assertEqual(pending_plan["pending_removal"][0]["paste"], "p-a")
        self.assertEqual([s["source"] for s in pending_plan["segments"]], ["other-b"])
        self.assertTrue(all(s["start_tick"] >= tick(11) for s in pending_plan["segments"]))
        # The pending interval stays occupied (it is not a free gap) and the
        # only free gap is tiled; nothing is proposed over the pending region.
        self.assertEqual(pending_plan["gaps"], [])
        self.assertEqual(pending_plan["complete"], True)


class ConfirmationContracts(MixBoardCase):
    def seed_full(self):
        self.publish_seconds("take-1", 1, 10, 12)
        return self.plan()["segments"][0]

    def test_confirm_records_version_and_readback_reports_it(self):
        segment = self.seed_full()
        result = self.confirm("p1", segment)
        self.assertTrue(result["inserted"])
        self.assertEqual(result["state"], "confirmed")
        board = self.read()
        self.assertEqual(len(board["segments"]), 1)
        shown = board["segments"][0]
        self.assertEqual(shown["paste"], "p1")
        self.assertEqual((shown["source"], shown["version"], shown["recording_version"]),
                         ("take-1", 1, 1))
        self.assertFalse(shown["removal_pending"])
        self.assertEqual(board["pending_removal"], [])

    def test_retry_without_key_does_not_occupy_twice(self):
        segment = self.seed_full()
        payload = {"desk": DESK, "at": STAMP, "board": BOARD, "paste": "p1",
                   "source": "take-1", "version": 1,
                   "start_tick": segment["start_tick"], "end_tick": segment["end_tick"]}
        first, first_replay = self.app.dispatch("confirm-paste", payload)
        second, second_replay = self.app.dispatch("confirm-paste", payload)
        self.assertFalse(first_replay)
        self.assertFalse(second_replay)  # domain idempotency, not a receipt replay
        self.assertTrue(first["inserted"])
        self.assertFalse(second["inserted"])
        self.assertEqual(self.row_count(), 1)
        self.assertEqual(self.read()["counts"]["confirmed"], 1)

    def test_retry_with_idempotency_key_replays_the_receipt(self):
        segment = self.seed_full()
        payload = {"desk": DESK, "at": STAMP, "board": BOARD, "paste": "p1",
                   "source": "take-1", "version": 1,
                   "start_tick": segment["start_tick"], "end_tick": segment["end_tick"]}
        first, replay1 = self.app.dispatch("confirm-paste", payload, "paste-key-1")
        second, replay2 = self.app.dispatch("confirm-paste", payload, "paste-key-1")
        self.assertFalse(replay1)
        self.assertTrue(replay2)
        self.assertTrue(first["inserted"])
        self.assertEqual(self.row_count(), 1)

    def test_overlapping_paste_is_rejected_but_touching_is_allowed(self):
        self.publish_seconds("a", 1, 10, 11)
        self.publish_seconds("b", 1, 11, 12)
        plan = self.plan()
        pieces = sorted(plan["segments"], key=lambda s: s["start_tick"])
        self.confirm("p-a", pieces[0])
        overlap = self.error("confirm-paste", {
            "desk": DESK, "at": STAMP, "board": BOARD, "paste": "p-x",
            "source": "a", "version": 1, "start_tick": 12200, "end_tick": 13000})
        self.assertEqual(overlap.status, 409)
        self.assertEqual(overlap.code, "paste_overlap")
        # A piece starting exactly where p-a ends is orthogonal (end-to-end touch).
        self.confirm("p-b", pieces[1])
        self.assertEqual(self.read()["counts"]["confirmed"], 2)

    def test_unknown_paste_cannot_be_unpasted(self):
        error = self.error("confirm-unpaste",
                           {"desk": DESK, "at": STAMP, "board": BOARD, "paste": "ghost"})
        self.assertEqual(error.status, 404)
        self.assertEqual(error.code, "paste_missing")

    def test_blocked_desk_cannot_read_plan_or_confirm(self):
        self.publish_seconds("take-1", 1, 10, 12)
        segment = self.plan()["segments"][0]
        self.confirm("p1", segment)
        self.call("block-desk", {"desk": DESK, "revision": 1, "at": STAMP,
                                  "reason": "shift closed"})
        for action, data in [
            ("read-mix-board", {"desk": DESK, "at": STAMP, "board": BOARD}),
            ("plan-mix-pastes", self.query()),
            ("confirm-unpaste", {"desk": DESK, "at": STAMP, "board": BOARD, "paste": "p1"}),
            ("confirm-paste", {"desk": DESK, "at": STAMP, "board": BOARD, "paste": "p2",
                               "source": "take-1", "version": 1,
                               "start_tick": segment["start_tick"],
                               "end_tick": segment["end_tick"]}),
        ]:
            error = self.error(action, data)
            self.assertEqual(error.status, 403, action)
            self.assertEqual(error.code, "access_blocked", action)


class RerecordLifecycle(MixBoardCase):
    def test_rerecord_marks_segment_pending_and_unpaste_frees_it_once(self):
        self.publish_seconds("lead", 1, 10, 11)
        self.publish_seconds("tail", 1, 11, 12)
        plan = self.plan()
        lead = next(s for s in plan["segments"] if s["source"] == "lead")
        self.confirm("p-lead", lead)

        # Re-record the lead source as revision 2 (same timecode, new take).
        self.publish_seconds("lead", 2, 10, 11)
        board = self.read()
        self.assertEqual(board["counts"]["removal_pending"], 1)
        pending = board["pending_removal"]
        self.assertEqual(len(pending), 1)
        self.assertEqual((pending[0]["paste"], pending[0]["source"],
                          pending[0]["version"]), ("p-lead", "lead", 1))
        self.assertEqual((pending[0]["start_tick"], pending[0]["end_tick"]),
                         (tick(10), tick(11)))
        self.assertEqual(pending[0]["pending_reason"], "recording_rerecorded")
        shown = board["segments"][0]
        self.assertTrue(shown["removal_pending"])
        self.assertEqual(shown["recording_version"], 1)

        # While pending, the lead interval is not refilled; the tail gap is.
        refill_plan = self.plan()
        self.assertEqual([s["source"] for s in refill_plan["segments"]], ["tail"])

        # Unpaste confirmation releases the slot; a retry must not release again.
        first = self.unpaste("p-lead")
        self.assertTrue(first["released"])
        self.assertEqual(first["state"], "removed")
        second = self.unpaste("p-lead")
        self.assertFalse(second["released"])
        self.assertEqual(second["state"], "removed")
        self.assertEqual(self.row_count(), 1)  # row retained as history, not duplicated

        board_after = self.read()
        self.assertEqual(board_after["segments"], [])
        self.assertEqual(board_after["counts"]["removed"], 1)

        # The freed interval is now planned against the new revision.
        new_plan = self.plan()
        lead_piece = next(s for s in new_plan["segments"] if s["source"] == "lead")
        self.assertEqual(lead_piece["version"], 2)
        self.assertEqual((lead_piece["start_tick"], lead_piece["end_tick"]),
                         (tick(10), tick(11)))

    def test_withdraw_source_also_marks_pending(self):
        self.publish_seconds("take-1", 1, 10, 12)
        piece = self.plan()["segments"][0]
        self.confirm("p1", piece)
        self.call("withdraw-source", {"source": "take-1", "version": 1})
        board = self.read()
        self.assertEqual(board["pending_removal"][0]["pending_reason"],
                         "source_withdrawn")
        self.assertEqual(board["segments"][0]["state"], "removal_pending")

    def test_reconcile_reports_pending_intervals(self):
        self.publish_seconds("take-1", 1, 10, 12)
        piece = self.plan()["segments"][0]
        self.confirm("p1", piece)
        self.publish_seconds("take-1", 2, 10, 12)
        result = self.call("reconcile-mix-board",
                           {"desk": DESK, "at": STAMP, "board": BOARD})
        self.assertEqual(result["pending_count"], 1)
        self.assertEqual(result["invalidated"][0]["paste"], "p1")


class ConcurrencyContracts(MixBoardCase):
    def test_parallel_same_confirmation_with_key_applies_once(self):
        self.publish_seconds("take-1", 1, 10, 12)
        piece = self.plan()["segments"][0]
        payload = {"desk": DESK, "at": STAMP, "board": BOARD, "paste": "dup",
                   "source": "take-1", "version": 1,
                   "start_tick": piece["start_tick"], "end_tick": piece["end_tick"]}

        def send(_):
            return self.app.dispatch("confirm-paste", payload, "same-key")

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(send, range(10)))
        self.assertEqual(sum(replayed for _, replayed in results), 9)
        self.assertEqual(self.row_count(), 1)

    def test_parallel_overlapping_confirms_have_single_occupant(self):
        self.publish_seconds("take-1", 1, 10, 12)
        piece = self.plan()["segments"][0]
        payloads = [{
            "desk": DESK, "at": STAMP, "board": BOARD, "paste": f"p{i}",
            "source": "take-1", "version": 1,
            "start_tick": piece["start_tick"], "end_tick": piece["end_tick"],
        } for i in range(6)]

        def send(payload):
            try:
                result, _ = self.app.dispatch("confirm-paste", payload)
                return ("ok", result["inserted"])
            except ServiceError as exc:
                return (exc.code, False)

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(send, payloads))
        accepted = [o for o in outcomes if o[0] == "ok"]
        rejected = [o for o in outcomes if o[0] != "ok"]
        self.assertEqual(len(accepted), 1)
        self.assertTrue(all(code == "paste_overlap" for code, _ in rejected))
        self.assertEqual(self.row_count(), 1)
        self.assertEqual(self.read()["occupied_ticks"], tick(2))

    def test_rerecord_and_confirmation_race_follow_ledger_order(self):
        from threading import Barrier

        orders = {"confirmed": 0, "superseded": 0}
        trials = 12
        for i in range(trials):
            # Disjoint timecode regions per trial so accepted races' pending
            # rows cannot block later confirmations.
            start_sec = 20 + i * 3
            self.publish_seconds(f"race-{i}", 1, start_sec, start_sec + 2)
            barrier = Barrier(2)
            payload = {"desk": DESK, "at": STAMP, "board": BOARD, "paste": f"race-p{i}",
                       "source": f"race-{i}", "version": 1,
                       "start_tick": tick(start_sec), "end_tick": tick(start_sec + 2)}

            def rerecord():
                barrier.wait()
                self.publish_seconds(f"race-{i}", 2, start_sec, start_sec + 2)
                return "rerecorded"

            def confirm():
                barrier.wait()
                try:
                    result, _ = self.app.dispatch("confirm-paste", payload)
                    return ("confirmed", result["inserted"])
                except ServiceError as exc:
                    return (exc.code, False)

            with ThreadPoolExecutor(max_workers=2) as pool:
                job_r = pool.submit(rerecord)
                job_c = pool.submit(confirm)
                job_r.result()
                outcome = job_c.result()
            orders["confirmed" if outcome[0] == "confirmed" else "superseded"] += 1

            board = self.read()
            row = next((s for s in board["segments"] if s["paste"] == f"race-p{i}"), None)
            if outcome[0] == "confirmed":
                # Confirmation booked first: the re-record invalidates it in the
                # same commit order and the interval now awaits unpaste.
                self.assertIsNotNone(row)
                self.assertEqual(row["state"], "removal_pending")
                self.assertEqual(row["version"], 1)
            else:
                # Re-record booked first: the stale v1 confirmation loses.
                self.assertEqual(outcome[0], "recording_superseded")
                self.assertIsNone(row)
        # The immediate-write-lock serialization admits both ledger orders; the
        # invariant above holds for whichever order the scheduler produces.
        self.assertGreaterEqual(sum(orders.values()), trials)


class ActionAliasesAndScenario(MixBoardCase):
    def test_alias_actions_drive_the_same_board(self):
        self.publish_seconds("take-1", 1, 10, 12)
        plan = self.call("plan-mix-board", self.query())
        segment = plan["segments"][0]
        confirmed = self.call("confirm-mix-paste", {
            "desk": DESK, "at": STAMP, "board": BOARD, "paste": "alias-p",
            "source": segment["source"], "version": segment["version"],
            "start_tick": segment["start_tick"], "end_tick": segment["end_tick"]})
        self.assertTrue(confirmed["inserted"])
        board = self.call("paste-board", {"desk": DESK, "at": STAMP, "board": BOARD})
        self.assertEqual(board["segments"][0]["paste"], "alias-p")
        released = self.call("confirm-mix-unpaste",
                             {"desk": DESK, "at": STAMP, "board": BOARD, "paste": "alias-p"})
        self.assertTrue(released["released"])
        board2 = self.call("read-mix-pastes", {"desk": DESK, "at": STAMP, "board": BOARD})
        self.assertEqual(board2["counts"]["removed"], 1)

    def test_mix_board_demo_scenario_plays_end_to_end(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "mix-demo.sqlite3",
                           configure, ACTIONS, REPLAY_ACTIONS)
        steps = load_steps("fixtures/mix-board-demo.json")
        result = play(app, steps)
        self.assertEqual(result["passed"], len(steps))
        self.assertTrue(all(step.action in ACTIONS for step in steps))


if __name__ == "__main__":
    unittest.main()
