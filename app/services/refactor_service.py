"""AI refactoring engine: prompt building, parsing and proposal validation."""

from __future__ import annotations

import ast
import logging
import re
import sys
from collections import Counter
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


_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _qualified_defs(tree: ast.AST) -> Dict[str, ast.AST]:
    """Map dotted qualified name -> function/class node (nested defs included)."""
    found: Dict[str, ast.AST] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _DEFS):
                name = f"{prefix}{child.name}"
                found[name] = child
                visit(child, name + ".")
            else:
                visit(child, prefix)

    visit(tree, "")
    return found


def _top_level_names(tree: ast.AST) -> Set[str]:
    return set(_qualified_defs(tree))


def _signature(node: ast.AST) -> str:
    """Public contract of a def: kind, argument names/kinds/defaults, decorators, bases.

    Annotations are deliberately ignored so adding type hints stays a legal refactor.
    """
    if isinstance(node, ast.ClassDef):
        bases = [ast.dump(b) for b in node.bases] + [ast.dump(k) for k in node.keywords]
        decorators = [ast.dump(d) for d in node.decorator_list]
        return f"class|{bases}|{decorators}"
    assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    a = node.args
    names = {
        "posonly": [x.arg for x in a.posonlyargs],
        "args": [x.arg for x in a.args],
        "vararg": a.vararg.arg if a.vararg else None,
        "kwonly": [x.arg for x in a.kwonlyargs],
        "kwarg": a.kwarg.arg if a.kwarg else None,
    }
    defaults = [ast.dump(d) for d in a.defaults]
    kw_defaults = [ast.dump(d) if d is not None else None for d in a.kw_defaults]
    decorators = [ast.dump(d) for d in node.decorator_list]
    kind = "async" if isinstance(node, ast.AsyncFunctionDef) else "def"
    return f"{kind}|{names}|{defaults}|{kw_defaults}|{decorators}"


def _imported_roots(tree: ast.AST) -> Set[str]:
    roots: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    return roots


def ast_equivalent(original: str, proposed: str) -> bool:
    """True when both sources have an identical syntax tree (formatting-only change)."""
    try:
        return ast.dump(ast.parse(original)) == ast.dump(ast.parse(proposed))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False


def _constants(tree: ast.AST) -> Counter:
    counter: Counter = Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and not isinstance(node.value, str):
            counter[repr(node.value)] += 1
    return counter


def analyze_behavior(original: str, proposed: str) -> Dict[str, Any]:
    """Honest statement of what is (not) known about behaviour preservation.

    * ``ast_equivalent``: the trees are identical, so behaviour is provably unchanged.
    * otherwise ``unverified``: static checks cannot prove equivalence of logic; the
      warnings list heuristic signals (changed numeric constants) for the reviewer.
    """
    if ast_equivalent(original, proposed):
        return {"status": "ast_equivalent", "warnings": []}
    warnings: List[str] = [
        "Logic was restructured; behaviour is NOT proven equivalent by static checks. "
        "Run your project's tests/CI against the proposal before relying on it."
    ]
    try:
        old_c, new_c = _constants(ast.parse(original)), _constants(ast.parse(proposed))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return {"status": "unverified", "warnings": warnings}
    removed, added = sorted((old_c - new_c).elements()), sorted((new_c - old_c).elements())
    if removed or added:
        warnings.append(
            f"Numeric/boolean/None constants differ (removed {removed}, added {added}); "
            "check that no value changed."
        )
    return {"status": "unverified", "warnings": warnings}


def check_proposal(original: str, proposed: str, original_parses: bool = True) -> List[str]:
    """Blocking problems with a proposal (syntax, removed code, changed API, dependencies)."""
    problems: List[str] = []
    try:
        new_tree = ast.parse(proposed)
    except SyntaxError as exc:
        return [f"Proposed code has a syntax error: {exc.msg} (line {exc.lineno})"]
    if not proposed.strip():
        return ["Proposed code is empty"]
    if _PLACEHOLDER_RE.search(proposed) and not _PLACEHOLDER_RE.search(original):
        problems.append("Proposed code contains placeholder text (incomplete code)")
    if not original_parses:
        return problems  # nothing to compare against
    try:
        old_tree = ast.parse(original)
    except SyntaxError:
        return problems
    old_defs, new_defs = _qualified_defs(old_tree), _qualified_defs(new_tree)
    missing = set(old_defs) - set(new_defs)
    if missing:
        problems.append(f"Functions/classes removed or renamed: {sorted(missing)}")
    changed = sorted(
        name
        for name in set(old_defs) & set(new_defs)
        if _signature(old_defs[name]) != _signature(new_defs[name])
    )
    if changed:
        problems.append(
            f"Signature, decorators or base classes changed for: {changed} "
            "(public interface must be preserved)"
        )
    stdlib = set(getattr(sys, "stdlib_module_names", set()))
    added = _imported_roots(new_tree) - _imported_roots(old_tree) - stdlib
    if added:
        problems.append(f"New third-party dependencies introduced: {sorted(added)}")
    return problems


def approval_blockers(
    originals: Dict[str, str],
    proposals: Dict[str, str],
    validation: Dict[str, Dict[str, Any]],
) -> List[str]:
    """Reasons the current draft must not be written back (empty list = writable).

    Applies to every file whose proposal differs from its original: it must have been
    validated and passed ALL blocking checks (syntax, structure, lint, strict mode).
    The batch is all-or-nothing, so a single blocked file blocks the whole write.
    """
    blockers: List[str] = []
    for name, proposed in sorted(proposals.items()):
        if proposed == originals.get(name):
            continue
        result = validation.get(name)
        if not result:
            blockers.append(f"{name}: proposal has not been validated")
        elif not result.get("valid"):
            reasons = result.get("blocking_reasons") or result.get("problems") or ["invalid"]
            blockers.append(f"{name}: " + "; ".join(str(r) for r in reasons))
    return blockers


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
        original_parses = run_lint(original)["syntax_valid"]  # sandboxed, once per file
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
            lint = run_lint(code)  # sandboxed parse + Black + Flake8 first
            if not lint["syntax_valid"]:
                problems = list(lint["lint_errors"][:5]) or ["Proposed code does not parse"]
            else:
                problems = check_proposal(original, code, original_parses=original_parses)
            if not problems:
                if lint["overall_status"] == "passed":
                    return RefactorResult(code, summary, attempt)
                problems = [f"Still has lint issues: {e}" for e in lint["lint_errors"][:15]]
                if attempt == retries + 1:
                    # Structurally fine but not lint clean: surface it to the reviewer. The
                    # validation node marks it invalid, so it can never be written back.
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
    "analyze_behavior",
    "approval_blockers",
    "ast_equivalent",
    "check_proposal",
    "build_prompt",
    "extract_code_and_summary",
    "get_refactor_service",
    "reset_refactor_service",
]
