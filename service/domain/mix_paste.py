"""Alias module for the mixing-desk paste board (canonical: ``mix_board``)."""

from .mix_board import (
    ACTIONS,
    REPLAY_ACTIONS,
    Arrangement,
    active_rows,
    after_source_change,
    arrange,
    board_of,
    complement_gaps,
    confirm_paste,
    confirm_unpaste,
    configure,
    find_clips,
    get_row,
    mark_pending,
    paste_key,
    pending_view,
    piece_reference,
    plan_board,
    placement_view,
    read_board,
    recording_map,
    selection_of,
    sweep_invalid,
    tracks_of,
    window_of,
)

__all__ = [
    "ACTIONS", "REPLAY_ACTIONS", "Arrangement", "active_rows", "after_source_change",
    "arrange", "board_of", "complement_gaps", "confirm_paste", "confirm_unpaste",
    "configure", "find_clips", "get_row", "mark_pending", "paste_key", "pending_view",
    "piece_reference", "plan_board", "placement_view", "read_board", "recording_map",
    "selection_of", "sweep_invalid", "tracks_of", "window_of",
]
