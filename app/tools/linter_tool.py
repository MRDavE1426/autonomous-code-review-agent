"""Custom LangChain linter tool: Black --check + Flake8 + AST syntax validation.

Security model
--------------
* The submitted source is NEVER imported, executed, eval'd or exec'd. It is only
  parsed (``ast.parse``) and passed to Black/Flake8, which read it as text.
* Subprocesses are launched without a shell, with timeouts, a scrubbed
  environment and (on POSIX) CPU / memory / file-size rlimits.
* ``SANDBOX_MODE=docker`` runs the linters inside a throw-away container with
  ``--network none``, a read-only filesystem, dropped capabilities and CPU /
  memory / pids limits.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

from langchain_core.tools import tool

from app.config.settings import get_settings

logger = logging.getLogger(__name__)

SNIPPET_NAME = "snippet.py"
MAX_OUTPUT_CHARS = 20_000
MEMORY_LIMIT_BYTES = 512 * 1024 * 1024
FLAKE8_IGNORE = "--extend-ignore=E203,W503"


@lru_cache
def network_isolation_available() -> bool:
    """True if `unshare -rn` (new empty network namespace) works on this host."""
    if shutil.which("unshare") is None or os.name != "posix":
        return False
    try:
        proc = subprocess.run(
            ["unshare", "-rn", "true"], capture_output=True, timeout=5, shell=False
        )
        return proc.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def isolation_mode() -> str:
    if get_settings().sandbox_mode == "docker":
        return "docker(--network none)"
    return "local(unshare-net+rlimits)" if network_isolation_available() else "local(rlimits-only)"


def _limit_resources() -> None:  # pragma: no cover - runs in the child process
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (20, 20))
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))
    resource.setrlimit(resource.RLIMIT_FSIZE, (5_000_000, 5_000_000))
    os.setsid()


def _clean_env() -> Dict[str, str]:
    """Minimal environment: no API keys / tokens leak into linter subprocesses."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if os.name == "nt":  # Windows needs these for Python/Black/Flake8 subprocesses to start
        for key in (
            "SYSTEMROOT",
            "SYSTEMDRIVE",
            "TEMP",
            "TMP",
            "PATHEXT",
            "COMSPEC",
            "LOCALAPPDATA",
            "APPDATA",
            "USERPROFILE",
        ):
            if key in os.environ:
                env[key] = os.environ[key]
    return env


def _run(argv: Sequence[str], cwd: str, timeout: int, restricted: bool) -> Tuple[int, str, str]:
    """Run a command without a shell. Returns (exit_code, stdout, stderr)."""
    kwargs: Dict[str, Any] = {}
    if restricted and os.name == "posix":
        kwargs["preexec_fn"] = _limit_resources
    try:
        proc = subprocess.run(  # noqa: S603 - argv list, shell=False
            list(argv),
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            env=_clean_env(),
            **kwargs,
        )
        return proc.returncode, proc.stdout[:MAX_OUTPUT_CHARS], proc.stderr[:MAX_OUTPUT_CHARS]
    except subprocess.TimeoutExpired:
        return 124, "", f"Timed out after {timeout}s"
    except FileNotFoundError as exc:
        return 127, "", f"Executable not found: {exc.filename}"


def _docker_command(workdir: str, inner: Sequence[str]) -> List[str]:
    settings = get_settings()
    return [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--memory",
        "256m",
        "--memory-swap",
        "256m",
        "--cpus",
        "0.5",
        "--pids-limit",
        "64",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        "65534:65534",
        "-v",
        f"{workdir}:/work:ro",
        "-w",
        "/work",
        settings.sandbox_image,
        *inner,
    ]


def _tool_argv(module: str, args: Sequence[str]) -> Tuple[List[str], bool]:
    """Build the command for a linter, honouring the configured sandbox mode."""
    if get_settings().sandbox_mode == "docker":
        return ["python", "-m", module, *args], True
    return [sys.executable, "-m", module, *args], False


def _execute(module: str, args: Sequence[str], workdir: str, timeout: int):
    argv, use_docker = _tool_argv(module, args)
    if use_docker:
        argv = _docker_command(workdir, argv)
        return _run(argv, workdir, timeout + 15, restricted=False)
    if network_isolation_available():
        argv = ["unshare", "-rn", "--", *argv]  # no network for the linter process
    return _run(argv, workdir, timeout, restricted=True)


