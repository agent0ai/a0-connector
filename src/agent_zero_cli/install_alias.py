"""Claim the optional a0 command after uv installs a0cli."""

import os
from pathlib import Path
import shutil
import sys


def register_alias(bin_dir: Path) -> None:
    search_path = os.pathsep.join((str(bin_dir), os.environ.get("PATH", "")))
    if shutil.which("a0", path=search_path):
        return
    try:
        if os.name == "nt":
            # Use the console launcher directly so native callers can pass arbitrary arguments.
            os.link(bin_dir / "a0cli.exe", bin_dir / "a0.exe")
        else:
            (bin_dir / "a0").symlink_to("a0cli")
    except FileExistsError:
        return
    print("Registered a0 as a shorthand for a0cli.")


if __name__ == "__main__":
    register_alias(Path(sys.argv[1]))
