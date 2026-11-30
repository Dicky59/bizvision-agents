import subprocess
import sys


def test_cli_start_prints_no_dependency_warning() -> None:
    """A subprocess: in this process the module that warns is already imported."""
    done = subprocess.run(
        [sys.executable, "-c", "import cli.main"], capture_output=True, text=True, check=True
    )
    assert "DependencyWarning" not in done.stderr
