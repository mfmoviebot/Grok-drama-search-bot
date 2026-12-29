"""Premium plans use direct owner Telegram contact; activation is a separate owner action."""
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, quote
import re
from pyrogram import filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from database import premium
from database.mongodb import MongoStore
from helpers.permissions import PermissionDenied

store = MongoStore()


def normalize_owner_url(value):
    if not isinstance(value, str): return None
    parsed = urlparse(value.strip())
    if parsed.scheme != "https" or parsed.netloc.lower() not in {"t.me", "www.t.me"} or parsed.query or parsed.fragment:
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) != 1 or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", parts[0]):
        return None
    return f"https://t.me/{parts[0]}"


def premium_contact_url(owner_url, plan):
    """Return a Telegram chat deep link; opening it never sends or activates anything."""
    normalized = normalize_owner_url(owner_url)
    key = str(plan).strip().casefold().replace("_", " ")
    if not normalized or key not in {"pro", "pro max", "ultra"}:
        return None
    return f"{normalized}?text={quote('give ultra' if key in {'pro max', 'ultra'} else 'give pro', safe='')}"


def plan_keyboard(owner_url, prices=None):
    pro = premium_contact_url(owner_url, "pro")
    pro_max = premium_contact_url(owner_url, "ultra")
    if not pro or not pro_max:
        return None
    prices = prices or {}
    pro_label = "PRO" + (f" · ₹{prices['pro']}" if prices.get("pro") is not None else "")
    max_label = "ULTRA" + (f" · ₹{prices['pro_max']}" if prices.get("pro_max") is not None else "")
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(pro_label, url=pro), InlineKeyboardButton(max_label, url=pro_max)],
        [InlineKeyboardButton("Back", callback_data="premium:back")],
    ])


async def activate_user_plan(app, target, plan, days, owner_id):
    target = str(int(target))
    plan = plan.upper().replace("_", " ").strip()
    if plan == "PRO MAX":
        plan = "ULTRA"
    if plan not in {"PRO", "ULTRA"}:
        raise ValueError("Plan must be PRO or ULTRA.")
    if not 1 <= int(days) <= 3650:
        raise ValueError("Duration must be between 1 and 3,650 days.")
    now = datetime.now(timezone.utc)
    prior = await premium.get_subscription(target)
    start = now
    if isinstance(prior, dict) and prior.get("status") == "active" and prior.get("expires_at"):
        try:
            previous_expiry = datetime.fromisoformat(prior["expires_at"].replace("Z", "+00:00"))
            if previous_expiry > now: start = previous_expiry
        except (TypeError, ValueError):
            pass
    expiry = start + timedelta(days=int(days))
    record = await premium.activate_subscription(target, expires_at=expiry, approved_by=owner_id)
    record.update({"plan": plan, "starts_at": now.isoformat(), "duration_days": int(days), "activated_by": str(owner_id)})
    await premium.store.update(f"subscriptions/{target}", record)
    await premium.store.push(f"subscription_history/{target}", {"user_id": target, "plan": plan, "starts_at": now.isoformat(), "expires_at": record["expires_at"], "activated_by": str(owner_id), "activated_at": now.isoformat()})
    await premium.store.update(f"premium_users/{target}", {"user_id": target, "plan": plan, "status": "active", "expires_at": record["expires_at"], "updated_at": now.isoformat()})
    await premium.store.push("activity_logs", {"admin_id": owner_id, "action": "premium_activation", "target": target, "plan": plan, "expires_at": record["expires_at"], "result": "success", "timestamp": now.isoformat()})
    try:
        await app.send_message(int(target), f"Your {plan} plan is active until {record['expires_at']}.")
    except Exception as exc:
        # The subscription is already persisted; record delivery failure for admins.
        await premium.store.update(f"premium_users/{target}", {"notification_pending": True})
        if type(exc).__name__.lower() in {"userisblocked", "inputuserdeactivated"}:
            await premium.store.update(f"users/{target}", {"status": "blocked", "blocked_at": now.isoformat()})
    return record


