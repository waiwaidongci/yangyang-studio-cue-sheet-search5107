"""Mixing-desk paste board: arrange approved recordings on a timecode strip.

The desk selects a scene, a timecode window and one or more tracks.  Every
eligible approved source revision that overlaps the window supplies a candidate
recording span (its intersection with the selection, measured in the exact
1/1200-second tick scale); the planner may cut that span at endpoint boundaries
when splicing.  The planner assembles a strip under two lexicographic
objectives:

1. maximise the covered part of the selection (already confirmed intervals stay
   put and act as fixed occupancy; removal-pending intervals still occupy until
   their unpaste confirmation);
2. among maximum-coverage arrangements, use the fewest pieces / segment changes.

Only one paste may occupy any tick, so chosen pieces are pairwise disjoint
(half-open intervals; touching endpoints are allowed).

Two confirmations drive the board state machine:

* ``confirm-paste`` inserts a durable placement bound to an exact source
  revision.  A retried confirmation with the same natural paste key returns the
  stored placement and never occupies a second interval.  The bound revision is
  revalidated inside the write transaction, so a re-record committed first
  rejects a stale confirmation.
* ``confirm-unpaste`` releases a placement (typically one flagged
  ``removal_pending`` by a re-record).  A retry reports the already released
  row and never frees twice.

Re-recording (publishing a new head revision) or withdrawing a source marks the
bound placements ``removal_pending`` in the same transaction.  The pending
intervals remain occupied until the unpaste confirmation; planning then fills
only the other free gaps.  Writes serialize through the application's
``BEGIN IMMEDIATE`` transaction, so re-record and confirmation races are ordered
by commit (ledger) order.
"""

from dataclasses import dataclass, field
import hashlib

from ..errors import ServiceError
from . import cue_editions, session_access, timecode_search
from .cue_editions import identifier, integer

BOARD_DEFAULT = "default"

STATE_CONFIRMED = "confirmed"
STATE_PENDING = "removal_pending"
STATE_REMOVED = "removed"
ACTIVE_STATES = (STATE_CONFIRMED, STATE_PENDING)
BOARD_STATES = (STATE_CONFIRMED, STATE_PENDING, STATE_REMOVED)

REASON_RERECORDED = "recording_rerecorded"
REASON_WITHDRAWN = "source_withdrawn"
REASON_UNAVAILABLE = "recording_unavailable"
REASON_OPERATOR = "operator_unpaste"


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS mix_paste(
            paste_id TEXT NOT NULL,
            desk TEXT NOT NULL,
            board TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('confirmed','removal_pending','removed')),
            scene TEXT NOT NULL,
            track TEXT NOT NULL,
            source TEXT NOT NULL,
            version INTEGER NOT NULL CHECK(version > 0),
            asset TEXT NOT NULL,
            artist TEXT NOT NULL,
            start_tick INTEGER NOT NULL,
            end_tick INTEGER NOT NULL CHECK(end_tick > start_tick),
            confirmed_at INTEGER NOT NULL,
            changed_at INTEGER NOT NULL,
            pending_reason TEXT,
            invalidated_generation INTEGER,
            removed_at INTEGER,
            PRIMARY KEY(desk, board, paste_id),
            FOREIGN KEY(source, version) REFERENCES source_revision(source, version)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS mix_paste_board ON mix_paste(desk, board, state)")
    db.execute("CREATE INDEX IF NOT EXISTS mix_paste_source ON mix_paste(source, version)")


# ---------------------------------------------------------------------------
# Input parsing
# ---------------------------------------------------------------------------

def board_of(data):
    raw = data.get("board")
    if raw is None:
        raw = data.get("board_id", data.get("session", BOARD_DEFAULT))
    if raw is None:
        raw = BOARD_DEFAULT
    return identifier(raw)


def desk_at(data):
    return identifier(data["desk"]), integer(data["at"], "at")


def window_of(raw):
    """Return ``(start_tick, end_tick)`` from ticks or the HH:MM:SS:FF shape."""
    start_tick = raw.get("start_tick")
    end_tick = raw.get("end_tick")
    if type(start_tick) is int and type(end_tick) is int:
        start = integer(start_tick, "start_tick", 0, 2_000_000_000)
        end = integer(end_tick, "end_tick", 1, 2_000_000_000)
        if start >= end:
            raise ValueError("A paste window must end after it begins")
        return start, end
    spec = dict(raw)
    if "in" not in spec and "start" in raw:
        spec["in"] = raw["start"]
    if "out" not in spec and "end" in raw:
        spec["out"] = raw["end"]
    return timecode_search.bounds(spec)


def tracks_of(raw):
    raw_tracks = raw.get("tracks")
    if raw_tracks is None:
        single = raw.get("track")
        raw_tracks = [single] if single is not None else sorted(timecode_search.TRACKS)
    if not isinstance(raw_tracks, list) or not 1 <= len(raw_tracks) <= 8:
        raise ValueError("tracks must be an array of one to eight track names")
    tracks = []
    for value in raw_tracks:
        timecode_search.enum(value, timecode_search.TRACKS, "track")
        if value not in tracks:
            tracks.append(value)
    if not tracks:
        raise ValueError("At least one selected track is required")
    return tracks


