"""A repo's test directory must reach every gate that reads it (#383).

Four gates ask for ``test_dirs`` and each falls back to ``["tests"]`` on its
own: ``untested-code.py``, ``coverage-gaps.py``, ``just-this-once.py`` and
``bogus-tests.py``. ``sm init`` used to write the detected value into
``untested-code.py`` alone, so a repo laid out with ``test/`` had the other
three search a directory that does not exist, find no tests, skip — and report
a pass. A gate that reports a pass on a tree it never examined is the one
failure this tool exists to prevent, so these tests lock the wiring end to
end: init records the directory once at the project level, and the registry
hands it to every gate that reads the key.
"""

from __future__ import annotations

from typing import Any, Dict

from slopmop.cli.init import _disable_non_applicable
from slopmop.core.registry import CheckRegistry
from slopmop.utils.generate_base_config import generate_base_config

# Every gate that reads test_dirs, with the category it lives under.
TEST_DIR_READERS = (
    ("overconfidence", "untested-code.py"),
    ("overconfidence", "coverage-gaps.py"),
    ("myopia", "just-this-once.py"),
    ("deceptiveness", "bogus-tests.py"),
)


def _config_with_detected_test_dirs(test_dirs: list[str]) -> Dict[str, Any]:
    config = generate_base_config(all_enabled=True)
    detected: Dict[str, Any] = {
        "has_python": True,
        "has_javascript": False,
        "has_dart": False,
        "test_dirs": test_dirs,
    }
    _disable_non_applicable(config, detected)
    return config


class TestInitRecordsTestDirsAtProjectLevel:
    def test_detected_dir_is_written_once_at_the_top_level(self) -> None:
        config = _config_with_detected_test_dirs(["test"])
        assert config["test_dirs"] == ["test"]

    def test_every_reader_resolves_the_detected_dir(self) -> None:
        """The end-to-end guard: no reader falls back to ["tests"]."""
        config = _config_with_detected_test_dirs(["test"])
        registry = CheckRegistry()

        for category, gate in TEST_DIR_READERS:
            resolved = registry._extract_gate_config(f"{category}:{gate}", config)
            assert resolved.get("test_dirs") == ["test"], (
                f"{category}:{gate} did not receive the detected test dir and "
                f"will search 'tests/' instead, skipping while reporting a pass"
            )

    def test_nothing_is_recorded_when_detection_found_no_test_dirs(self) -> None:
        """No detected value means the gates keep their own default."""
        config = _config_with_detected_test_dirs([])
        assert "test_dirs" not in config

    def test_non_python_repo_records_nothing(self) -> None:
        config = generate_base_config(all_enabled=True)
        detected: Dict[str, Any] = {
            "has_python": False,
            "has_javascript": True,
            "has_dart": False,
            "test_dirs": ["test"],
        }
        _disable_non_applicable(config, detected)
        assert "test_dirs" not in config