def register(app, cfg):
    async def require_owner(user_id):
        if user_id != cfg.owner_id:
            raise PermissionDenied("owner only")

    @app.on_message(filters.command("admin_url"))
    async def owner_url(_, message):
        if not message.from_user:
            return
        try: await require_owner(message.from_user.id)
        except PermissionDenied: return await message.reply_text("Owner only.")
        if len(message.command) == 1:
            current = await store.get("settings/admin_url")
            return await message.reply_text(f"Owner Telegram URL: {current or 'not configured'}")
        url = normalize_owner_url(message.command[1])
        if not url:
            return await message.reply_text("Invalid URL. Use a public Telegram profile URL, such as https://t.me/owner_username.")
        await store.set("settings/admin_url", url)
        await store.push("activity_logs", {"admin_id": message.from_user.id, "action": "owner_url_updated", "target": url, "result": "success", "timestamp": datetime.now(timezone.utc).isoformat()})
        await message.reply_text("Owner contact URL saved.")

    @app.on_message(filters.command(["plans", "premium"]))
    async def plans(_, message):
        keyboard = plan_keyboard(await store.get("settings/admin_url"), {
            "pro": await store.get("settings/pro_price_inr"),
            "pro_max": await store.get("settings/pro_max_price_inr"),
        })
        if not keyboard:
            return await message.reply_text("Premium contact is currently unavailable. Please try again later.")
        await message.reply_text(
            "SELECT YOUR PREMIUM PLAN\n\n"
            "PRO future benefits:\n"
            "• Higher daily file-delivery limit\n"
            "• Send All access for indexed seasons\n"
            "• Faster premium support and priority requests\n\n"
            "ULTRA future benefits:\n"
            "• Unlimited delivery allowance (as configured)\n"
            "• Highest Send All limit\n"
            "• Priority access to upcoming premium features",
            reply_markup=keyboard,
        )

    @app.on_callback_query(filters.regex(r"^premium:back$"))
    async def premium_back(_, query):
        await query.answer()
        return await query.message.delete()

    async def activate(target, plan, days, owner_id, notify=None):
        return await activate_user_plan(app, target, plan, days, owner_id)

    @app.on_message(filters.command(["activate", "givepro", "givepromax"]))
    async def activate_command(_, message):
        if not message.from_user:
            return
        try: await require_owner(message.from_user.id)
        except PermissionDenied: return await message.reply_text("Owner only.")
        args = message.command[1:]
        command = message.command[0].lower()
        if command == "givepro":
            if len(args) != 2: return await message.reply_text("Usage: /givepro <user_id> <days>")
            target, days = args; plan = "PRO"
        elif command == "givepromax":
            if len(args) != 2: return await message.reply_text("Usage: /givepromax <user_id> <days>")
            target, days = args; plan = "ULTRA"
        else:
            if len(args) != 3: return await message.reply_text("Usage: /activate <user_id> <pro|ultra> <days>")
            target, raw_plan, days = args; plan = raw_plan
        if not target.isdigit() or not days.isdigit():
            return await message.reply_text("User ID and duration must be positive integers.")
        try:
            record = await activate(target, plan, int(days), message.from_user.id, app.send_message)
        except ValueError as exc:
            return await message.reply_text(str(exc))
        await message.reply_text(f"{record.get('plan', plan)} activated for user {target} through {record['expires_at']}.")

    @app.on_message(filters.command("remove_premium"))
    async def remove_subscription(_, message):
        if not message.from_user:
            return
        try: await require_owner(message.from_user.id)
        except PermissionDenied: return await message.reply_text("Owner only.")
        if len(message.command) != 2 or not message.command[1].isdigit():
            return await message.reply_text("Usage: /remove_premium <user_id>")
        target = message.command[1]
        record = await premium.deactivate_subscription(target, approved_by=message.from_user.id)
        await premium.store.update(f"premium_users/{target}", {"status": "inactive", "updated_at": datetime.now(timezone.utc).isoformat()})
        await premium.store.push("activity_logs", {"admin_id": message.from_user.id, "action": "premium_removed", "target": target, "result": "success", "timestamp": datetime.now(timezone.utc).isoformat()})
        await message.reply_text("Premium access removed." if record else "No active subscription was found.")
