"""Shared pytest fixtures for test isolation."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _restore_offline_flags() -> None:
    """Restore global OFFLINE flags after every test to prevent cross-test leaks."""
    import src.core.config as config

    prev_offline = config.OFFLINE
    prev_cfg_offline = config.Config.OFFLINE
    prev_mode = config.DATA_MODE
    yield
    config.OFFLINE = False
    config.Config.OFFLINE = False
    config.DATA_MODE = prev_mode