def _clean_paths(text: str, workdir: str) -> str:
    return text.replace(workdir + os.sep, "").replace("/work/", "")


def analyze_code(code_string: str) -> Dict[str, Any]:
    """Run the sandboxed analysis and return the structured result dict."""
    settings = get_settings()
    result: Dict[str, Any] = {
        "syntax_valid": False,
        "black_passed": False,
        "flake8_passed": False,
        "lint_errors": [],
        "stdout": "",
        "stderr": "",
        "exit_codes": {},
        "overall_status": "error",
        "isolation": isolation_mode(),
    }
    if not isinstance(code_string, str):
        result["lint_errors"].append("Input must be a string of Python source code")
        return result
    if len(code_string.encode("utf-8", errors="replace")) > settings.max_file_bytes:
        result["lint_errors"].append(f"Source exceeds the {settings.max_file_bytes} byte limit")
        result["overall_status"] = "rejected_too_large"
        return result
    if "\x00" in code_string:
        result["lint_errors"].append("Source contains NUL bytes")
        return result

    # 1. Syntax validation with AST (parse only; never executed)
    try:
        ast.parse(code_string)
        result["syntax_valid"] = True
    except SyntaxError as exc:
        result["lint_errors"].append(
            f"SyntaxError: {exc.msg} (line {exc.lineno}, column {exc.offset})"
        )
        result["overall_status"] = "syntax_error"
        return result
    except (ValueError, RecursionError, MemoryError) as exc:
        result["lint_errors"].append(f"Unparseable source: {exc}")
        return result

    workdir = tempfile.mkdtemp(prefix="lint_sandbox_")
    try:
        os.chmod(workdir, 0o755)
        target = Path(workdir) / SNIPPET_NAME
        target.write_text(code_string, encoding="utf-8")
        timeout = settings.linter_timeout_seconds

        # 2. Black --check
        b_code, b_out, b_err = _execute(
            "black",
            [
                "--check",
                "--diff",
                "--quiet",
                "-l",
                str(settings.lint_max_line_length),
                SNIPPET_NAME,
            ],
            workdir,
            timeout,
        )
        # 3. Flake8
        f_code, f_out, f_err = _execute(
            "flake8",
            [f"--max-line-length={settings.lint_max_line_length}", FLAKE8_IGNORE, SNIPPET_NAME],
            workdir,
            timeout,
        )
        b_out, b_err = _clean_paths(b_out, workdir), _clean_paths(b_err, workdir)
        f_out, f_err = _clean_paths(f_out, workdir), _clean_paths(f_err, workdir)

        result["exit_codes"] = {"black": b_code, "flake8": f_code}
        result["black_passed"] = b_code == 0
        result["flake8_passed"] = f_code == 0
        result["stdout"] = f"[black]\n{b_out}\n[flake8]\n{f_out}".strip()
        result["stderr"] = f"[black]\n{b_err}\n[flake8]\n{f_err}".strip()

        errors: List[str] = []
        if b_code == 1:
            errors.append("black: file would be reformatted (does not follow Black style)")
        elif b_code != 0:
            errors.append(f"black: failed to run (exit {b_code}): {b_err.strip()[:200]}")
        if f_code not in (0, 1):
            errors.append(f"flake8: failed to run (exit {f_code}): {f_err.strip()[:200]}")
        errors.extend(line.strip() for line in f_out.splitlines() if line.strip())
        result["lint_errors"] = errors
        if result["black_passed"] and result["flake8_passed"]:
            result["overall_status"] = "passed"
        elif b_code in (0, 1) and f_code in (0, 1):
            result["overall_status"] = "failed"
        else:
            result["overall_status"] = "error"
        return result
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@tool
def run_linter_tool(code_string: str) -> str:
    """Analyze Python source in an isolated sandbox with AST, Black --check and Flake8.

    The code is written to a unique temporary directory and is only parsed and
    linted, never executed. Returns a JSON string with the keys: syntax_valid,
    black_passed, flake8_passed, lint_errors, stdout, stderr, overall_status.
    """
    return json.dumps(analyze_code(code_string))


def run_lint(code_string: str) -> Dict[str, Any]:
    """Invoke the LangChain tool and decode its JSON result."""
    raw = run_linter_tool.invoke({"code_string": code_string})
    return json.loads(raw)
