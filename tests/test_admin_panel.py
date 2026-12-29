import asyncio
from types import SimpleNamespace

import pytest

from plugins.admin_panel import _limit_plan_rows, parse_limit, parse_price


def test_parse_limit_accepts_numeric_unlimited_and_disabled():
    assert parse_limit("12") == 12
    assert parse_limit("0") == 0
    assert parse_limit("unlimited") == "unlimited"
    assert parse_limit(" No Limit ") == "unlimited"
    with pytest.raises(ValueError):
        parse_limit("-1")


def test_parse_price_accepts_inr_decimals_and_rejects_invalid_values():
    assert parse_price("499") == 499
    assert parse_price("1,299.50") == 1299.5
    with pytest.raises(ValueError):
        parse_price("-5")
    with pytest.raises(ValueError):
        parse_price("not money")


def test_limits_menu_exposes_all_three_tiers():
    keyboard = _limit_plan_rows()
    callbacks = {button.callback_data for row in keyboard.inline_keyboard for button in row}
    assert callbacks == {
        "adm:limits_plan:free",
        "adm:limits_plan:pro",
        "adm:limits_plan:pro_max",
        "adm:premium",
    }


def test_send_all_delivery_applies_reservation_and_refunds_undelivered(monkeypatch):
    from plugins import search

    refunds = []
    answers = []
    messages = []
    async def limit(uid):
        return 2
    async def reserve(uid, cap, requested):
        assert (uid, cap, requested) == (123, 2, 3)
        return 2
    async def deliver(client, query, record):
        return (record != "bad", "ok")
    async def undo(uid, amount):
        refunds.append((uid, amount))
    monkeypatch.setattr(search, "_send_all_limit", limit)
    monkeypatch.setattr(search, "_reserve_send_all", reserve)
    monkeypatch.setattr(search, "_deliver", deliver)
    monkeypatch.setattr(search, "_undo_send_all", undo)
    monkeypatch.setattr(search.asyncio, "sleep", lambda *_: _done())

    class Query:
        from_user = SimpleNamespace(id=123)
        message = SimpleNamespace(reply_text=lambda text: _record(messages, text))
        async def answer(self, text, **kwargs):
            answers.append(text)

    asyncio.run(search._send_all_delivery(object(), Query(), ["ok", "bad", "extra"]))
    assert refunds == [(123, 1)]
    assert any("allowance is 2" in answer for answer in answers)
    assert any("Delivered: 1" in text for text in messages)
    assert 123 not in search.BULK


async def _done():
    return None


async def _record(target, value):
    target.append(value)
    return value