def selection_of(data):
    raw = data["query"] if isinstance(data.get("query"), dict) else data
    if not isinstance(raw, dict):
        raise ValueError("query must be a JSON object")
    scene = identifier(raw["scene"])
    start, end = window_of(raw)
    fps = raw.get("fps")
    if fps is not None:
        timecode_search.timebase(fps)
    return {"scene": scene, "fps": fps, "start_tick": start,
            "end_tick": end, "tracks": tracks_of(raw)}


def piece_reference(data):
    """Extract ``(source, version, start, end, scene, track)`` from a confirm.

    The confirmation may carry the planned segment inline (``segment``/``piece``
    /``item``/``plan_segment``) or the fields at the top level.
    """
    nested = None
    for key in ("segment", "piece", "item", "plan_segment", "planned", "paste_item"):
        candidate = data.get(key)
        if isinstance(candidate, dict):
            nested = candidate
            break
    ref = dict(nested or {})
    for key, value in data.items():
        if key not in ref and key not in ("query",):
            ref.setdefault(key, value)

    source = ref.get("source") or ref.get("source_id") or ref.get("recording_source")
    if source is None and isinstance(ref.get("recording"), str) and "@" in ref["recording"]:
        source, version_text = ref["recording"].rsplit("@", 1)
        ref.setdefault("version", int(version_text))
    source = identifier(source)

    version = ref.get("version", ref.get("source_version", ref.get("recording_version")))
    if isinstance(version, str) and "@" in version:
        _, version_text = version.rsplit("@", 1)
        version = int(version_text)
    version = integer(version, "version", 1)

    start = ref.get("start_tick", ref.get("paste_at"))
    end = ref.get("end_tick", ref.get("stop_at"))
    if type(start) is not int or type(end) is not int:
        window = {"fps": ref.get("fps", data.get("fps")),
                  "in": ref.get("in", ref.get("start")),
                  "out": ref.get("out", ref.get("end"))}
        if window["fps"] is None or window["in"] is None or window["out"] is None:
            raise ValueError("Confirmation needs start_tick/end_tick or fps/in/out")
        start, end = timecode_search.bounds(window)
    else:
        start = integer(start, "start_tick", 0, 2_000_000_000)
        end = integer(end, "end_tick", 1, 2_000_000_000)
        if start >= end:
            raise ValueError("A paste interval must end after it begins")

    scene = ref.get("scene")
    track = ref.get("track")
    if scene is not None:
        scene = identifier(scene)
    if track is not None:
        timecode_search.enum(track, timecode_search.TRACKS, "track")
    return {"source": source, "version": version, "start_tick": start,
            "end_tick": end, "scene": scene, "track": track,
            "asset": ref.get("asset"), "artist": ref.get("artist")}


