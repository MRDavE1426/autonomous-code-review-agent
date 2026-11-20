"""StateGraph assembly with a persistent SQLite checkpointer and HITL interrupt."""

from __future__ import annotations

import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any, Optional

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from app.config.settings import get_settings
from app.graph.nodes import (
    approval_gate_node,
    apply_changes_node,
    fetch_pr_node,
    lint_code_node,
    propose_refactor_node,
    validate_refactor_node,
)
from app.graph.routing import (
    APPLY,
    GATE,
    LINT,
    REFACTOR,
    VALIDATE,
    route_after_approval,
    route_after_fetch,
    route_after_refactor,
)
from app.graph.state import ReviewState

logger = logging.getLogger(__name__)


def build_workflow(checkpointer: Any):
    """Compile the review graph. The write node is guarded by interrupt_before."""
    graph = StateGraph(ReviewState)
    graph.add_node("fetch_pr_node", fetch_pr_node)
    graph.add_node(LINT, lint_code_node)
    graph.add_node(REFACTOR, propose_refactor_node)
    graph.add_node(VALIDATE, validate_refactor_node)
    graph.add_node(GATE, approval_gate_node)
    graph.add_node(APPLY, apply_changes_node)

    graph.add_edge(START, "fetch_pr_node")
    graph.add_conditional_edges("fetch_pr_node", route_after_fetch, [LINT, END])
    graph.add_edge(LINT, REFACTOR)
    graph.add_conditional_edges(REFACTOR, route_after_refactor, [VALIDATE, END])
    graph.add_edge(VALIDATE, GATE)
    graph.add_conditional_edges(GATE, route_after_approval, [APPLY, REFACTOR, END])
    graph.add_edge(APPLY, END)
    return graph.compile(checkpointer=checkpointer, interrupt_before=[APPLY])


_lock = threading.Lock()
_workflow: Optional[Any] = None
_connection: Optional[sqlite3.Connection] = None


def get_workflow():
    """Process-wide compiled graph backed by SqliteSaver at DATABASE_PATH."""
    global _workflow, _connection
    with _lock:
        if _workflow is None:
            path = Path(get_settings().database_path)
            if str(path) != ":memory:":
                path.parent.mkdir(parents=True, exist_ok=True)
            _connection = sqlite3.connect(str(path), check_same_thread=False)
            saver = SqliteSaver(_connection)
            saver.setup()
            _workflow = build_workflow(saver)
            logger.info("Workflow ready (checkpointer: %s)", path)
        return _workflow


def reset_workflow() -> None:
    """Close the SQLite connection and forget the compiled graph (tests/shutdown)."""
    global _workflow, _connection
    with _lock:
        if _connection is not None:
            _connection.close()
        _workflow, _connection = None, None
