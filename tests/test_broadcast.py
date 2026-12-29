import asyncio

from plugins.admin import broadcast_message


class BroadcastMessage:
    def __init__(self, failures=()):
        self.failures = set(failures)
        self.sent = []

    async def copy(self, uid):
        if uid in self.failures:
            raise RuntimeError("delivery failed")
        self.sent.append(uid)


def test_broadcast_copies_media_or_text_to_active_users_and_skips_blocked():
    message = BroadcastMessage(failures={103})
    users = {
        "101": {"status": "active"},
        "102": {"status": "blocked"},
        "103": {"status": "active"},
    }

    result = asyncio.run(broadcast_message(message, users))

    assert result == (1, 1, 1)
    assert message.sent == [101]
