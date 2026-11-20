"""Conditional edge functions for the review graph."""

from __future__ import annotations

from langgraph.graph import END

from app.graph.state import STATUS_FAILED, STATUS_NO_CHANGES, ReviewState

APPLY = "apply_changes_node"
REFACTOR = "propose_refactor_node"
LINT = "lint_code_node"
VALIDATE = "validate_refactor_node"
GATE = "approval_gate_node"


def route_after_fetch(state: ReviewState) -> str:
    if state.get("review_status") in (STATUS_FAILED, STATUS_NO_CHANGES):
        return END
    return LINT


def route_after_refactor(state: ReviewState) -> str:
    return END if state.get("review_status") == STATUS_FAILED else VALIDATE


def route_after_approval(state: ReviewState) -> str:
    """Decide the path after the approval gate.

    * undecided (None): head to the write node; ``interrupt_before`` pauses there.
    * approved: write node.
    * rejected: back to propose_refactor_node, unless the retry budget is spent.
    """
    decision = state.get("is_approved")
    if decision is False:
        if state.get("iteration_count", 0) >= state.get("max_iterations", 3):
            return END
        return REFACTOR
    return APPLY