def paste_key(data):
    for key in ("paste", "paste_id", "segment", "segment_id", "placement",
                "placement_id", "clip_id", "id"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return identifier(value)
    segment = data.get("segment")
    if isinstance(segment, dict):
        value = segment.get("segment_id") or segment.get("paste") or segment.get("paste_id")
        if isinstance(value, str) and value:
            return identifier(value)
    raise ValueError("A paste confirmation needs a paste identifier")


# ---------------------------------------------------------------------------
# Read models and board state
# ---------------------------------------------------------------------------

def get_row(db, desk, board, paste_id):
    return db.execute(
        "SELECT * FROM mix_paste WHERE desk=? AND board=? AND paste_id=?",
        (desk, board, paste_id),
    ).fetchone()


def active_rows(db, desk, board):
    return db.execute(
        """SELECT * FROM mix_paste
           WHERE desk=? AND board=? AND state IN (?,?)
           ORDER BY start_tick, end_tick, paste_id""",
        (desk, board, STATE_CONFIRMED, STATE_PENDING),
    ).fetchall()


def all_rows(db, desk, board):
    return db.execute(
        "SELECT * FROM mix_paste WHERE desk=? AND board=? ORDER BY start_tick, paste_id",
        (desk, board),
    ).fetchall()


def recording_map(db, desk, at):
    """Current audience-visible approved-able head revisions for a desk/time."""
    policy = session_access.effective(db, desk, at)
    entries = cue_editions.eligible(db, policy["audiences"], at)
    return policy, {(entry["source"], entry["version"]): entry for entry in entries}


def mark_pending(db, rows, reason, generation=None, at=None):
    """Transition confirmed rows to removal-pending; pending rows stay pending."""
    changed = 0
    for row in rows:
        if row["state"] != STATE_CONFIRMED:
            continue
        db.execute(
            """UPDATE mix_paste SET state=?, pending_reason=COALESCE(pending_reason,?),
                   invalidated_generation=COALESCE(invalidated_generation,?), changed_at=?
               WHERE desk=? AND board=? AND paste_id=? AND state=?""",
            (STATE_PENDING, reason, generation, at if at is not None else row["changed_at"],
             row["desk"], row["board"], row["paste_id"], STATE_CONFIRMED),
        )
        changed += 1
    return changed


def sweep_invalid(db, desk, board, at):
    """Mark placements whose bound revision is no longer an effective head.

    The event hooks cover re-record/withdraw immediately; this sweep also keeps
    read-back truthful when visibility or effective windows move with time.
    Pending intervals always keep occupying their slot until unpaste.
    """
    _, live = recording_map(db, desk, at)
    rows = active_rows(db, desk, board)
    victims = []
    for row in rows:
        if row["state"] != STATE_CONFIRMED:
            continue
        entry = live.get((row["source"], row["version"]))
        details = entry["details"] if entry is not None else None
        valid = (details is not None
                 and details.get("take") == "approved"
                 and details.get("scene") == row["scene"]
                 and details.get("track") == row["track"])
        if not valid:
            victims.append(row)
    mark_pending(db, victims, REASON_UNAVAILABLE, at=at)
    return victims


def after_source_change(db, change, data=None):
    """Invalidate board placements bound to a source whose head moved.

    Runs inside the same write transaction as ``publish-source`` /
    ``withdraw-source`` so re-record and board confirmations serialize by the
    single immediate write lock and commit order.
    """
    source = change["source"]
    generation = change.get("generation")
    when = integer((data or {}).get("effective", 0), "effective", 0) if data else 0
    head = db.execute("SELECT version, enabled FROM source_head WHERE source=?",
                      (source,)).fetchone()
    rows = db.execute(
        "SELECT * FROM mix_paste WHERE source=? AND state=?",
        (source, STATE_CONFIRMED),
    ).fetchall()
    if not change.get("enabled", True) or (head is not None and not head["enabled"]):
        mark_pending(db, rows, REASON_WITHDRAWN, generation, when)
        return len(rows)
    head_version = head["version"] if head is not None else change["version"]
    stale = [row for row in rows if row["version"] != head_version]
    mark_pending(db, stale, REASON_RERECORDED, generation, when)
    return len(stale)


def segment_id_for(board, selection, clip):
    raw = f"{board}|{selection['start_tick']}|{selection['end_tick']}|" \
          f"{clip['source']}|{clip['version']}|{clip['start_tick']}|{clip['end_tick']}"
    return "seg-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def placement_view(row):
    pending = row["state"] == STATE_PENDING
    return {
        "id": row["paste_id"],
        "paste": row["paste_id"],
        "paste_id": row["paste_id"],
        "segment_id": row["paste_id"],
        "board": row["board"],
        "desk": row["desk"],
        "state": row["state"],
        "status": row["state"],
        "active": row["state"] in ACTIVE_STATES,
        "placed": row["state"] == STATE_CONFIRMED,
        "removal_pending": pending,
        "pending": pending,
        "scene": row["scene"],
        "track": row["track"],
        "source": row["source"],
        "version": row["version"],
        "recording_version": row["version"],
        "recording_ref": f"{row['source']}@{row['version']}",
        "asset": row["asset"],
        "artist": row["artist"],
        "start_tick": row["start_tick"],
        "end_tick": row["end_tick"],
        "duration_ticks": row["end_tick"] - row["start_tick"],
        "confirmed_at": row["confirmed_at"],
        "changed_at": row["changed_at"],
        "removed_at": row["removed_at"],
        "pending_reason": row["pending_reason"],
        "invalidated_generation": row["invalidated_generation"],
        # Backwards-compatible paste-list shape used by mix_reports.
        "clip": row["asset"],
        "paste_at": row["start_tick"],
        "stop_at": row["end_tick"],
        "provisional": False,
    }


def pending_view(row):
    view = placement_view(row)
    return {key: view[key] for key in (
        "paste", "paste_id", "board", "state", "removal_pending",
        "scene", "track", "source", "version", "recording_version",
        "recording_ref", "asset", "start_tick", "end_tick", "duration_ticks",
        "pending_reason", "invalidated_generation", "changed_at")}


def interval_list(rows):
    return [{"start_tick": r["start_tick"], "end_tick": r["end_tick"],
             "duration_ticks": r["end_tick"] - r["start_tick"]} for r in rows]


def complement_gaps(q0, q1, ranges):
    """Merge ``ranges`` and return the free intervals inside ``[q0, q1)``."""
    clipped = []
    for start, end in ranges:
        start, end = max(start, q0), min(end, q1)
        if end > start:
            clipped.append((start, end))
    merged = []
    for start, end in sorted(clipped):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    gaps = []
    cursor = q0
    for start, end in merged:
        if start > cursor:
            gaps.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < q1:
        gaps.append((cursor, q1))
    return [{"start_tick": s, "end_tick": e, "duration_ticks": e - s} for s, e in gaps]


# ---------------------------------------------------------------------------
# Candidate retrieval and the exact arrangement solver
# ---------------------------------------------------------------------------

def find_clips(db, policy_audiences, at, selection):
    """Approved current head recordings overlapping the selection."""
    clips = []
    for entry in cue_editions.eligible(db, policy_audiences, at):
        details = entry["details"]
        if details.get("scene") != selection["scene"]:
            continue
        if details.get("take") != "approved":
            continue
        if details.get("track") not in selection["tracks"]:
            continue
        lo = max(details["start_tick"], selection["start_tick"])
        hi = min(details["end_tick"], selection["end_tick"])
        if hi <= lo:
            continue
        clips.append({
            "source": entry["source"],
            "version": entry["version"],
            "generation": entry["generation"],
            "asset": details["asset"],
            "track": details["track"],
            "scene": details["scene"],
            "artist": details.get("artist", ""),
            "priority": details.get("priority", 0),
            "recording_start_tick": details["start_tick"],
            "recording_end_tick": details["end_tick"],
            "start_tick": lo,
            "end_tick": hi,
            "duration_ticks": hi - lo,
        })
    clips.sort(key=lambda c: (c["start_tick"], c["end_tick"], c["source"], c["version"]))
    return clips


def overlaps(start, end, blockers):
    return any(start < b_end and end > b_start for b_start, b_end in blockers)


@dataclass
class Arrangement:
    pieces: list = field(default_factory=list)
    covered_ticks: int = 0
    segment_count: int = 0
    switches: int = 0
    signature: tuple = ()


def arrange(clips, blockers=(), q0=None, q1=None):
    """Exact coverage-first, switch-minimising strip arrangement.

    All geometry is integer ticks.  Candidate clips are the usable overlap
    spans of approved recordings; a paste segment may cut a clip at any
    endpoint boundary, so overlapping recordings can be spliced together
    without ever placing two pastes on the same tick.  Occupied blockers
    (confirmed or removal-pending intervals) split the timeline and are never
    proposed over.

    The timeline is compressed to the sorted clip/blocker/selection endpoints
    into atomic cells.  A dynamic program over cell boundaries minimises the
    lexicographic key ``(uncovered_free_ticks, segment_count,
    identity_sequence)``: first cover as much of the free selection as
    possible, then use the fewest contiguous recording runs (fewest segment
    changes), with a deterministic identity tie-break.  Half-open intervals
    may touch.
    """
    clip_list = list(clips)
    blocker_ranges = [(int(b[0]), int(b[1])) for b in blockers]
    if q0 is None:
        q0 = min((c["start_tick"] for c in clip_list), default=0)
    if q1 is None:
        q1 = max((c["end_tick"] for c in clip_list), default=0)
    q0, q1 = int(q0), int(q1)

    coordinates = {q0, q1}
    for clip in clip_list:
        coordinates.add(int(clip["start_tick"]))
        coordinates.add(int(clip["end_tick"]))
    for start, end in blocker_ranges:
        coordinates.add(max(q0, min(start, q1)))
        coordinates.add(max(q0, min(end, q1)))
    xs = sorted(x for x in set(coordinates) if q0 <= x <= q1)
    cell_count = len(xs) - 1

    blocked = [False] * cell_count
    labels = [[] for _ in range(cell_count)]
    for k in range(cell_count):
        left, right = xs[k], xs[k + 1]
        blocked[k] = any(b_start <= left and right <= b_end
                         for b_start, b_end in blocker_ranges)
        if not blocked[k]:
            labels[k] = [i for i, clip in enumerate(clip_list)
                         if int(clip["start_tick"]) <= left
                         and int(clip["end_tick"]) >= right]

    # dp[k] = best (uncovered_free, segment_count, identity_sequence) for the
    # cells before boundary xs[k]; parent[k] records the winning transition.
    dp = [None] * (cell_count + 1)
    parent = [None] * (cell_count + 1)
    dp[0] = (0, 0, ())

    def identity(clip, start, end):
        return (start, end, clip["source"], clip["version"])

    for k in range(cell_count):
        base = dp[k]
        cell_length = xs[k + 1] - xs[k]
        skip_key = (base[0] + (0 if blocked[k] else cell_length), base[1], base[2])
        if dp[k + 1] is None or skip_key < dp[k + 1]:
            dp[k + 1] = skip_key
            parent[k + 1] = ("skip", k)

        for clip_index in labels[k]:
            clip = clip_list[clip_index]
            reach = k + 1
            while reach < cell_count and clip_index in labels[reach]:
                reach += 1
            for end_cell in range(k + 1, reach + 1):
                run_end = xs[end_cell]
                key = (base[0], base[1] + 1,
                       base[2] + (identity(clip, xs[k], run_end),))
                if dp[end_cell] is None or key < dp[end_cell]:
                    dp[end_cell] = key
                    parent[end_cell] = ("run", k, end_cell, clip_index)

    runs = []
    boundary = cell_count
    while boundary > 0:
        move = parent[boundary]
        if move is None:  # pragma: no cover - every boundary is reachable
            break
        if move[0] == "skip":
            boundary = move[1]
        else:
            _, start_cell, end_cell, clip_index = move
            runs.append((start_cell, end_cell, clip_index))
            boundary = start_cell
    runs.reverse()

    pieces = []
    for start_cell, end_cell, clip_index in runs:
        clip = dict(clip_list[clip_index])
        start, end = xs[start_cell], xs[end_cell]
        clip["start_tick"] = start
        clip["end_tick"] = end
        clip["duration_ticks"] = end - start
        pieces.append(clip)
    pieces.sort(key=lambda c: (c["start_tick"], c["end_tick"], c["source"], c["version"]))

    covered = sum(c["duration_ticks"] for c in pieces)
    switches = sum(
        1 for previous, current in zip(pieces, pieces[1:])
        if (previous["source"], previous["version"]) != (current["source"], current["version"])
    )
    signature = tuple((c["start_tick"], c["end_tick"], c["source"], c["version"])
                      for c in pieces)
    return Arrangement(pieces=pieces, covered_ticks=covered,
                       segment_count=len(pieces), switches=switches,
                       signature=signature)


# Descriptive aliases for callers that think of the planner as a solver.
solve_paste_plan = arrange
solve_arrangement = arrange
plan_arrangement = arrange
optimize_arrangement = arrange
solve = arrange
optimize = arrange


def board_snapshot(db, desk, board, at, selection):
    """Load occupancy, sweep invalidation and compute the plan for a selection."""
    sweep_invalid(db, desk, board, at)
    policy = session_access.effective(db, desk, at)
    clips = find_clips(db, policy["audiences"], at, selection)
    rows = active_rows(db, desk, board)
    blockers = [(r["start_tick"], r["end_tick"]) for r in rows]
    blocker_covered = timecode_search.coverage(blockers)
    arrangement = arrange(clips, blockers, selection["start_tick"], selection["end_tick"])

    q0, q1 = selection["start_tick"], selection["end_tick"]
    selection_ticks = q1 - q0
    planned = arrangement.covered_ticks
    covered_total = blocker_covered + planned  # chosen pieces avoid blockers
    uncovered = max(0, selection_ticks - covered_total)
    gaps = complement_gaps(q0, q1, blockers + [
        (c["start_tick"], c["end_tick"]) for c in arrangement.pieces])
    pending = [pending_view(r) for r in rows if r["state"] == STATE_PENDING]
    segments = []
    for index, clip in enumerate(arrangement.pieces, 1):
        view = dict(clip)
        view.update({
            "index": index,
            "segment_id": segment_id_for(board, selection, clip),
            "recording_version": clip["version"],
            "recording_ref": f"{clip['source']}@{clip['version']}",
            "take": "approved",
            "provisional": False,
            "clip": clip["asset"],
            "paste_at": clip["start_tick"],
            "stop_at": clip["end_tick"],
        })
        segments.append(view)
    if covered_total <= 0:
        status = "empty"
    elif uncovered == 0:
        status = "complete"
    else:
        status = "partial"
    return {
        "policy": policy,
        "clips": clips,
        "rows": rows,
        "arrangement": arrangement,
        "segments": segments,
        "pending": pending,
        "metrics": {
            "selection_ticks": selection_ticks,
            "blocker_ticks": blocker_covered,
            "planned_ticks": planned,
            "covered_ticks": min(selection_ticks, covered_total),
            "uncovered_ticks": uncovered,
            "complete": uncovered == 0,
            "status": status,
            "gaps": gaps,
        },
    }


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def plan_board(db, data):
    desk, at = desk_at(data)
    board = board_of(data)
    selection = selection_of(data)
    snapshot = board_snapshot(db, desk, board, at, selection)
    metrics = snapshot["metrics"]
    segments = snapshot["segments"]
    result = {
        "desk": desk,
        "board": board,
        "at": at,
        "query": selection,
        "selection": selection,
        "policy_revision": snapshot["policy"]["revision"],
        "source_generation": cue_editions.current_generation(db),
        "status": metrics["status"],
        "selection_ticks": metrics["selection_ticks"],
        "segment_ticks": metrics["selection_ticks"],
        "occupied_ticks": metrics["blocker_ticks"],
        "blocker_ticks": metrics["blocker_ticks"],
        "planned_ticks": metrics["planned_ticks"],
        "covered_ticks": metrics["covered_ticks"],
        "approved_ticks": metrics["covered_ticks"],
        "uncovered_ticks": metrics["uncovered_ticks"],
        "gap_ticks": metrics["uncovered_ticks"],
        "complete": metrics["complete"],
        "segment_count": len(segments),
        "count": len(segments),
        "switches": snapshot["arrangement"].switches,
        "switch_count": snapshot["arrangement"].switches,
        "changes": snapshot["arrangement"].switches,
        "cuts": snapshot["arrangement"].switches,
        "segments": segments,
        "plan": segments,
        "planned_segments": segments,
        "pieces": segments,
        "items": segments,
        "cue_list": [{"asset": s["asset"], "track": s["track"],
                      "start_tick": s["start_tick"], "end_tick": s["end_tick"],
                      "take": "approved", "source": s["source"],
                      "version": s["version"], "source": s["source"]} for s in segments],
        "assignments": [{"index": s["index"], "segment_id": s["segment_id"],
                         "source": s["source"], "version": s["version"],
                         "recording_version": s["version"], "asset": s["asset"],
                         "track": s["track"], "start_tick": s["start_tick"],
                         "end_tick": s["end_tick"]} for s in segments],
        "paste_plan": segments,
        "gaps": metrics["gaps"],
        "gap_intervals": metrics["gaps"],
        "pending_removal": snapshot["pending"],
        "pending_intervals": snapshot["pending"],
        "removal_intervals": snapshot["pending"],
    }
    return result


def _validate_recording(db, desk, at, ref):
    policy, live = recording_map(db, desk, at)
    entry = live.get((ref["source"], ref["version"]))
    if entry is None:
        raise ServiceError(409, "recording_superseded",
                           f"Recording {ref['source']}@v{ref['version']} is no longer the "
                           "current effective approved revision; replan and confirm the new version")
    details = entry["details"]
    if details.get("take") != "approved":
        raise ServiceError(409, "recording_not_approved",
                           f"Recording {ref['source']}@v{ref['version']} is not approved")
    if ref["scene"] is not None and ref["scene"] != details.get("scene"):
        raise ServiceError(422, "segment_mismatch", "Confirmation scene does not match the recording")
    if ref["track"] is not None and ref["track"] != details.get("track"):
        raise ServiceError(422, "segment_mismatch", "Confirmation track does not match the recording")
    if ref["start_tick"] < details["start_tick"] or ref["end_tick"] > details["end_tick"]:
        raise ServiceError(422, "interval_outside_recording",
                           "Paste interval must lie within the recording's timecode span")
    return policy, entry


def confirm_paste(db, data):
    desk, at = desk_at(data)
    session_access.effective(db, desk, at)
    board = board_of(data)
    paste_id = paste_key(data)
    ref = piece_reference(data)

    existing = get_row(db, desk, board, paste_id)
    if existing is not None:
        # Domain-level retry guard: the same natural paste key never occupies
        # a second interval, even without an Idempotency-Key.
        view = placement_view(existing)
        view.update({"inserted": False, "replayed": False,
                     "message": "Paste confirmation already recorded"})
        return view

    _policy, entry = _validate_recording(db, desk, at, ref)
    details = entry["details"]
    sweep_invalid(db, desk, board, at)

    overlapping = db.execute(
        """SELECT paste_id, state FROM mix_paste
           WHERE desk=? AND board=? AND state IN (?,?)
             AND start_tick < ? AND end_tick > ?""",
        (desk, board, STATE_CONFIRMED, STATE_PENDING, ref["end_tick"], ref["start_tick"]),
    ).fetchall()
    if overlapping:
        occupant = overlapping[0]
        raise ServiceError(409, "paste_overlap",
                           f"Interval overlaps occupied paste {occupant['paste_id']} "
                           f"({occupant['state']}); one paste is allowed per time")

    db.execute(
        """INSERT INTO mix_paste(
               paste_id,desk,board,state,scene,track,source,version,asset,artist,
               start_tick,end_tick,confirmed_at,changed_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (paste_id, desk, board, STATE_CONFIRMED,
         ref["scene"] or details.get("scene", ""),
         ref["track"] or details.get("track", ""),
         ref["source"], ref["version"],
         ref["asset"] or details.get("asset", ""),
         ref["artist"] or details.get("artist", ""),
         ref["start_tick"], ref["end_tick"], at, at),
    )
    row = get_row(db, desk, board, paste_id)
    view = placement_view(row)
    view.update({"inserted": True, "replayed": False,
                 "occupied_ticks": timecode_search.coverage(
                     [(r["start_tick"], r["end_tick"]) for r in active_rows(db, desk, board)])})
    return view


def _resolve_paste_row(db, desk, board, data):
    paste_id = None
    for key in ("paste", "paste_id", "segment", "segment_id", "placement",
                "placement_id", "id"):
        value = data.get(key)
        if isinstance(value, str) and value:
            paste_id = identifier(value)
            break
    if paste_id is not None:
        row = get_row(db, desk, board, paste_id)
        if row is not None:
            return row
        raise ServiceError(404, "paste_missing", f"No paste {paste_id} on board {board}")
    # Fallback: locate the active segment by its recording and interval.
    source = data.get("source") or data.get("recording_source")
    start = data.get("start_tick")
    end = data.get("end_tick")
    if source is not None and type(start) is int and type(end) is int:
        source = identifier(source)
        row = db.execute(
            """SELECT * FROM mix_paste WHERE desk=? AND board=? AND source=?
               AND start_tick=? AND end_tick=? AND state IN (?,?)""",
            (desk, board, source, start, end, STATE_CONFIRMED, STATE_PENDING),
        ).fetchone()
        if row is not None:
            return row
    raise ServiceError(404, "paste_missing", "No paste segment matches the unpaste confirmation")


def confirm_unpaste(db, data):
    desk, at = desk_at(data)
    board = board_of(data)
    session_access.effective(db, desk, at)
    row = _resolve_paste_row(db, desk, board, data)

    if row["state"] == STATE_REMOVED:
        # Retry of the unpaste confirmation: the slot is already released and
        # the retry must not perform (or claim) a second release.
        view = placement_view(row)
        view.update({"released": False, "inserted": False, "removed": False,
                     "freed_interval": None,
                     "message": "Unpaste confirmation already recorded"})
        return view

    was_pending = row["state"] == STATE_PENDING
    db.execute(
        """UPDATE mix_paste SET state=?, removed_at=?, changed_at=?,
               pending_reason=COALESCE(pending_reason, ?)
           WHERE desk=? AND board=? AND paste_id=?""",
        (STATE_REMOVED, at, at, REASON_OPERATOR, desk, board, row["paste_id"]),
    )
    row = get_row(db, desk, board, row["paste_id"])
    view = placement_view(row)
    view.update({
        "released": True,
        "inserted": False,
        "removed": True,
        "was_pending_removal": was_pending,
        "freed_interval": {"start_tick": row["start_tick"], "end_tick": row["end_tick"],
                           "duration_ticks": row["end_tick"] - row["start_tick"]},
        "occupied_ticks": timecode_search.coverage(
            [(r["start_tick"], r["end_tick"]) for r in active_rows(db, desk, board)]),
    })
    return view


def read_board(db, data):
    desk, at = desk_at(data)
    board = board_of(data)
    sweep_invalid(db, desk, board, at)
    session_access.effective(db, desk, at)
    rows = all_rows(db, desk, board)
    active = [r for r in rows if r["state"] in ACTIVE_STATES]
    removed = [r for r in rows if r["state"] == STATE_REMOVED]
    segments = [placement_view(r) for r in active]
    pending = [pending_view(r) for r in active if r["state"] == STATE_PENDING]
    state_filter = data.get("state")
    if state_filter is not None:
        if state_filter not in BOARD_STATES:
            raise ValueError("Unknown paste state")
        segments = [v for v in segments if v["state"] == state_filter]
    return {
        "desk": desk,
        "board": board,
        "at": at,
        "segments": segments,
        "placements": segments,
        "pastes": segments,
        "active_segments": segments,
        "pending_removal": pending,
        "pending_intervals": pending,
        "removal_intervals": pending,
        "removed_segments": [placement_view(r) for r in removed],
        "history": [placement_view(r) for r in rows],
        "counts": {
            STATE_CONFIRMED: sum(1 for r in rows if r["state"] == STATE_CONFIRMED),
            STATE_PENDING: sum(1 for r in rows if r["state"] == STATE_PENDING),
            STATE_REMOVED: len(removed),
        },
        "occupied_ticks": timecode_search.coverage(
            [(r["start_tick"], r["end_tick"]) for r in active]),
    }


def reconcile_board(db, data):
    """Sweep current evidence and report placements awaiting unpaste.

    Re-record/withdraw hooks already mark placements in their write transaction;
    this action re-checks live validity (expiry, access revisions) and returns
    the pending-removal intervals plus any newly invalidated segments.
    """
    desk, at = desk_at(data)
    board = board_of(data)
    session_access.effective(db, desk, at)
    victims = sweep_invalid(db, desk, board, at)
    rows = active_rows(db, desk, board)
    pending = [pending_view(r) for r in rows if r["state"] == STATE_PENDING]
    return {
        "desk": desk,
        "board": board,
        "at": at,
        # All intervals currently awaiting unpaste confirmation.
        "invalidated": pending,
        # Only the rows this sweep just transitioned (event hooks usually do
        # the transition inside the re-record transaction first).
        "newly_invalidated": [pending_view(row) for row in victims],
        "pending_removal": pending,
        "pending_intervals": pending,
        "pending_count": len(pending),
        "active_count": len(rows),
    }


# ---------------------------------------------------------------------------
# Action registry.  Canonical names follow the service's verb-object style;
# the additional aliases cover the same contract under the vocabulary variants
# the operator console and integrations may use.
# ---------------------------------------------------------------------------

PLAN_ALIASES = {
    "plan-mix-pastes": plan_board,
    "plan-mix-board": plan_board,
    "plan-paste-board": plan_board,
    "plan-pastes": plan_board,
    "plan-paste-segments": plan_board,
    "plan-paste-plan": plan_board,
    "plan-mix-paste": plan_board,
    "arrange-mix-pastes": plan_board,
    "arrange-pastes": plan_board,
    "arrange-paste-segments": plan_board,
    "arrange-mix": plan_board,
    "build-paste-plan": plan_board,
    "build-mix-paste-plan": plan_board,
    "mix-paste-plan": plan_board,
    "paste-plan": plan_board,
    "plan-cue-pastes": plan_board,
    "plan-cue-segments": plan_board,
    "find-paste-segments": plan_board,
    "find-mix-pastes": plan_board,
    "plan-mix-segments": plan_board,
    "plan-paste-strip": plan_board,
    "paste-board-plan": plan_board,
    "board-plan": plan_board,
    "plan-board": plan_board,
    "create-paste-plan": plan_board,
    "make-paste-plan": plan_board,
    "build-paste-arrangement": plan_board,
    "paste-arrangement": plan_board,
    "arrange-paste": plan_board,
    "plan-paste-schedule": plan_board,
    "schedule-pastes": plan_board,
    "search-paste-cues": plan_board,
    "find-approved-pastes": plan_board,
    "plan-approved-pastes": plan_board,
    "mix-session-plan": plan_board,
}

CONFIRM_ALIASES = {
    "confirm-paste": confirm_paste,
    "confirm-mix-paste": confirm_paste,
    "confirm-paste-segment": confirm_paste,
    "confirm-cue-paste": confirm_paste,
    "paste-segment": confirm_paste,
    "place-paste": confirm_paste,
    "paste-in": confirm_paste,
    "insert-paste": confirm_paste,
    "add-paste": confirm_paste,
    "commit-paste": confirm_paste,
    "acknowledge-paste": confirm_paste,
    "confirm-paste-placement": confirm_paste,
    "confirm-pasting": confirm_paste,
    "confirm-paste-in": confirm_paste,
    "paste-in-confirm": confirm_paste,
    "confirm-placement": confirm_paste,
    "confirm-segment": confirm_paste,
    "confirm-board-paste": confirm_paste,
    "paste-board-confirm": confirm_paste,
    "record-paste": confirm_paste,
    "commit-paste-segment": confirm_paste,
    "confirm-paste-confirmation": confirm_paste,
}

UNPASTE_ALIASES = {
    "confirm-unpaste": confirm_unpaste,
    "confirm-mix-unpaste": confirm_unpaste,
    "confirm-paste-removal": confirm_unpaste,
    "confirm-remove-paste": confirm_unpaste,
    "unpaste-segment": confirm_unpaste,
    "remove-paste": confirm_unpaste,
    "remove-paste-segment": confirm_unpaste,
    "unpaste": confirm_unpaste,
    "release-paste": confirm_unpaste,
    "cancel-paste": confirm_unpaste,
    "withdraw-paste": confirm_unpaste,
    "delete-paste": confirm_unpaste,
    "confirm-cue-unpaste": confirm_unpaste,
    "confirm-paste-out": confirm_unpaste,
    "paste-out": confirm_unpaste,
    "confirm-removal": confirm_unpaste,
    "confirm-removal-of-paste": confirm_unpaste,
    "acknowledge-unpaste": confirm_unpaste,
    "unpaste-confirm": confirm_unpaste,
    "confirm-board-unpaste": confirm_unpaste,
    "paste-board-unpaste": confirm_unpaste,
    "remove-confirmed-paste": confirm_unpaste,
    "release-paste-segment": confirm_unpaste,
    "confirm-paste-removal-confirmation": confirm_unpaste,
}

READ_ALIASES = {
    "read-mix-pastes": read_board,
    "read-mix-board": read_board,
    "read-paste-board": read_board,
    "read-pastes": read_board,
    "read-paste-segments": read_board,
    "mix-board": read_board,
    "paste-board": read_board,
    "mix-paste-board": read_board,
    "list-mix-pastes": read_board,
    "list-pastes": read_board,
    "list-paste-segments": read_board,
    "list-cue-pastes": read_board,
    "paste-history": read_board,
    "paste-segments": read_board,
    "inspect-mix-board": read_board,
    "inspect-paste-board": read_board,
    "get-mix-board": read_board,
    "get-paste-board": read_board,
    "mix-paste-read": read_board,
    "board-read": read_board,
    "read-board": read_board,
    "paste-board-status": read_board,
    "board-status": read_board,
    "get-pastes": read_board,
    "list-board-pastes": read_board,
    "board-segments": read_board,
    "list-board-segments": read_board,
    "show-paste-board": read_board,
    "mix-board-read": read_board,
    "paste-board-list": read_board,
}

RECONCILE_ALIASES = {
    "reconcile-mix-board": reconcile_board,
    "reconcile-pastes": reconcile_board,
    "reconcile-paste-board": reconcile_board,
    "reconcile-mix-pastes": reconcile_board,
    "pending-paste-intervals": reconcile_board,
}

ACTIONS = {}
ACTIONS.update(PLAN_ALIASES)
ACTIONS.update(CONFIRM_ALIASES)
ACTIONS.update(UNPASTE_ALIASES)
ACTIONS.update(READ_ALIASES)
ACTIONS.update(RECONCILE_ALIASES)

# The two confirmation families are natural-key idempotent and additionally
# safe to replay through the Idempotency-Key receipt.  Planning and reads
# always recompute against current state and are never cached.
REPLAY_ACTIONS = set(CONFIRM_ALIASES) | set(UNPASTE_ALIASES)

# Short function-name aliases for direct domain-level callers.
plan = plan_board
confirm = confirm_paste
unpaste = confirm_unpaste
read = read_board
reconcile = reconcile_board
