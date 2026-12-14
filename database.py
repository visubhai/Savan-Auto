"""
Database layer — MongoDB backend.
Set MONGO_URI (and optionally MONGO_DB) in your .env file.
Falls back to SQLite (database_sqlite.py) if MONGO_URI is not set.
"""
import os
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
load_dotenv()

# All app timestamps use India Standard Time (UTC+5:30), regardless of where
# the server runs (e.g. Render runs in UTC).
IST = timezone(timedelta(hours=5, minutes=30))

def now_ist():
    """Current IST time as a naive datetime (clock time in India)."""
    return datetime.now(IST).replace(tzinfo=None)

MONGO_URI = os.environ.get("MONGO_URI", "")
DB_NAME   = os.environ.get("MONGO_DB", "savan_travels")

# ── If no URI configured, use the original SQLite backend transparently ────────
if not MONGO_URI:
    from database_sqlite import *          # noqa: F401,F403
    from database_sqlite import (          # explicit re-exports needed by scheduler
        get_setting, set_setting, get_all_settings,
        get_user_by_username, get_user_by_id, create_user, list_users,
        get_templates, get_default_template, get_template_by_name,
        upsert_template, update_template_meta, set_default_template,
        upsert_customer, search_customers, count_customers, toggle_opt_out,
        create_batch, update_batch_counts, complete_batch,
        get_batch, list_batches,
        log_message, search_messages, count_messages,
        get_batch_messages, get_failed_messages, get_phone_messages,
        get_recent_recipients,
        get_today_stats, get_month_stats, get_chart_data,
        get_today_conversations, get_unique_conversations,
        get_recent_sends, get_top_routes,
        create_scheduled_job, list_scheduled_jobs,
        get_due_jobs, update_scheduled_job, delete_scheduled_job,
        create_campaign, list_campaigns, get_campaign, update_campaign,
        update_campaign_last_used, delete_campaign,
        update_campaign_image, clear_campaign_image,
        save_chat_message, get_conversation, list_conversations, mark_read, mark_all_read,
        delete_conversation, count_recent_outbound,
        get_unread_count, update_chat_status, get_new_messages,
        change_user_password, delete_user,
        create_auto_reply, list_auto_replies, get_auto_reply,
        update_auto_reply, delete_auto_reply, set_auto_reply_enabled,
        get_menu_button_replies, find_auto_reply_by_text,
        create_route, list_routes, get_route, update_route, delete_route,
        list_distinct_origins, list_destinations_from,
        create_trip, list_trips_for_route, get_trip, update_trip, delete_trip,
        get_active_booking_session, create_booking_session,
        update_booking_session, close_booking_session,
        create_booking, list_bookings, get_booking, get_booking_by_pnr,
        update_booking_status,
        init_db, hash_password, verify_password,
    )
