import asyncio
from pyrogram.enums import ParseMode

from helpers.log_channel import send_log


class FakeStore:
    def __init__(self, destination=None):
        self.destination = destination

    async def get(self, path):
        assert path == "settings/log_channel_id"
        return self.destination


class FakeClient:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))


def test_send_log_uses_configured_destination():
    client = FakeClient()
    result = asyncio.run(send_log(client, "A file was indexed", FakeStore(-100123)))
    assert result is True
    assert client.sent == [(-100123, "A file was indexed", {"parse_mode": ParseMode.DISABLED})]


def test_send_log_is_a_noop_when_no_destination_exists():
    client = FakeClient()
    result = asyncio.run(send_log(client, "A file was indexed", FakeStore()))
    assert result is False
    assert client.sent == []


def test_send_log_swallows_delivery_errors():
    class BrokenClient:
        async def send_message(self, chat_id, text):
            raise RuntimeError("channel unavailable")

    result = asyncio.run(send_log(BrokenClient(), "A file was indexed", FakeStore(-100123)))
    assert result is False
