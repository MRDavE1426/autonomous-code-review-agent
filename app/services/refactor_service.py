"""AI refactoring engine: prompt building, parsing and proposal validation."""

from __future__ import annotations

import ast
import logging
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

from app.config.settings import get_settings
from app.services.llm_service import LLMError, get_llm_service
from app.tools.linter_tool import run_lint

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are a senior Python engineer performing code review refactoring.
Rules you MUST follow:
- Fix every reported lint/style issue and make the code Black-formatted and Flake8 clean.
- Preserve the original business logic and observable behaviour exactly.
- Never remove or rename existing functions, classes or public names.
- Do not add new third-party dependencies or imports that are not needed.
- Follow the reviewer feedback exactly if any is provided.
- Return the COMPLETE file, never a fragment, and never use placeholders such as
  '...' or '# rest of code'.
Reply format: first a short bullet list explaining the important changes, then the
full refactored file inside ONE ```python fenced code block. Nothing after the block."""

_FENCE_RE = re.compile(r"```(?:python|py)?[ \t]*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(
    r"(#\s*\.\.\.|#\s*(rest|remaining)\s+of\s+(the\s+)?(code|file)|#\s*unchanged|^\s*\.\.\.\s*$)",
    re.IGNORECASE | re.MULTILINE,
)


class RefactorError(Exception):
    """The model could not produce an acceptable proposal."""


@dataclass
class RefactorResult:
    code: str
    summary: str
    attempts: int
    issues: List[str] = field(default_factory=list)  # remaining non-blocking issues


def extract_code_and_summary(reply: str) -> tuple[str, str]:
    """Split an LLM reply into (code, explanation). Raises RefactorError."""
    blocks = _FENCE_RE.findall(reply)
    if not blocks:
        raise RefactorError("LLM reply did not contain a fenced python code block")
    code = max(blocks, key=len).rstrip() + "\n"
    summary = _FENCE_RE.sub("", reply).strip()
    return code, summary or "No explanation provided."


def _top_level_names(tree: ast.AST) -> Set[str]:
    names: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
    return names


def _imported_roots(tree: ast.AST) -> Set[str]:
    roots: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    return roots


def check_proposal(original: str, proposed: str) -> List[str]:
    """Blocking problems with a proposal (syntax, removed code, new dependencies)."""
    problems: List[str] = []
    try:
        new_tree = ast.parse(proposed)
    except SyntaxError as exc:
        return [f"Proposed code has a syntax error: {exc.msg} (line {exc.lineno})"]
    if not proposed.strip():
        return ["Proposed code is empty"]
    if _PLACEHOLDER_RE.search(proposed) and not _PLACEHOLDER_RE.search(original):
        problems.append("Proposed code contains placeholder text (incomplete code)")
    try:
        old_tree = ast.parse(original)
    except SyntaxError:
        return problems  # nothing to compare against
    missing = _top_level_names(old_tree) - _top_level_names(new_tree)
    if missing:
        problems.append(f"Functions/classes removed or renamed: {sorted(missing)}")
    stdlib = set(getattr(sys, "stdlib_module_names", set()))
    added = _imported_roots(new_tree) - _imported_roots(old_tree) - stdlib
    if added:
        problems.append(f"New third-party dependencies introduced: {sorted(added)}")
    return problems


def build_prompt(
    filename: str,
    original: str,
    lint_errors: List[str],
    reviewer_feedback: Optional[str] = None,
    previous_proposal: Optional[str] = None,
    extra_problems: Optional[List[str]] = None,
) -> str:
    parts = [f"File: {filename}", "", "ORIGINAL SOURCE:", "```python", original.rstrip(), "```"]
    errors = "\n".join(f"- {e}" for e in lint_errors) or "- (none reported)"
    parts += ["", "LINT / STYLE ISSUES TO FIX:", errors]
    if reviewer_feedback:
        parts += ["", "HUMAN REVIEWER FEEDBACK (mandatory to follow):", reviewer_feedback]
    if previous_proposal:
        parts += [
            "",
            "PREVIOUS PROPOSAL THAT THE REVIEWER REJECTED:",
            "```python",
            previous_proposal.rstrip(),
            "```",
        ]
    if extra_problems:
        parts += ["", "YOUR LAST ATTEMPT WAS INVALID, FIX THESE PROBLEMS:"]
        parts += [f"- {p}" for p in extra_problems]
    return "\n".join(parts)


class RefactorService:
    def __init__(self, llm: Any = None) -> None:
        self._llm = llm

    @property
    def llm(self) -> Any:
        return self._llm or get_llm_service()

    def refactor_file(
        self,
        filename: str,
        original: str,
        lint_errors: List[str],
        reviewer_feedback: Optional[str] = None,
        previous_proposal: Optional[str] = None,
    ) -> RefactorResult:
        """Generate, validate and (if needed) retry a refactor proposal."""
        retries = get_settings().max_refactor_retries
        problems: List[str] = []
        last_error = "no attempt made"
        for attempt in range(1, retries + 2):
            prompt = build_prompt(
                filename,
                original,
                lint_errors,
                reviewer_feedback,
                previous_proposal,
                problems if attempt > 1 else None,
            )
            reply = self.llm.complete(SYSTEM_PROMPT, prompt)  # LLMError propagates
            try:
                code, summary = extract_code_and_summary(reply)
            except RefactorError as exc:
                problems, last_error = [str(exc)], str(exc)
                logger.warning("%s attempt %d: %s", filename, attempt, exc)
                continue
            problems = check_proposal(original, code)
            if not problems:
                lint = run_lint(code)
                if lint["overall_status"] == "passed":
                    return RefactorResult(code, summary, attempt)
                problems = [f"Still has lint issues: {e}" for e in lint["lint_errors"][:15]]
                if attempt == retries + 1:
                    # valid + behaviour-preserving, but not lint clean: surface it.
                    return RefactorResult(code, summary, attempt, issues=problems)
            last_error = "; ".join(problems)
            logger.warning("%s attempt %d rejected: %s", filename, attempt, last_error)
        raise RefactorError(f"No valid refactor after {retries + 1} attempts: {last_error}")


_service: Optional[RefactorService] = None


def get_refactor_service() -> RefactorService:
    global _service
    if _service is None:
        _service = RefactorService()
    return _service


def reset_refactor_service() -> None:
    global _service
    _service = None


__all__ = [
    "LLMError",
    "RefactorError",
    "RefactorResult",
    "RefactorService",
    "check_proposal",
    "build_prompt",
    "extract_code_and_summary",
    "get_refactor_service",
    "reset_refactor_service",
]
