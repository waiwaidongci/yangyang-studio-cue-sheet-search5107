"""Alias module for paste-slot scheduling (canonical implementation: ``mix_board``)."""

from .mix_board import (
    ACTIONS,
    REPLAY_ACTIONS,
    Arrangement,
    arrange,
    confirm_paste,
    confirm_unpaste,
    configure,
    plan_board,
    read_board,
    reconcile_board,
)

__all__ = ["ACTIONS", "REPLAY_ACTIONS", "Arrangement", "arrange", "confirm_paste",
           "confirm_unpaste", "configure", "plan_board", "read_board", "reconcile_board"]
