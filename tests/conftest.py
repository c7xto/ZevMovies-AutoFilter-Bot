"""Test-process configuration."""

import pytest


@pytest.fixture(autouse=True)
def clear_local_state():
    from database.local_state import local_state

    local_state._memory.clear()
    yield
    local_state._memory.clear()
