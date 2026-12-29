import asyncio
from datetime import datetime, timedelta, timezone
import pytest

from database import mongodb, premium
from plugins.start import format_myplan


class Store:
    def __init__(self, subscriptions):
        self.data = {"subscriptions": subscriptions}
        self.updates = []

    async def get(self, path):
        return self.data.get(path)

    async def transaction(self, path, callback):
        uid = path.split("/", 1)[1]
        current = self.data["subscriptions"].get(uid)
        updated = callback(current)
        self.data["subscriptions"][uid] = updated
        return updated

    async def update(self, path, values):
        self.updates.append((path, dict(values)))
        self.data[path] = {**self.data.get(path, {}), **values}
        if path.startswith("subscriptions/"):
            uid = path.split("/", 1)[1]
            self.data["subscriptions"][uid].update(values)


class Client:
    def __init__(self, fail=False):
        self.fail = fail
        self.sent = []

    async def send_message(self, uid, text):
        if self.fail:
            raise RuntimeError("temporary Telegram failure")
        self.sent.append((uid, text))


def test_due_subscription_is_expired_and_notified_once():
    now = datetime(2026, 12, 19, tzinfo=timezone.utc)
    store = Store({"123": {"status": "active", "plan": "PRO", "expires_at": (now - timedelta(minutes=1)).isoformat()}})
    client = Client()
    assert asyncio.run(premium.notify_expired_subscriptions(client, persistence=store, now=now)) == 1
    assert store.data["subscriptions"]["123"]["status"] == "expired"
    assert store.data["subscriptions"]["123"]["expiry_notification_status"] == "sent"
    assert len(client.sent) == 1 and "FREE plan" in client.sent[0][1]
    assert asyncio.run(premium.notify_expired_subscriptions(client, persistence=store, now=now)) == 0
    assert len(client.sent) == 1


def test_failed_expiry_notification_remains_retryable():
    now = datetime(2026, 12, 19, tzinfo=timezone.utc)
    store = Store({"124": {"status": "active", "plan": "PRO MAX", "expires_at": (now - timedelta(days=1)).isoformat()}})
    assert asyncio.run(premium.notify_expired_subscriptions(Client(fail=True), persistence=store, now=now)) == 0
    assert store.data["subscriptions"]["124"]["expiry_notification_status"] == "pending"
    client = Client()
    assert asyncio.run(premium.notify_expired_subscriptions(client, persistence=store, now=now)) == 1
    assert len(client.sent) == 1


def test_delivered_today_counts_successful_logs_by_ist_calendar_day():
    from zoneinfo import ZoneInfo
    from plugins.start import _delivered_today

    now = datetime(2026, 12, 26, 0, 5, tzinfo=ZoneInfo("Asia/Kolkata"))
    rows = {
        "before-midnight-utc": {"created_at": "2026-12-25T18:29:00+00:00"},
        "after-midnight-ist": {"created_at": "2026-12-25T18:30:00+00:00"},
        "yesterday": {"created_at": "2026-12-24T10:00:00+00:00"},
        "invalid": {"created_at": "not-a-date"},
    }
    assert _delivered_today(rows, now=now) == 1


