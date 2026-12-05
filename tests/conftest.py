"""Shared pytest fixtures for the repair tests."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """Point the store at a throwaway pair of disks for every test."""
    monkeypatch.setenv("SYS_DISK_DIR", str(tmp_path / "system-disk"))
    monkeypatch.setenv("LOG_VOLUME_DIR", str(tmp_path / "log-volume"))
    yield