else:
    # ── MongoDB implementation ─────────────────────────────────────────────────
    from pymongo import MongoClient, ASCENDING, DESCENDING

    _client = None

    def _db():
        global _client
        if _client is None:
            _client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=8000)
        return _client[DB_NAME]

    def _now():
        return now_ist().strftime("%Y-%m-%d %H:%M:%S")

    def _today():
        return now_ist().strftime("%Y-%m-%d")

    def _next_id(name):
        """Atomic auto-increment integer ID per collection."""
        result = _db().counters.find_one_and_update(
            {"_id": name},
            {"$inc": {"seq": 1}},
            upsert=True,
            return_document=True,
        )
        return result["seq"]

    def _clean(doc):
        """Strip MongoDB _id and return a plain dict."""
        if doc is None:
            return None
        d = dict(doc)
        d.pop("_id", None)
        return d

    def _clean_many(docs):
        return [_clean(d) for d in docs]

    # ── Password helpers ───────────────────────────────────────────────────────

    def hash_password(password, salt=None):
        if salt is None:
            salt = secrets.token_hex(16)
        h = hashlib.sha256((salt + password).encode()).hexdigest()
        return f"{salt}${h}"

    def verify_password(password, hashed):
        try:
            salt, _ = hashed.split("$", 1)
            return hash_password(password, salt) == hashed
        except (ValueError, AttributeError):
            return False

    # ── Init ──────────────────────────────────────────────────────────────────

    def init_db():
        db = _db()
        db.users.create_index("username", unique=True)
        db.templates.create_index("name", unique=True)
        db.customers.create_index("phone", unique=True)
        db.messages.create_index("batch_id")
        db.messages.create_index("customer_phone")
        db.messages.create_index("status")
        db.messages.create_index("sent_at")
        # Compound for the dashboard "today/last-7 unique customers" count
        db.messages.create_index([("status", ASCENDING), ("sent_at", DESCENDING)])
        db.customers.create_index([("name", ASCENDING)])
        db.batches.create_index("started_at")
        # CHATS — previously unindexed, every inbox poll did a collection scan
        db.chats.create_index("phone")
        db.chats.create_index("id")
        db.chats.create_index([("phone", ASCENDING), ("id", ASCENDING)])      # poll: phone + id > after
        db.chats.create_index([("phone", ASCENDING), ("timestamp", ASCENDING)])  # conversation render
        db.chats.create_index([("direction", ASCENDING), ("read", ASCENDING)])   # unread count badge
        db.chats.create_index([("timestamp", DESCENDING)])                       # list_conversations $sort
        db.chats.create_index("wa_message_id")                                # status callback lookup
        # Scheduled jobs scanner runs every 60s — make it cheap
        db.scheduled_jobs.create_index([("status", ASCENDING), ("scheduled_for", ASCENDING)])

        if db.users.count_documents({}) == 0:
            db.users.insert_one({
                "id": _next_id("users"),
                "username": "admin",
                "password_hash": hash_password("savan123"),
                "display_name": "Hitesh (Admin)",
                "role": "admin",
                "created_at": _now(),
            })

        defaults = {
            "access_token": "",
            "phone_number_id": "1157447707452254",
            "waba_id": "2016713718952871",
            "api_version": "v19.0",
            "delay_between_messages": "1.5",
            "max_retries": "3",
            "cost_per_message": "0.12",
            "wapsolution_monthly_cost": "2000",
            "business_name": "Savan Travels",
            "webhook_verify_token": secrets.token_hex(16),
        }
        for k, v in defaults.items():
            db.settings.update_one(
                {"key": k},
                {"$setOnInsert": {"key": k, "value": v}},
                upsert=True,
            )

        if db.templates.count_documents({}) == 0:
            db.templates.insert_one({
                "id": _next_id("templates"),
                "name": "journey_reminder",
                "language": "en",
                "category": "UTILITY",
                "body": (
                    "Hello {{1}},\n\nMain Savan Travels se bol raha hoon. "
                    "Aapne {{2}} travel kiya tha.\n\nAapko {{3}} ki taraf se "
                    "rating/review link prapt hua hoga. Kripya apna feedback "
                    "share karein.\n\nReview submit karne ke baad screenshot "
                    "bhejne ki bhi kripya karein.\n\nDhanyavaad 🙏"
                ),
                "variable_count": 3,
                "status": "approved",
                "is_default": 1,
                "synced_at": None,
                "created_at": _now(),
            })

    # ── Settings ──────────────────────────────────────────────────────────────

    def get_setting(key, default=""):
        doc = _db().settings.find_one({"key": key})
        return doc["value"] if doc else default

    def set_setting(key, value):
        _db().settings.update_one(
            {"key": key},
            {"$set": {"key": key, "value": str(value)}},
            upsert=True,
        )

    def get_all_settings():
        return {d["key"]: d["value"] for d in _db().settings.find()}

    # ── Users ─────────────────────────────────────────────────────────────────

    def get_user_by_username(username):
        return _clean(_db().users.find_one({"username": username}))

    def get_user_by_id(user_id):
        return _clean(_db().users.find_one({"id": int(user_id)}))

    def create_user(username, password, display_name, role="member"):
        _db().users.insert_one({
            "id": _next_id("users"),
            "username": username,
            "password_hash": hash_password(password),
            "display_name": display_name,
            "role": role,
            "created_at": _now(),
        })

    def list_users():
        return _clean_many(
            _db().users.find({}, {"password_hash": 0}).sort("id", ASCENDING)
        )

    def change_user_password(user_id, new_hash):
        _db().users.update_one({"id": int(user_id)}, {"$set": {"password_hash": new_hash}})

    def delete_user(user_id):
        _db().users.delete_one({"id": int(user_id)})

    # ── Bulk Campaigns ────────────────────────────────────────────────────────

    def create_campaign(name, template_name, variables):
        campaign_id = _next_id("campaigns")
        _db().campaigns.insert_one({
            "id": campaign_id,
            "name": name,
            "template_name": template_name,
            "variables": variables,
            "created_at": _now(),
            "last_used_at": None,
        })
        return campaign_id

    def list_campaigns():
        return _clean_many(_db().campaigns.find().sort("created_at", DESCENDING))

    def get_campaign(campaign_id):
        return _clean(_db().campaigns.find_one({"id": int(campaign_id)}))

    def update_campaign(campaign_id, name, template_name, variables):
        _db().campaigns.update_one({"id": int(campaign_id)}, {"$set": {
            "name": name, "template_name": template_name, "variables": variables,
        }})

    def update_campaign_last_used(campaign_id):
        _db().campaigns.update_one({"id": int(campaign_id)}, {"$set": {"last_used_at": _now()}})

    def delete_campaign(campaign_id):
        _db().campaigns.delete_one({"id": int(campaign_id)})

    def update_campaign_image(campaign_id, media_id, mime_type, size_bytes):
        """Attach a per-campaign banner image (Meta media_id) that overrides
        the template's default header image at send time."""
        _db().campaigns.update_one({"id": int(campaign_id)}, {"$set": {
            "header_media_id":          media_id,
            "header_image_mime":        mime_type,
            "header_image_size":        int(size_bytes),
            "header_image_uploaded_at": _now(),
        }})

    def clear_campaign_image(campaign_id):
        """Remove the per-campaign image override; campaign reverts to using
        the template's default header image."""
        _db().campaigns.update_one({"id": int(campaign_id)}, {"$set": {
            "header_media_id":          None,
            "header_image_mime":        None,
            "header_image_size":        None,
            "header_image_uploaded_at": None,
        }})

    # ── Templates ─────────────────────────────────────────────────────────────

    def get_templates():
        return _clean_many(
            _db().templates.find().sort([("is_default", DESCENDING), ("name", ASCENDING)])
        )

    def get_default_template():
        return _clean(_db().templates.find_one({"is_default": 1}))

    def get_template_by_name(name):
        return _clean(_db().templates.find_one({"name": name}))

    def upsert_template(name, language, category, body, variable_count, status,
                         header_type=None, header_example=None, header_media_id=None,
                         buttons=None):
        _db().templates.update_one(
            {"name": name},
            {"$set": {
                "language": language,
                "category": category,
                "body": body,
                "variable_count": variable_count,
                "status": status,
                # Header metadata — needed so send_template can include the
                # right header component for IMAGE/VIDEO/DOCUMENT templates.
                "header_type":     header_type,
                "header_example":  header_example,
                "header_media_id": header_media_id,
                "buttons":         buttons,
                "synced_at": _now(),
            },
             "$setOnInsert": {
                "id": _next_id("templates"),
                "is_default": 0,
                "created_at": _now(),
            }},
            upsert=True,
        )

    def update_template_meta(name, **fields):
        """Update arbitrary fields on a template document.

        Used for per-template flags like header_image_is_custom that don't
        warrant their own upsert_template parameter. Empty/missing fields
        are ignored.
        """
        clean = {k: v for k, v in fields.items() if v is not None}
        if not clean:
            return
        _db().templates.update_one({"name": name}, {"$set": clean})

    def set_default_template(name):
        _db().templates.update_many({}, {"$set": {"is_default": 0}})
        _db().templates.update_one({"name": name}, {"$set": {"is_default": 1}})

    # ── Customers ─────────────────────────────────────────────────────────────

    def upsert_customer(phone, name, route, platform):
        existing = _db().customers.find_one({"phone": phone})
        if existing:
            update = {
                "$set": {
                    "last_route": route,
                    "last_platform": platform,
                    "last_messaged_at": _now(),
                },
                "$inc": {"total_messages": 1},
            }
            if name:
                update["$set"]["name"] = name
            _db().customers.update_one({"phone": phone}, update)
        else:
            _db().customers.insert_one({
                "id": _next_id("customers"),
                "phone": phone,
                "name": name,
                "last_route": route,
                "last_platform": platform,
                "total_messages": 1,
                "last_messaged_at": _now(),
                "opted_out": 0,
                "created_at": _now(),
            })

    def search_customers(query="", opted_out=None, limit=100, offset=0):
        filt = {}
        if query:
            import re
            pattern = re.compile(re.escape(query), re.IGNORECASE)
            filt["$or"] = [{"name": pattern}, {"phone": pattern}]
        if opted_out is not None:
            filt["opted_out"] = 1 if opted_out else 0
        cursor = (
            _db().customers.find(filt)
            .sort("last_messaged_at", DESCENDING)
            .skip(offset)
            .limit(limit)
        )
        return _clean_many(cursor)

    def count_customers(query="", opted_out=None):
        filt = {}
        if query:
            import re
            pattern = re.compile(re.escape(query), re.IGNORECASE)
            filt["$or"] = [{"name": pattern}, {"phone": pattern}]
        if opted_out is not None:
            filt["opted_out"] = 1 if opted_out else 0
        return _db().customers.count_documents(filt)

    def toggle_opt_out(phone, opted_out):
        _db().customers.update_one(
            {"phone": phone},
            {"$set": {"opted_out": 1 if opted_out else 0}},
        )

    # ── Batches ───────────────────────────────────────────────────────────────

    def create_batch(name, template_name, total_count, started_by):
        batch_id = _next_id("batches")
        _db().batches.insert_one({
            "id": batch_id,
            "name": name,
            "template_name": template_name,
            "total_count": total_count,
            "sent_count": 0,
            "failed_count": 0,
            "status": "running",
            "started_by": started_by,
            "started_at": _now(),
            "completed_at": None,
        })
        return batch_id

    def update_batch_counts(batch_id, sent=None, failed=None):
        inc = {}
        if sent is not None:
            inc["sent_count"] = sent
        if failed is not None:
            inc["failed_count"] = failed
        if inc:
            _db().batches.update_one({"id": int(batch_id)}, {"$inc": inc})

    def complete_batch(batch_id):
        _db().batches.update_one(
            {"id": int(batch_id)},
            {"$set": {"status": "completed", "completed_at": _now()}},
        )

    def get_batch(batch_id):
        return _clean(_db().batches.find_one({"id": int(batch_id)}))

    def list_batches(limit=50):
        return _clean_many(
            _db().batches.find().sort("started_at", DESCENDING).limit(limit)
        )

    # ── Messages ──────────────────────────────────────────────────────────────

    def log_message(batch_id, phone, name, route, platform, template_name,
                    status, error=None, wa_msg_id=None, params=None):
        _db().messages.insert_one({
            "id": _next_id("messages"),
            "batch_id": int(batch_id),
            "customer_phone": phone,
            "customer_name": name,
            "route": route,
            "platform": platform,
            "template_name": template_name,
            "status": status,
            "error_message": error,
            "wa_message_id": wa_msg_id,
            "params": params,
            "sent_at": _now(),
            "created_at": _now(),
        })

    def search_messages(query="", status=None, days=None, limit=100, offset=0):
        filt = {}
        if query:
            import re
            pattern = re.compile(re.escape(query), re.IGNORECASE)
            filt["$or"] = [{"customer_name": pattern}, {"customer_phone": pattern}]
        if status:
            filt["status"] = status
        if days:
            cutoff = (now_ist() - timedelta(days=int(days))).strftime("%Y-%m-%d %H:%M:%S")
            filt["sent_at"] = {"$gte": cutoff}
        cursor = (
            _db().messages.find(filt)
            .sort("sent_at", DESCENDING)
            .skip(offset)
            .limit(limit)
        )
        return _clean_many(cursor)

    def count_messages(query="", status=None, days=None):
        filt = {}
        if query:
            import re
            pattern = re.compile(re.escape(query), re.IGNORECASE)
            filt["$or"] = [{"customer_name": pattern}, {"customer_phone": pattern}]
        if status:
            filt["status"] = status
        if days:
            cutoff = (now_ist() - timedelta(days=int(days))).strftime("%Y-%m-%d %H:%M:%S")
            filt["sent_at"] = {"$gte": cutoff}
        return _db().messages.count_documents(filt)

    def get_batch_messages(batch_id):
        return _clean_many(
            _db().messages.find({"batch_id": int(batch_id)}).sort("id", ASCENDING)
        )

    def get_failed_messages(batch_id):
        return _clean_many(
            _db().messages.find({"batch_id": int(batch_id), "status": "failed"}).sort("id", ASCENDING)
        )

    def get_phone_messages(phone, limit=200):
        """Bulk/template messages sent to this phone, oldest first.
        Used in the inbox to show template sends alongside chat messages.
        """
        docs = list(
            _db().messages.find({"customer_phone": phone})
            .sort("sent_at", DESCENDING)
            .limit(limit)
        )
        docs.reverse()
        return _clean_many(docs)

    def get_today_conversations():
        """Count of UNIQUE customer phones we successfully sent to today (IST).
        Helps monitoring Meta's rolling 24-hour limit/tier. Note: starts from
        midnight clock-time in India, which aligns with how Meta resets the
        24-hour window per customer.
        """
        today = _today()  # 'YYYY-MM-DD' in IST
        return len(_db().messages.distinct(
            "customer_phone",
            {"status": {"$in": ["sent", "delivered", "read"]}, "sent_at": {"$gte": today}},
        ))

    def get_unique_conversations(days=7):
        """Count of UNIQUE customer phones we sent to in the last `days` days.

        Meta upgrades the tier when this number reaches the next tier's
        size (e.g. 1,000 unique customers in 7 days → TIER_1K) with quality
        rating staying GREEN throughout.
        """
        from datetime import timedelta
        cutoff = (now_ist() - timedelta(days=int(days))).strftime("%Y-%m-%d %H:%M:%S")
        return len(_db().messages.distinct(
            "customer_phone",
            {"status": {"$in": ["sent", "delivered", "read"]}, "sent_at": {"$gte": cutoff}},
        ))

    def get_recent_recipients(days=30, template_name=None, status="sent", phones=None):
        """Return one row per unique phone we've successfully sent to in the
        last `days` days. Each row is the latest message for that phone:
        { phone, name, route, platform, template_name, sent_at }.
        Used by the Review Follow-up flow to compute effective follow-up targets.
        """
        cutoff = (now_ist() - timedelta(days=int(days))).strftime("%Y-%m-%d %H:%M:%S")
        match = {"sent_at": {"$gte": cutoff}}
        valid_phones = [str(p).strip() for p in phones if p] if phones else None
        if valid_phones:
            match["customer_phone"] = {"$in": list(set(valid_phones))}
        if status:
            if status == "sent":
                match["status"] = {"$in": ["sent", "delivered", "read"]}
            else:
                match["status"] = status
        if template_name:
            match["template_name"] = template_name
        pipeline = [
            {"$match": match},
            {"$sort":  {"sent_at": DESCENDING}},
            {"$group": {
                "_id":            "$customer_phone",
                "phone":          {"$first": "$customer_phone"},
                "name":           {"$first": "$customer_name"},
                "route":          {"$first": "$route"},
                "platform":       {"$first": "$platform"},
                "template_name":  {"$first": "$template_name"},
                "sent_at":        {"$first": "$sent_at"},
            }},
        ]
        rows = list(_db().messages.aggregate(pipeline))
        for r in rows:
            r.pop("_id", None)

        recent_map = {r["phone"]: r for r in rows if r.get("phone")}

        # Also include outbound chat messages from `chats` collection
        try:
            chat_match = {"direction": "out", "timestamp": {"$gte": cutoff}}
            if valid_phones:
                chat_match["phone"] = {"$in": list(set(valid_phones))}
            chat_pipeline = [
                {"$match": chat_match},
                {"$sort":  {"timestamp": DESCENDING}},
                {"$group": {
                    "_id":           "$phone",
                    "phone":         {"$first": "$phone"},
                    "name":          {"$first": "$customer_name"},
                    "timestamp":     {"$first": "$timestamp"},
                }},
            ]
            chats = list(_db().chats.aggregate(chat_pipeline))
            for c in chats:
                p = c.get("phone")
                ts = c.get("timestamp")
                if p and ts:
                    if p not in recent_map or (recent_map[p].get("sent_at") or "") < ts:
                        recent_map[p] = {
                            "phone": p,
                            "name": c.get("name") or "Customer",
                            "route": "",
                            "platform": "",
                            "template_name": "Outbound Chat",
                            "sent_at": ts,
                        }
        except Exception:
            pass

        return list(recent_map.values())

    # ── Dashboard stats ───────────────────────────────────────────────────────

    def get_today_stats():
        today = _today()
        sent   = _db().messages.count_documents({"status": {"$in": ["sent", "delivered", "read"]},   "sent_at": {"$gte": today}})
        failed = _db().messages.count_documents({"status": "failed", "sent_at": {"$gte": today}})
        cost_per = float(get_setting("cost_per_message", "0.12"))
        return {"sent": sent, "failed": failed, "cost": round(sent * cost_per, 2)}

    def get_month_stats():
        month_start = now_ist().strftime("%Y-%m-01")
        sent   = _db().messages.count_documents({"status": {"$in": ["sent", "delivered", "read"]},   "sent_at": {"$gte": month_start}})
        failed = _db().messages.count_documents({"status": "failed", "sent_at": {"$gte": month_start}})
        cost_per = float(get_setting("cost_per_message", "0.12"))
        wap_cost = float(get_setting("wapsolution_monthly_cost", "2000"))
        cost = round(sent * cost_per, 2)
        return {
            "sent": sent, "failed": failed, "cost": cost,
            "saved": round(wap_cost - cost, 2), "wap_cost": wap_cost,
        }

    def get_chart_data(days=7):
        cutoff = (now_ist() - timedelta(days=int(days))).strftime("%Y-%m-%d")
        pipeline = [
            {"$match": {"sent_at": {"$gte": cutoff}}},
            {"$group": {
                "_id": {"$substr": ["$sent_at", 0, 10]},
                "sent":   {"$sum": {"$cond": [{"$in": ["$status", ["sent", "delivered", "read"]]},   1, 0]}},
                "failed": {"$sum": {"$cond": [{"$eq": ["$status", "failed"]}, 1, 0]}},
            }},
            {"$sort": {"_id": 1}},
        ]
        return [{"day": r["_id"], "sent": r["sent"], "failed": r["failed"]}
                for r in _db().messages.aggregate(pipeline)]

    def get_recent_sends(limit=10):
        return _clean_many(
            _db().messages.find().sort("id", DESCENDING).limit(limit)
        )

    def get_top_routes(limit=5):
        pipeline = [
            {"$match": {"status": {"$in": ["sent", "delivered", "read"]}, "route": {"$ne": None}}},
            {"$group": {"_id": "$route", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": limit},
        ]
        return [{"route": r["_id"], "count": r["count"]}
                for r in _db().messages.aggregate(pipeline)]

    # ── Scheduled jobs ────────────────────────────────────────────────────────

    def create_scheduled_job(name, csv_data, template_name, scheduled_for, created_by, var_overrides=None):
        job_id = _next_id("scheduled_jobs")
        _db().scheduled_jobs.insert_one({
            "id": job_id,
            "name": name,
            "csv_data": csv_data,
            "template_name": template_name,
            "scheduled_for": scheduled_for,
            "status": "pending",
            "created_by": created_by,
            "batch_id": None,
            "var_overrides": var_overrides or "",
            "created_at": _now(),
        })
        return job_id

    def list_scheduled_jobs(status=None):
        filt = {}
        if status:
            filt["status"] = status
        return _clean_many(
            _db().scheduled_jobs.find(filt).sort("scheduled_for", ASCENDING)
        )

    def get_due_jobs():
        # scheduled_for is stored in IST (user's browser local time),
        # so compare against IST now.
        now_str = _now()
        return _clean_many(
            _db().scheduled_jobs.find({
                "status": "pending",
                "scheduled_for": {"$lte": now_str},
            }).sort("scheduled_for", ASCENDING)
        )

    def update_scheduled_job(job_id, status, batch_id=None):
        update = {"$set": {"status": status}}
        if batch_id is not None:
            update["$set"]["batch_id"] = batch_id
        _db().scheduled_jobs.update_one({"id": int(job_id)}, update)

    def delete_scheduled_job(job_id):
        _db().scheduled_jobs.delete_one({"id": int(job_id)})

    # ── Chat / Inbox ──────────────────────────────────────────────────────────

    def save_chat_message(phone, customer_name, direction, content,
                           wa_message_id=None, message_type="text", status=None,
                           media_path=None, mime_type=None, filename=None,
                           storage_kind=None, raw_payload=None):
        msg_id = _next_id("chats")
        _db().chats.insert_one({
            "id": msg_id,
            "phone": phone,
            "customer_name": customer_name,
            "direction": direction,
            "message_type": message_type,
            "content": content,
            "wa_message_id": wa_message_id,
            "timestamp": _now(),
            "read": 1 if direction == "out" else 0,
            "status": status,
            "media_path": media_path,
            "mime_type": mime_type,
            "filename": filename,
            "storage_kind": storage_kind or ("local" if media_path else None),
            # Raw Meta webhook payload, kept as a JSON string. Acts as a
            # backstop when content-parsing misses something (e.g. the emoji
            # on a reaction). Only populated for non-text incoming messages.
            "raw_payload": raw_payload,
        })
        return msg_id

    def get_conversation(phone, limit=100):
        docs = list(
            _db().chats.find({"phone": phone})
            .sort("timestamp", DESCENDING)
            .limit(limit)
        )
        docs.reverse()
        return _clean_many(docs)

    def list_conversations(limit=50, filter_type=None, offset=0):
        pipeline = [
            {"$sort": {"timestamp": DESCENDING}},
            {"$group": {
                "_id":           "$phone",
                "phone":         {"$first": "$phone"},
                "customer_name": {"$first": "$customer_name"},
                "content":       {"$first": "$content"},
                "direction":     {"$first": "$direction"},
                "timestamp":     {"$first": "$timestamp"},
                "message_type":  {"$first": "$message_type"},
                # Count unread incoming messages in the same pass
                "unread": {
                    "$sum": {
                        "$cond": [
                            {"$and": [
                                {"$eq": ["$direction", "in"]},
                                {"$eq": ["$read", 0]},
                            ]},
                            1, 0,
                        ]
                    }
                },
                "last_inbound_timestamp": {
                    "$max": {
                        "$cond": [
                            {"$eq": ["$direction", "in"]},
                            "$timestamp",
                            None
                        ]
                    }
                },
            }},
        ]
        if filter_type == "unread":
            pipeline.append({"$match": {"unread": {"$gt": 0}}})
        elif filter_type == "open":
            cutoff = (now_ist() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
            pipeline.append({"$match": {"last_inbound_timestamp": {"$gte": cutoff}}})

        pipeline.append({"$sort": {"timestamp": DESCENDING}})
        if offset:
            pipeline.append({"$skip": int(offset)})
        if limit:
            pipeline.append({"$limit": int(limit)})

        convos = list(_db().chats.aggregate(pipeline))
        for c in convos:
            c.pop("_id", None)
        return convos

    def mark_read(phone):
        _db().chats.update_many(
            {"phone": phone, "direction": "in"},
            {"$set": {"read": 1}},
        )

    def mark_all_read():
        res = _db().chats.update_many(
            {"direction": "in", "read": 0},
            {"$set": {"read": 1}},
        )
        return res.modified_count

    def delete_conversation(phone):
        """Delete all chat messages for one phone number (entire conversation)."""
        return _db().chats.delete_many({"phone": phone}).deleted_count

    def count_recent_outbound(phone, hours):
        """Count outbound chat messages to this phone in the last `hours`."""
        import datetime as _dt
        ist_now = _dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)
        threshold = (ist_now - _dt.timedelta(hours=int(hours))).strftime("%Y-%m-%d %H:%M:%S")
        return _db().chats.count_documents({
            "phone": phone, "direction": "out",
            "timestamp": {"$gte": threshold},
        })

    def get_unread_count():
        return _db().chats.count_documents({"direction": "in", "read": 0})

    def update_chat_status(wa_message_id, status, error_message=None):
        chat_update = {"status": status}
        msg_update = {"status": status}
        if error_message:
            chat_update["error_message"] = error_message
            msg_update["error_message"] = error_message
        _db().chats.update_one(
            {"wa_message_id": wa_message_id},
            {"$set": chat_update},
        )
        _db().messages.update_one(
            {"wa_message_id": wa_message_id},
            {"$set": msg_update},
        )

    def get_new_messages(phone, after_id):
        return _clean_many(
            _db().chats.find({"phone": phone, "id": {"$gt": int(after_id)}})
            .sort("timestamp", ASCENDING)
        )

    # ── Auto-replies ──────────────────────────────────────────────────────────
    # See database_sqlite.py for the field-by-field meaning. Mongo schema
    # mirrors the SQLite row exactly so the calling code is identical.

    def create_auto_reply(label, keywords, response_text, show_in_menu=False,
                           menu_order=0, description="", flow_kind=""):
        new_id = _next_id("auto_replies")
        _db().auto_replies.insert_one({
            "id":            new_id,
            "enabled":       1,
            "trigger_label": (label or "").strip(),
            "keywords":      (keywords or "").strip(),
            "response_text": response_text,
            "description":   (description or "").strip(),
            "show_in_menu":  1 if show_in_menu else 0,
            "menu_order":    int(menu_order or 0),
            "flow_kind":     (flow_kind or "").strip(),
            "created_at":    _now(),
            "updated_at":    _now(),
        })
        return new_id

    def list_auto_replies():
        return _clean_many(
            _db().auto_replies.find().sort(
                [("show_in_menu", DESCENDING), ("menu_order", ASCENDING), ("id", ASCENDING)]
            )
        )

    def get_auto_reply(reply_id):
        return _clean(_db().auto_replies.find_one({"id": int(reply_id)}))

    def update_auto_reply(reply_id, label, keywords, response_text, show_in_menu,
                           menu_order, description="", flow_kind=""):
        _db().auto_replies.update_one({"id": int(reply_id)}, {"$set": {
            "trigger_label": (label or "").strip(),
            "keywords":      (keywords or "").strip(),
            "response_text": response_text,
            "description":   (description or "").strip(),
            "show_in_menu":  1 if show_in_menu else 0,
            "menu_order":    int(menu_order or 0),
            "flow_kind":     (flow_kind or "").strip(),
            "updated_at":    _now(),
        }})

    def delete_auto_reply(reply_id):
        _db().auto_replies.delete_one({"id": int(reply_id)})

    def set_auto_reply_enabled(reply_id, enabled):
        _db().auto_replies.update_one({"id": int(reply_id)}, {"$set": {
            "enabled": 1 if enabled else 0,
            "updated_at": _now(),
        }})

    def get_menu_button_replies():
        """Up to 10 enabled menu auto-replies. The dispatcher renders them as
        buttons (1-3 items) or a list message (4-10 items)."""
        return _clean_many(
            _db().auto_replies.find({"enabled": 1, "show_in_menu": 1})
            .sort([("menu_order", ASCENDING), ("id", ASCENDING)])
            .limit(10)
        )

    def find_auto_reply_by_text(text):
        """Match button title (exact, case-insensitive) or keyword (substring)."""
        if not text:
            return None
        needle = text.strip().lower()
        if not needle:
            return None
        rows = _clean_many(
            _db().auto_replies.find({"enabled": 1}).sort(
                [("show_in_menu", DESCENDING), ("menu_order", ASCENDING), ("id", ASCENDING)]
            )
        )
        for r in rows:
            if (r.get("trigger_label") or "").strip().lower() == needle:
                return r
        for r in rows:
            for kw in (r.get("keywords") or "").split(","):
                kw = kw.strip().lower()
                if kw and kw in needle:
                    return r
        return None

    # ── Routes & bus trips ────────────────────────────────────────────────────

    def create_route(origin, destination):
        new_id = _next_id("routes")
        _db().routes.insert_one({
            "id": new_id, "origin": origin.strip(),
            "destination": destination.strip(),
            "active": 1, "created_at": _now(),
        })
        return new_id

    def list_routes(active_only=False):
        q = {"active": 1} if active_only else {}
        return _clean_many(_db().routes.find(q).sort(
            [("origin", ASCENDING), ("destination", ASCENDING), ("id", ASCENDING)]
        ))

    def get_route(route_id):
        return _clean(_db().routes.find_one({"id": int(route_id)}))

    def update_route(route_id, origin, destination, active):
        _db().routes.update_one({"id": int(route_id)}, {"$set": {
            "origin": origin.strip(), "destination": destination.strip(),
            "active": 1 if active else 0,
        }})

    def delete_route(route_id):
        _db().bus_trips.delete_many({"route_id": int(route_id)})
        _db().routes.delete_one({"id": int(route_id)})

    def list_distinct_origins():
        return sorted({r["origin"] for r in _db().routes.find({"active": 1}, {"origin": 1})})

    def list_destinations_from(origin):
        return _clean_many(_db().routes.find({"active": 1, "origin": origin})
                           .sort("destination", ASCENDING))

    def create_trip(route_id, departure_time, bus_type, fare):
        new_id = _next_id("bus_trips")
        _db().bus_trips.insert_one({
            "id": new_id, "route_id": int(route_id),
            "departure_time": departure_time.strip(),
            "bus_type": (bus_type or "").strip(),
            "fare": int(fare or 0),
            "active": 1, "created_at": _now(),
        })
        return new_id

    def list_trips_for_route(route_id, active_only=True):
        q = {"route_id": int(route_id)}
        if active_only:
            q["active"] = 1
        return _clean_many(_db().bus_trips.find(q).sort(
            [("departure_time", ASCENDING), ("id", ASCENDING)]
        ))

    def get_trip(trip_id):
        return _clean(_db().bus_trips.find_one({"id": int(trip_id)}))

    def update_trip(trip_id, departure_time, bus_type, fare, active):
        _db().bus_trips.update_one({"id": int(trip_id)}, {"$set": {
            "departure_time": departure_time.strip(),
            "bus_type": (bus_type or "").strip(),
            "fare": int(fare or 0),
            "active": 1 if active else 0,
        }})

    def delete_trip(trip_id):
        _db().bus_trips.delete_one({"id": int(trip_id)})

    # ── Booking sessions (in-progress conversation state) ────────────────────

    import datetime as _dt
    def _ist_now():
        # IST = UTC+5:30. Match what sqlite stores.
        return _dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)
    def _iso(t): return t.strftime("%Y-%m-%d %H:%M:%S")

    def get_active_booking_session(phone):
        now = _iso(_ist_now())
        # Sweep expired sessions
        _db().booking_sessions.delete_many({"expires_at": {"$lt": now}})
        return _clean(_db().booking_sessions.find_one(
            {"phone": phone}, sort=[("id", DESCENDING)]
        ))

    def create_booking_session(phone, state="ask_origin"):
        _db().booking_sessions.delete_many({"phone": phone})
        new_id = _next_id("booking_sessions")
        now = _ist_now()
        _db().booking_sessions.insert_one({
            "id": new_id, "phone": phone, "state": state,
            "origin": None, "destination": None,
            "route_id": None, "trip_id": None,
            "travel_date": None, "seats": None,
            "customer_name": None,
            "expires_at": _iso(now + _dt.timedelta(hours=1)),
            "created_at": _iso(now), "updated_at": _iso(now),
        })
        return new_id

    def update_booking_session(session_id, **fields):
        allowed = {"state","origin","destination","route_id","trip_id",
                   "travel_date","seats","customer_name"}
        upd = {k:v for k,v in fields.items() if k in allowed}
        if not upd:
            return
        now = _ist_now()
        upd["updated_at"] = _iso(now)
        upd["expires_at"] = _iso(now + _dt.timedelta(hours=1))
        _db().booking_sessions.update_one({"id": int(session_id)}, {"$set": upd})

    def close_booking_session(phone):
        _db().booking_sessions.delete_many({"phone": phone})

    # ── Bookings (final saved requests) ──────────────────────────────────────

    def _new_pnr():
        import secrets, string
        alphabet = string.ascii_uppercase + string.digits
        for _ in range(20):
            candidate = "SVN" + "".join(secrets.choice(alphabet) for _ in range(6))
            if not _db().bookings.find_one({"pnr": candidate}):
                return candidate
        raise RuntimeError("could not allocate unique PNR")

    def create_booking(*, phone, customer_name, route_id, origin, destination,
                       trip_id, departure_time, bus_type,
                       travel_date, seats, fare_per_seat):
        pnr = _new_pnr()
        total = int(fare_per_seat or 0) * int(seats or 1)
        new_id = _next_id("bookings")
        _db().bookings.insert_one({
            "id": new_id, "pnr": pnr, "phone": phone,
            "customer_name": customer_name,
            "route_id": route_id, "origin": origin, "destination": destination,
            "trip_id": trip_id, "departure_time": departure_time,
            "bus_type": bus_type, "travel_date": travel_date,
            "seats": int(seats or 1), "fare_per_seat": int(fare_per_seat or 0),
            "total_fare": total, "status": "pending", "notes": None,
            "created_at": _now(), "updated_at": _now(),
        })
        return pnr

    def list_bookings(status=None, limit=200):
        q = {"status": status} if status else {}
        return _clean_many(_db().bookings.find(q).sort("id", DESCENDING).limit(limit))

    def get_booking(booking_id):
        return _clean(_db().bookings.find_one({"id": int(booking_id)}))

    def get_booking_by_pnr(pnr):
        return _clean(_db().bookings.find_one({"pnr": pnr}))

    def update_booking_status(booking_id, status, notes=None):
        upd = {"status": status, "updated_at": _now()}
        if notes is not None:
            upd["notes"] = notes
        _db().bookings.update_one({"id": int(booking_id)}, {"$set": upd})


if __name__ == "__main__":
    if not MONGO_URI:
        print("⚠  MONGO_URI not set — using SQLite fallback.")
    else:
        init_db()
        print("✅ MongoDB database initialised:", DB_NAME)
