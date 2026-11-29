"""Why a dependency won't import, in words a person can act on.

The one case worth naming: on Windows, a package can be installed and still fail to import
because one of its files has a path longer than Windows opens without long-path support.
The Anthropic SDK has a file 124 characters deep inside site-packages, so a clone in a
deep folder (more than about 110 characters) installs fine and then can't import it.
`uv sync` won't fix that; a shorter folder will.
"""

from __future__ import annotations

import csv
import importlib.metadata as md
import sys

WINDOWS_MAX_PATH = 259  # the longest path Windows opens unless long paths are turned on


def longest_file_path(dist_name: str) -> int | None:
    """The longest absolute path among an installed package's .py files, or None if it isn't installed.

    Reads RECORD itself: `Distribution.files` leaves out files it can't open, and on Windows those
    are exactly the ones past the path limit.
    """
    try:
        dist = md.distribution(dist_name)
    except md.PackageNotFoundError:
        return None
    names = [row[0] for row in csv.reader((dist.read_text("RECORD") or "").splitlines()) if row and row[0].endswith(".py")]
    names = names or [str(f) for f in dist.files or [] if f.suffix == ".py"]
    return max((len(str(dist.locate_file(n))) for n in names), default=None)


def why_not_importable(mod: str, error: BaseException, platform: str = sys.platform) -> tuple[str, str]:
    """(what is wrong, what to do) for a module that failed to import."""
    longest = longest_file_path(mod)
    if longest is None:
        return f"{mod} missing", "run: uv sync"
    if platform == "win32" and longest > WINDOWS_MAX_PATH:
        return (f"{mod} is installed, but one of its files has a {longest}-character path and Windows stops at "
                f"{WINDOWS_MAX_PATH}", "clone into a shorter folder such as C:\\src\\countersign, or turn on long paths in Windows")
    return f"{mod} is installed but won't import ({type(error).__name__}: {error})", "run: uv sync --reinstall"
