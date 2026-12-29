import asyncio
from types import SimpleNamespace

import pytest

from database.force_sub import force_sub_chat_reference, parse_force_sub_input
from plugins import search


class Store:
    async def get(self, path):
        assert path == "force_sub_channels"
        return {
            "-1001": {"channel_id": -1001, "title": "Public channel", "username": "public"},
            "-1002": {"channel_id": -1002, "title": "Second", "username": "second", "enabled": False},
        }


class Client:
    async def get_chat_member(self, channel_id, user_id):
        if channel_id == -1001:
            return SimpleNamespace(status="left")
        raise AssertionError("disabled channels should not be checked")


def test_force_sub_missing_channels_only_includes_enabled(monkeypatch):
    monkeypatch.setattr(search, "store", Store())
    missing = asyncio.run(search._unjoined_force_channels(Client(), 123))
    assert [cid for cid, _ in missing] == ["-1001"]


def test_force_sub_accepts_restricted_member_who_is_still_in_channel(monkeypatch):
    monkeypatch.setattr(search, "store", Store())

    class RestrictedClient:
        async def get_chat_member(self, channel_id, user_id):
            return SimpleNamespace(status="restricted", is_member=True)

    assert asyncio.run(search._unjoined_force_channels(RestrictedClient(), 123)) == []


def test_force_sub_rejects_restricted_user_who_left_channel(monkeypatch):
    monkeypatch.setattr(search, "store", Store())

    class RestrictedClient:
        async def get_chat_member(self, channel_id, user_id):
            return SimpleNamespace(status="restricted", is_member=False)

    missing = asyncio.run(search._unjoined_force_channels(RestrictedClient(), 123))
    assert [cid for cid, _ in missing] == ["-1001"]


def test_force_sub_accepts_pyrogram_owner_enum(monkeypatch):
    from pyrogram.enums import ChatMemberStatus

    monkeypatch.setattr(search, "store", Store())

    class OwnerClient:
        async def get_chat_member(self, channel_id, user_id):
            return SimpleNamespace(status=ChatMemberStatus.OWNER)

    assert asyncio.run(search._unjoined_force_channels(OwnerClient(), 123)) == []


def test_force_sub_reports_bot_access_error_separately_from_not_joined(monkeypatch):
    monkeypatch.setattr(search, "store", Store())

    class ChatAdminRequired(Exception):
        pass

    class NoAccessClient:
        async def get_chat_member(self, channel_id, user_id):
            raise ChatAdminRequired("bot must be an administrator")

    missing = asyncio.run(search._unjoined_force_channels(NoAccessClient(), 123))
    assert [cid for cid, _ in missing] == ["-1001"]
    assert missing[0][1]["_check_error"] is True


def test_force_sub_prompt_shows_join_button_even_when_membership_check_fails(monkeypatch):
    monkeypatch.setattr(search, "store", Store())
    sent = {}

    class ChatAdminRequired(Exception):
        pass

    class NoAccessClient:
        async def get_chat_member(self, channel_id, user_id):
            raise ChatAdminRequired("bot must be an administrator")

    class Message:
        async def reply_text(self, text, **kwargs):
            sent["text"] = text
            sent.update(kwargs)

    query = SimpleNamespace(from_user=SimpleNamespace(id=123), message=Message())
    shown = asyncio.run(search._deliver_after_force_join(NoAccessClient(), query, [{"file_id": "f1"}]))

    assert shown is True
    assert sent["text"].startswith("Join main channels to get files")
    rows = sent["reply_markup"].inline_keyboard
    assert rows[0][0].text == "Join Public channel"
    assert rows[0][0].url == "https://t.me/public"
    assert rows[-1][0].text == "Check again"


def test_force_sub_join_link_normalizes_legacy_username_and_tme_link():
    assert search._force_sub_join_link({"username": "@public_channel"}) == "https://t.me/public_channel"
    assert search._force_sub_join_link({"username": "t.me/public_channel"}) == "https://t.me/public_channel"
    assert search._force_sub_join_link({"invite_link": "https://t.me/+invite-token"}) == "https://t.me/+invite-token"


def test_force_sub_admin_input_accepts_channel_id_and_invite_url():
    reference, invite_link = parse_force_sub_input("-1001234567890 https://t.me/+invite-token")
    assert reference == "-1001234567890"
    assert force_sub_chat_reference(reference) == -1001234567890
    assert invite_link == "https://t.me/+invite-token"


def test_force_sub_admin_input_accepts_username_and_bare_telegram_url():
    reference, invite_link = parse_force_sub_input("@mychannel t.me/+invite-token")
    assert force_sub_chat_reference(reference) == "@mychannel"
    assert invite_link == "https://t.me/+invite-token"
    assert force_sub_chat_reference("mychannel") == "@mychannel"


def test_force_sub_admin_input_rejects_non_telegram_join_urls():
    with pytest.raises(ValueError, match="Telegram join URL"):
        parse_force_sub_input("-1001234567890 https://example.com/not-a-channel")


def test_delivery_reference_falls_back_to_legacy_sources():
    channel, message_id = search._source_reference({
        "sources": [{"channel_id": -100123, "message_id": 456}]
    })
    assert channel == -100123
    assert message_id == 456


def test_movie_files_are_searchable_titles_not_user_rows():
    records = [
        {"movie_title": "A Good Film", "file_unique_id": "file1"},
        {"series_name": "Breaking Bad", "file_unique_id": "file2"},
        {"user_id": 12345, "first_name": "Not a file"},
    ]
    groups = search._series_files(records)
    movies = [item for item in records if item.get("movie_title")]
    assert list(groups) == ["Breaking Bad"]
    assert [item["movie_title"] for item in movies] == ["A Good Film"]
    assert "Not a file" not in str(groups) + str(movies)
