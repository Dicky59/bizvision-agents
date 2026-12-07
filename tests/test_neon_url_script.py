"""scripts/neon-url.sh: the Neon string is prompted for, never shown, never on a command line."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "neon-url.sh"
FAKE = "postgresql://neondb_owner:topsecret@ep-cool-123.eu-central-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require"


def _bash() -> str | None:
    path = shutil.which("bash")
    # on Windows, System32\bash.exe is WSL, which would not see this checkout's uv
    if path is None or (sys.platform == "win32" and "system32" in path.lower()):
        return None
    return path


def _run(stdin: str, *args: str) -> subprocess.CompletedProcess[str]:
    bash = _bash()
    if bash is None:
        pytest.skip("no POSIX bash")
    env = {k: v for k, v in os.environ.items() if k != "ALEMBIC_DATABASE_URL"}
    return subprocess.run(
        [bash, str(SCRIPT), *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=env,
        timeout=120,
    )


def test_the_string_is_read_silently_and_never_echoed() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "read -rs input" in text
    # the variable holding the string is never printed or passed as an argument
    for line in text.splitlines():
        code = line.split("#", 1)[0]
        if re.search(r"\b(echo|printf)\b", code):
            assert "$input" not in code and "ALEMBIC_DATABASE_URL" not in code, line
    assert re.search(r"python\s+-m core\.db\.url\)", text), "python reads the env, not argv"
    assert not re.search(r"alembic[^\n]*\$\{?(input|ALEMBIC_DATABASE_URL)", text)


def test_check_mode_prints_the_masked_shape_only() -> None:
    result = _run(f'  "{FAKE}"  \n')
    assert result.returncode == 0, result.stderr
    out = result.stdout + result.stderr
    assert "topsecret" not in out and "neondb_owner" not in out
    assert (
        "postgresql+asyncpg://***:***@ep-cool-123.eu-central-1.aws.neon.tech/neondb?ssl=require"
        in out
    )
    assert "Nothing was run" in out


def test_a_pooler_string_stops() -> None:
    result = _run(FAKE.replace("ep-cool-123", "ep-cool-123-pooler") + "\n")
    assert result.returncode == 1
    assert "-pooler" in result.stderr
    assert "topsecret" not in result.stdout + result.stderr


def test_a_psql_command_is_refused() -> None:
    result = _run(f"psql '{FAKE}'\n")
    assert result.returncode == 1
    assert "without psql" in result.stderr
    assert "topsecret" not in result.stdout + result.stderr


def test_run_mode_needs_the_typed_endpoint_id() -> None:
    result = _run(f"{FAKE}\nep-something-else\n", "--run", "0010")
    assert result.returncode == 1
    assert "Nothing was run" in result.stderr
    assert "== alembic" not in result.stderr


def test_run_mode_needs_a_base_revision() -> None:
    result = _run("", "--run")
    assert result.returncode == 2
