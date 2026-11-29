from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from plugins import readiness


class FakeMessage:
    def __init__(self, sender_id, outgoing=False):
        self.from_user = SimpleNamespace(id=sender_id)
        self.outgoing = outgoing
        self.chat = SimpleNamespace(id=1)
        self.id = 7
        self.stopped = False

    def stop_propagation(self):
        self.stopped = True


@pytest.mark.asyncio
@pytest.mark.parametrize("sender_id, outgoing", [(42, False), (5, True)])
async def test_bot_never_answers_its_own_messages(sender_id, outgoing):
    client = SimpleNamespace(me=SimpleNamespace(id=42))
    message = FakeMessage(sender_id, outgoing)
    with patch("plugins.live_library.capture_source_message", AsyncMock(return_value=False)):
        await readiness.readiness_message_gate(client, message)
    assert message.stopped


@pytest.mark.asyncio
async def test_user_messages_still_pass_when_ready():
    client = SimpleNamespace(me=SimpleNamespace(id=42))
    message = FakeMessage(5)
    with patch("plugins.live_library.capture_source_message", AsyncMock(return_value=False)), \
            patch.object(readiness, "is_ready", return_value=True):
        await readiness.readiness_message_gate(client, message)
    assert not message.stopped
