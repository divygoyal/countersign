"""A package that is installed but won't import gets a reason a person can act on, not "run: uv sync".

Found by a fresh clone on Windows: in a deep folder, one file of the Anthropic SDK passed Windows'
259-character path limit. uv installed it, Python couldn't open it, and doctor said "run: uv sync",
which can't help.
"""

from __future__ import annotations

from pathlib import PurePosixPath, PureWindowsPath

import countersign.envcheck as envcheck
from countersign.envcheck import longest_file_path, why_not_importable
from countersign.runner import _cant_import


def test_a_package_that_is_not_installed_is_called_missing():
    assert why_not_importable("no_such_package_xyz", ImportError("x")) == ("no_such_package_xyz missing", "run: uv sync")


def test_on_windows_a_path_past_the_limit_is_named_with_a_fix_that_works(monkeypatch):
    longest = longest_file_path("anthropic")
    assert longest and longest > 100  # installed, and its deepest file is long
    monkeypatch.setattr(envcheck, "WINDOWS_MAX_PATH", longest - 1)
    what, fix = why_not_importable("anthropic", ModuleNotFoundError("x"), platform="win32")
    assert f"{longest}-character path" in what
    assert "shorter folder" in fix and "uv sync" not in fix


def test_a_path_within_the_limit_shows_the_real_error(monkeypatch):
    monkeypatch.setattr(envcheck, "WINDOWS_MAX_PATH", longest_file_path("anthropic") + 1)
    what, fix = why_not_importable("anthropic", ModuleNotFoundError("boom"), platform="win32")
    assert "won't import" in what and "boom" in what and fix == "run: uv sync --reinstall"


def test_other_systems_are_never_told_about_windows_paths(monkeypatch):
    monkeypatch.setattr(envcheck, "WINDOWS_MAX_PATH", 10)
    what, fix = why_not_importable("anthropic", ModuleNotFoundError("boom"), platform="linux")
    assert "Windows" not in what + fix and fix == "run: uv sync --reinstall"


def test_files_windows_cannot_open_still_count(monkeypatch):
    """Distribution.files skips files that don't open, which on Windows are the too-long ones. RECORD lists them all."""
    deep = "pkg/" + "x" * 200 + ".py"

    class Dist:
        files = [PurePosixPath("pkg/short.py")]  # what importlib.metadata reports when the deep file won't open

        def read_text(self, name):
            return f"pkg/short.py,sha256=a,1\n{deep},sha256=b,1\npkg-1.0.dist-info/RECORD,,\n" if name == "RECORD" else None

        def locate_file(self, p):
            return PureWindowsPath("C:/site-packages") / str(p)

    monkeypatch.setattr(envcheck.md, "distribution", lambda name: Dist())
    assert longest_file_path("pkg") == len("C:\\site-packages\\") + len(deep)


def test_the_model_fails_with_the_same_words_instead_of_a_traceback():
    msg = _cant_import("no_such_package_xyz", ImportError("x"))
    assert "no_such_package_xyz missing" in msg and "run: uv sync" in msg and "countersign doctor" in msg
