"""Which executables ``find_tool`` accepts from a project's virtualenv.

A virtualenv that was moved, or whose python was removed, leaves scripts that
look runnable and are not. Picking one fails the gate with "bad interpreter"
when a working copy was on PATH.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from slopmop.checks.base import find_tool


def _place_tool(path: Path, content: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(0o755)
    return path


@pytest.fixture
def fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A working copy of the tool, and nothing else, on PATH."""
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "path"))
    _place_tool(tmp_path / "path" / "present", b"#!/bin/sh\n")
    return _place_tool(tmp_path / "path" / "sometool", b"#!/bin/sh\n")


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"\x7fELF binary", id="compiled"),
        pytest.param(b"#!/bin/sh\n", id="interpreter exists"),
        pytest.param(b"#!/usr/bin/env present\n", id="env finds it"),
    ],
)
def test_runnable_venv_tool_is_used(tmp_path: Path, fallback: Path, content: bytes):
    tool = _place_tool(tmp_path / "repo" / "venv" / "bin" / "sometool", content)
    assert find_tool("sometool", str(tmp_path / "repo")) == str(tool)


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"#!/gone/venv/bin/python\n", id="interpreter deleted"),
        pytest.param(b"#!/usr/bin/env absent\n", id="env cannot find it"),
        pytest.param(b"#!present\n", id="bare name, never looked up on PATH"),
        pytest.param(b"#!\n", id="empty shebang"),
        pytest.param(b"#!/bin/sh\r\n", id="windows line ending"),
    ],
)
def test_broken_venv_tool_falls_back_to_path(
    tmp_path: Path, fallback: Path, content: bytes
):
    _place_tool(tmp_path / "repo" / "venv" / "bin" / "sometool", content)
    assert find_tool("sometool", str(tmp_path / "repo")) == str(fallback)


def test_windows_layout_is_found(tmp_path: Path, fallback: Path):
    tool = tmp_path / "repo" / ".venv" / "Scripts" / "sometool.exe"
    _place_tool(tool, b"MZ")
    assert find_tool("sometool", str(tmp_path / "repo")) == str(tool)
