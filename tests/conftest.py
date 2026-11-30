"""Test-process configuration."""

import pytest


@pytest.fixture(autouse=True)
def clear_local_state():
    from database.local_state import local_state

    local_state._memory.clear()
    yield
    local_state._memory.clear()


@pytest.fixture(autouse=True)
def no_bot_switch_in_progress(monkeypatch):
    # The live .env keeps OLD_BOT_TOKEN during a switch, which would mark every
    # test row as the old bot's. Tests that need it set it themselves.
    monkeypatch.delenv("OLD_BOT_TOKEN", raising=False)
