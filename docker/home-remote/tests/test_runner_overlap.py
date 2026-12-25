import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX sh")
def test_runner_sees_really_running_backup_jobs():
    res = subprocess.run(["sh", str(HERE / "runner_overlap.sh"), str(HERE.parent / "runner.sh")],
                         capture_output=True, text=True, timeout=300)
    assert res.returncode == 0, res.stdout + res.stderr
