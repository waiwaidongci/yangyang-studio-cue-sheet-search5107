"""Exact solver checks for the paste-board arrangement optimizer.

The DP in ``service.domain.mix_board.arrange`` is compared against an exhaustive
cell-label oracle on many small deterministic instances, mirroring the
oracle-style contract tests used by the rest of the benchmark family.
"""

import itertools
import unittest

from service.domain import mix_board


class DeterministicRng:
    """Tiny xorshift32 generator so the check is reproducible without random."""

    def __init__(self, seed):
        self.state = seed & 0xFFFFFFFF

    def __call__(self, low, high):
        x = self.state
        x ^= (x << 13) & 0xFFFFFFFF
        x ^= x >> 17
        x ^= (x << 5) & 0xFFFFFFFF
        self.state = x & 0xFFFFFFFF
        return low + self.state % (high - low + 1)


def make_instance(rng, n_clips=None, n_blockers=0):
    q0, q1 = 0, 24
    if n_clips is None:
        n_clips = rng(1, 5)
    clips = []
    for i in range(n_clips):
        start = rng(0, q1 - 1)
        end = rng(start + 1, q1)
        clips.append({"source": f"src-{i}", "version": rng(1, 3),
                      "start_tick": start, "end_tick": end,
                      "duration_ticks": end - start})
    blockers = []
    for _ in range(n_blockers):
        start = rng(0, q1 - 1)
        end = rng(start + 1, q1)
        blockers.append((start, end))
    return clips, blockers, q0, q1


def cell_geometry(clips, blockers, q0, q1):
    coords = {q0, q1}
    for clip in clips:
        coords.add(clip["start_tick"])
        coords.add(clip["end_tick"])
    for b0, b1 in blockers:
        coords.add(max(q0, min(b0, q1)))
        coords.add(max(q0, min(b1, q1)))
    xs = sorted(x for x in set(coords) if q0 <= x <= q1)
    cells = [(xs[k], xs[k + 1]) for k in range(len(xs) - 1)]
    blocked = [any(b0 <= a and b <= b1 for b0, b1 in blockers) for a, b in cells]
    labels = []
    for (a, b) in cells:
        labels.append([i for i, c in enumerate(clips)
                       if c["start_tick"] <= a and c["end_tick"] >= b])
    return cells, blocked, labels


def brute_force(clips, blockers, q0, q1):
    cells, blocked, labels = cell_geometry(clips, blockers, q0, q1)
    choices = []
    for k, is_blocked in enumerate(blocked):
        if is_blocked:
            choices.append([None])
        else:
            choices.append([None] + labels[k])
    best = None
    for assignment in itertools.product(*choices):
        runs = []
        k = 0
        while k < len(cells):
            label = assignment[k]
            if label is None:
                k += 1
                continue
            end = k + 1
            while end < len(cells) and assignment[end] == label:
                end += 1
            runs.append((cells[k][0], cells[end - 1][1], label))
            k = end
        uncovered = sum(cells[k][1] - cells[k][0]
                        for k in range(len(cells))
                        if not blocked[k] and assignment[k] is None)
        seq = tuple((start, end, clips[label]["source"], clips[label]["version"])
                    for start, end, label in runs)
        key = (uncovered, len(runs), seq)
        if best is None or key < best[0]:
            best = (key, runs)
    return best[0]


class ArrangementMatchesOracle(unittest.TestCase):
    def test_matches_exhaustive_oracle(self):
        rng = DeterministicRng(0x5EED)
        for case in range(600):
            clips, blockers, q0, q1 = make_instance(rng, n_blockers=rng(0, 3))
            actual = mix_board.arrange(clips, blockers, q0, q1)
            expected_key = brute_force(clips, blockers, q0, q1)
            # Recompute the achieved lexicographic objective the same way the
            # action layer reports it: free length minus newly covered ticks.
            blocker_union = mix_board.timecode_search.coverage(blockers) if blockers else 0
            uncovered = (q1 - q0) - blocker_union - actual.covered_ticks
            actual_key = (uncovered, actual.segment_count, actual.signature)
            self.assertEqual(
                actual_key, expected_key,
                f"case {case}: objective mismatch\nclips={clips}\n"
                f"blockers={blockers}\nactual={actual_key}\nexpected={expected_key}",
            )

    def test_coverage_first_beats_fewer_pieces_on_less_coverage(self):
        q0, q1 = 0, 100
        long_cover = [{"source": "long", "version": 1, "start_tick": 0, "end_tick": 100,
                       "duration_ticks": 100}]
        short = [{"source": "short", "version": 1, "start_tick": 0, "end_tick": 40,
                  "duration_ticks": 40}]
        plan = mix_board.arrange(long_cover + short, (), q0, q1)
        self.assertEqual(plan.covered_ticks, 100)
        self.assertEqual(plan.segment_count, 1)
        self.assertEqual(plan.pieces[0]["source"], "long")

    def test_fewest_segments_breaks_equal_coverage(self):
        q0, q1 = 0, 100
        one = [{"source": "one", "version": 1, "start_tick": 0, "end_tick": 100,
                "duration_ticks": 100}]
        halves = [{"source": "h1", "version": 1, "start_tick": 0, "end_tick": 50,
                   "duration_ticks": 50},
                  {"source": "h2", "version": 1, "start_tick": 50, "end_tick": 100,
                   "duration_ticks": 50}]
        plan = mix_board.arrange(one + halves, (), q0, q1)
        self.assertEqual((plan.covered_ticks, plan.segment_count, plan.switches),
                         (100, 1, 0))
        self.assertEqual(plan.pieces[0]["source"], "one")

    def test_blocker_cells_are_not_replanned(self):
        q0, q1 = 0, 100
        clips = [{"source": "a", "version": 1, "start_tick": 0, "end_tick": 100,
                  "duration_ticks": 100}]
        plan = mix_board.arrange(clips, [(40, 60)], q0, q1)
        # The single clip is cut around the occupied blocker into two runs.
        self.assertEqual(plan.segment_count, 2)
        self.assertEqual([(p["start_tick"], p["end_tick"]) for p in plan.pieces],
                         [(0, 40), (60, 100)])

    def test_touching_intervals_do_not_overlap(self):
        q0, q1 = 0, 100
        clips = [{"source": "a", "version": 1, "start_tick": 0, "end_tick": 50,
                  "duration_ticks": 50},
                 {"source": "b", "version": 1, "start_tick": 50, "end_tick": 100,
                  "duration_ticks": 50}]
        plan = mix_board.arrange(clips, (), q0, q1)
        self.assertEqual(plan.covered_ticks, 100)
        self.assertEqual(plan.segment_count, 2)
        self.assertEqual(plan.switches, 1)


if __name__ == "__main__":
    unittest.main()
