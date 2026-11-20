import glob
import json
import os
import tempfile

from app.tools.linter_tool import analyze_code, run_linter_tool

CLEAN = "def add(a, b):\n    return a + b\n"


def test_tool_is_a_langchain_tool_returning_structured_json():
    assert run_linter_tool.name == "run_linter_tool"
    result = json.loads(run_linter_tool.invoke({"code_string": CLEAN}))
    for key in (
        "syntax_valid",
        "black_passed",
        "flake8_passed",
        "lint_errors",
        "stdout",
        "stderr",
        "overall_status",
    ):
        assert key in result
    assert result["overall_status"] == "passed"
    assert result["lint_errors"] == []


def test_linter_identifies_syntax_errors_in_bad_code_string():
    result = json.loads(run_linter_tool.invoke({"code_string": "def broken(:\n    pass\n"}))
    assert result["syntax_valid"] is False
    assert result["overall_status"] == "syntax_error"
    assert any("SyntaxError" in e for e in result["lint_errors"])


def test_linter_reports_style_problems():
    result = analyze_code("import os,sys\ndef f( x ):\n  return x\n")
    assert result["syntax_valid"] is True
    assert result["black_passed"] is False
    assert result["flake8_passed"] is False
    assert result["overall_status"] == "failed"
    codes = " ".join(result["lint_errors"])
    assert "F401" in codes and "E231" in codes


def test_submitted_code_is_never_executed(tmp_path):
    marker = tmp_path / "pwned.txt"
    code = f"open({str(marker)!r}, 'w').write('x')\nraise SystemExit(1)\n"
    result = analyze_code(code)
    assert result["syntax_valid"] is True
    assert not marker.exists()


def test_temp_directories_are_cleaned_up():
    pattern = os.path.join(tempfile.gettempdir(), "lint_sandbox_*")
    before = set(glob.glob(pattern))
    analyze_code(CLEAN)
    analyze_code("def broken(:\n")
    assert set(glob.glob(pattern)) == before


def test_oversized_source_is_rejected(monkeypatch):
    monkeypatch.setenv("MAX_FILE_BYTES", "1000")
    from app.config.settings import reload_settings

    reload_settings()
    result = analyze_code("x = 1\n" * 500)
    assert result["overall_status"] == "rejected_too_large"


def test_non_string_input_is_handled():
    result = analyze_code(None)  # type: ignore[arg-type]
    assert result["overall_status"] == "error"


def test_subprocess_environment_does_not_leak_secrets():
    from app.tools.linter_tool import _clean_env

    env = _clean_env()
    assert "OPENAI_API_KEY" not in env and "GITHUB_TOKEN" not in env