@pytest.mark.parametrize(
    "subscription,expected_plan,expected_limit,expected_remaining,expected_send_all,expected_status,expected_activation,expected_expiry",
    [
        (None, "FREE", "5", "3", "No", "Active", "01/01/2025", "—"),
        ({"status": "active", "plan": "PRO", "approved_at": "2026-12-01T12:00:00+00:00", "expires_at": "2027-12-01T12:00:00+00:00"}, "PRO", "5000", "4998", "No", "Active", "01/12/2026", "01/12/2027"),
        ({"status": "active", "plan": "PRO MAX", "approved_at": "2026-12-01T12:00:00+00:00", "expires_at": "2027-12-01T12:00:00+00:00"}, "ULTRA", "Unlimited", "Unlimited", "Yes", "Active", "01/12/2026", "01/12/2027"),
        ({"status": "expired", "plan": "PRO", "approved_at": "2026-01-01T12:00:00+00:00", "expires_at": "2026-11-30T12:00:00+00:00"}, "FREE", "5", "3", "No", "Expired", "01/01/2026", "30/11/2026"),
    ],
)
def test_myplan_command_renders_mongodb_plan_usage_and_buttons(
    monkeypatch, subscription, expected_plan, expected_limit, expected_remaining, expected_send_all,
    expected_status, expected_activation, expected_expiry
):
    from types import SimpleNamespace
    from plugins import start as start_plugin

    delivered_today = datetime.now(timezone.utc).isoformat()

    class DataStore:
        async def get(self, path):
            if path == "usage_stats/user_deliveries/123":
                return {"one": {"created_at": delivered_today}, "two": {"created_at": delivered_today}}
            if path == "subscription_history/123":
                return {}
            raise AssertionError(path)

    class App:
        def __init__(self):
            self.message_handlers = []
            self.callback_handlers = []
        def on_message(self, _filters=None, group=0):
            def decorate(fn):
                self.message_handlers.append((group, fn))
                return fn
            return decorate
        def on_callback_query(self, _filters=None, group=0):
            def decorate(fn):
                self.callback_handlers.append((group, fn))
                return fn
            return decorate

    response = {}
    class Message:
        from_user = SimpleNamespace(id=123)
        command = ["myplan"]
        async def reply_text(self, text, **kwargs):
            response.update(text=text, reply_markup=kwargs.get("reply_markup"))

    async def get_sub(_uid):
        return subscription
    async def get_profile(_uid):
        return {"registered_at": "2025-01-01T00:00:00+00:00"}

    monkeypatch.setattr(premium, "get_subscription", get_sub)
    monkeypatch.setattr(start_plugin, "get_user", get_profile)
    monkeypatch.setattr(mongodb, "MongoStore", DataStore)
    app = App()
    start_plugin.register(app)
    handler = next(fn for _group, fn in app.message_handlers if fn.__name__ == "user_account_commands")
    asyncio.run(handler(app, Message()))

    text = response["text"]
    assert "GROK DRAMA — MY PLAN" in text
    assert f"Current Plan: {expected_plan}" in text
    assert f"Daily File Limit: {expected_limit}" in text
    assert "Files Delivered Today: 2" in text
    assert f"Remaining Today: {expected_remaining}" in text
    assert f"Send All: {expected_send_all}" in text
    assert f"Plan Status: {expected_status}" in text
    assert f"Activation Date: {expected_activation}" in text
    assert f"Expiry Date: {expected_expiry}" in text
    assert "Timezone: Asia/Kolkata (IST)" in text
    buttons = [button for row in response["reply_markup"].inline_keyboard for button in row]
    assert [button.text for button in buttons] == ["💎 BUY PREMIUM", "✖ CLOSE"]
    assert buttons[0].callback_data == "user:premium"
    assert buttons[1].callback_data == "myplan:close:123"


def test_myplan_shows_temporary_error_when_mongodb_is_unavailable(monkeypatch):
    from types import SimpleNamespace
    from plugins import start as start_plugin

    class App:
        message_handlers = []
        callback_handlers = []
        def on_message(self, _filters=None, group=0):
            return lambda fn: self.message_handlers.append((group, fn)) or fn
        def on_callback_query(self, _filters=None, group=0):
            return lambda fn: self.callback_handlers.append((group, fn)) or fn

    class BrokenStore:
        async def get(self, _path):
            raise TimeoutError("MongoDB unavailable")

    response = []
    class Message:
        from_user = SimpleNamespace(id=123)
        command = ["myplan"]
        async def reply_text(self, text, **_kwargs):
            response.append(text)

    async def get_sub(_uid):
        raise TimeoutError("MongoDB unavailable")

    monkeypatch.setattr(premium, "get_subscription", get_sub)
    monkeypatch.setattr(mongodb, "MongoStore", BrokenStore)
    app = App()
    start_plugin.register(app)
    handler = next(fn for _group, fn in app.message_handlers if fn.__name__ == "user_account_commands")
    asyncio.run(handler(app, Message()))
    assert response == ["⚠️ Subscription information is temporarily unavailable. Please try /myplan again shortly."]
