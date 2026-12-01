import subprocess
from pathlib import Path

from agent import dotenv

ROOT = Path(__file__).parent.parent


def test_parse_formats():
    text = """
# comment
OPENROUTER_API_KEY=abc123
export A_B = "quoted value"
SINGLE='x y'
WITH_COMMENT=value # trailing
EMPTY=
not a line
"""
    assert dotenv.parse(text) == {
        "OPENROUTER_API_KEY": "abc123",
        "A_B": "quoted value",
        "SINGLE": "x y",
        "WITH_COMMENT": "value",
        "EMPTY": "",
    }


def test_load_never_overrides_real_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("KEEP_ME", "from-shell")
    monkeypatch.delenv("NEW_ONE", raising=False)
    f = tmp_path / ".env"
    f.write_text("KEEP_ME=from-file\nNEW_ONE=file-value\n", encoding="utf-8")
    assert dotenv.load(f) == ["NEW_ONE"]
    import os

    assert os.environ["KEEP_ME"] == "from-shell" and os.environ["NEW_ONE"] == "file-value"
    monkeypatch.delenv("NEW_ONE")


def test_missing_file_is_fine(tmp_path):
    assert dotenv.load(tmp_path / ".env") == []


def test_env_file_is_git_ignored():
    out = subprocess.run(["git", "check-ignore", ".env"], cwd=ROOT, capture_output=True, text=True)
    assert out.stdout.strip() == ".env"
