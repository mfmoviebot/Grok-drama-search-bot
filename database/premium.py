"""MongoDB-backed premium subscription records.

Subscriptions are activated only by :func:`activate_subscription`, an explicit
administrative operation. Expiry values are UTC ISO-8601 timestamps.
"""
from datetime import datetime, timezone
import re

from database.mongodb import MongoStore

store = MongoStore()
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def _id(value):
    result = str(value)
    if not _SAFE_ID.fullmatch(result):
        raise ValueError("ID must contain only letters, digits, '_' or '-' (max 128)")
    return result


async def get_subscription(user_id):
    """Return the stored subscription record or ``None``."""
    return await store.get(f"subscriptions/{_id(user_id)}")


async def is_premium(user_id, *, at=None):
    """Whether a subscription exists, is active, and has not expired."""
    record = await get_subscription(user_id)
    if not isinstance(record, dict) or record.get("status") != "active":
        return False
    expires_at = record.get("expires_at")
    if not expires_at:
        return False
    try:
        expires = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        now = at or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return expires > now
    except (TypeError, ValueError):
        return False


async def notify_expired_subscriptions(client, *, persistence=None, now=None):
    """Expire due plans and notify each user once; failed notices remain retryable."""
    dbstore = persistence or store
    now = now or datetime.now(timezone.utc)
    subscriptions = await dbstore.get("subscriptions") or {}
    if not isinstance(subscriptions, dict):
        return 0
    notified = 0
    for uid, record in subscriptions.items():
        if not isinstance(record, dict) or record.get("status") not in {"active", "expired"}:
            continue
        try:
            expiry = datetime.fromisoformat(str(record.get("expires_at", "")).replace("Z", "+00:00"))
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            if expiry > now:
                continue
        except (TypeError, ValueError):
            continue

        def mark_expired(current):
            if not isinstance(current, dict) or current.get("status") not in {"active", "expired"}:
                return current
            try:
                current_expiry = datetime.fromisoformat(str(current.get("expires_at", "")).replace("Z", "+00:00"))
                if current_expiry.tzinfo is None:
                    current_expiry = current_expiry.replace(tzinfo=timezone.utc)
                if current_expiry > now:
                    return current
            except (TypeError, ValueError):
                return current
            current = dict(current)
            current.update({"status": "expired", "expired_at": current.get("expired_at") or now.isoformat()})
            if current.get("expiry_notification_status") != "sent":
                current["expiry_notification_status"] = "pending"
            return current

        updated = await dbstore.transaction(f"subscriptions/{uid}", mark_expired)
        if not isinstance(updated, dict) or updated.get("status") != "expired":
            continue
        await dbstore.update(f"premium_users/{uid}", {"status": "expired", "updated_at": now.isoformat()})
        if updated.get("expiry_notification_status") == "sent":
            continue
        try:
            plan = str(updated.get("plan") or "PREMIUM").upper().replace("_", " ")
            if plan == "PRO MAX":
                plan = "ULTRA"
            await client.send_message(int(uid), f"Your {plan} plan expired on {expiry.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}. Your account is now on the FREE plan.")
        except Exception as exc:
            await dbstore.update(f"subscriptions/{uid}", {"expiry_notification_status": "pending", "expiry_notification_error": type(exc).__name__, "expiry_notification_attempted_at": now.isoformat()})
            continue
        await dbstore.update(f"subscriptions/{uid}", {"expiry_notification_status": "sent", "expiry_notified_at": now.isoformat(), "expiry_notification_error": None})
        await dbstore.update(f"premium_users/{uid}", {"status": "expired", "expiry_notified_at": now.isoformat(), "updated_at": now.isoformat()})
        notified += 1
    return notified


async def activate_subscription(user_id, *, expires_at, approved_by, payment_id=None):
    """Activate/extend a subscription through an explicit admin approval path.

    Re-activation extends from the later of now or the current future expiry.
    ``expires_at`` is the requested new expiry (UTC-aware datetime or ISO text).
    """
    uid, admin_id = _id(user_id), _id(approved_by)
    if isinstance(expires_at, datetime):
        if expires_at.tzinfo is None:
            raise ValueError("expires_at must be timezone-aware")
        expiry = expires_at.astimezone(timezone.utc)
    elif isinstance(expires_at, str):
        expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        if expiry.tzinfo is None:
            raise ValueError("expires_at must include a timezone")
        expiry = expiry.astimezone(timezone.utc)
    else:
        raise ValueError("expires_at must be a timezone-aware datetime or ISO timestamp")
    now = datetime.now(timezone.utc)
    if expiry <= now:
        raise ValueError("expires_at must be in the future")
    pid = _id(payment_id) if payment_id is not None else None
    path = f"subscriptions/{uid}"
    def apply(current):
        current = dict(current or {})
        prior = current.get("expires_at")
        if prior:
            try:
                prior_dt = datetime.fromisoformat(prior.replace("Z", "+00:00"))
                if prior_dt > now and prior_dt > expiry:
                    final_expiry = prior_dt
                else:
                    final_expiry = expiry
            except (ValueError, TypeError):
                final_expiry = expiry
        else:
            final_expiry = expiry
        current.update({"user_id": uid, "status": "active", "expires_at": final_expiry.astimezone(timezone.utc).isoformat(), "approved_by": admin_id, "approved_at": utcnow()})
        for key in ("expired_at", "expiry_notification_status", "expiry_notified_at", "expiry_notification_error", "expiry_notification_attempted_at"):
            current.pop(key, None)
        if pid is not None:
            current["payment_id"] = pid
        return current
    return await store.transaction(path, apply)


async def deactivate_subscription(user_id, *, approved_by):
    """Deactivate a subscription explicitly and record the administering user."""
    uid, admin_id = _id(user_id), _id(approved_by)
    now = utcnow()
    def apply(current):
        if not isinstance(current, dict):
            return current
        current = dict(current)
        current.update({"status": "inactive", "deactivated_by": admin_id, "deactivated_at": now})
        return current
    return await store.transaction(f"subscriptions/{uid}", apply)
