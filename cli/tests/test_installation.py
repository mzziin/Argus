import subprocess
import sys
from pathlib import Path


def test_installed_package_is_importable_in_isolation(tmp_path: Path) -> None:
    subprocess.run(
        [sys.executable, "-I", "-c", "import argus"],
        cwd=tmp_path,
        check=True,
    )
