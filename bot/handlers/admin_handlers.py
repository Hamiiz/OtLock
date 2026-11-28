"""
Admin conversation handlers for OT Signup Bot.

Flow:
  /newot
    → ASK_TITLE       : Admin enters OT event title
    → ASK_DAYS        : Multi-select day keyboard
    → ASK_SLOTS       : Per-day slot selection (iterates through selected days)
    → ASK_MAX         : Max agents or no limit
    → (publish announcement to group)

  /closesignup
    → (sends compiled list + approval keyboard to admin in DM)
"""
from __future__ import annotations

import csv
import io
import logging
import secrets
from datetime import timedelta
from io import BytesIO

logger = logging.getLogger(__name__)

from asgiref.sync import sync_to_async

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ContextTypes,
    ConversationHandler,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)
from telegram.constants import ParseMode
from telegram.error import TimedOut, NetworkError, BadRequest

from django.conf import settings
from django.core.cache import cache
from django.db.models import Count
from django.utils import timezone
from bot.models import OTEvent, OTSignup, default_allowed_classes
from bot.utils import (
    ALL_DAYS,
    admin_class_keyboard,
    class_summary,
    normalize_class_codes,
    days_keyboard,
    slot_keyboard_weekday,
    slot_keyboard_weekend,
    WEEKEND_DAYS,
    CLASS_TYPES,
    _hours_label,
    format_announcement,
    format_signup_list,
    select_event_keyboard,
    announcement_keyboard,
    split_text_for_telegram_messages,
    resolve_bot_username,
    _esc,
    is_message_not_modified,
)

# ── Conversation states ──────────────────────────────────────────────────────
ASK_TITLE = 0
ASK_DAYS = 1
ASK_SLOTS = 2
ASK_SLOT_CUSTOM = 3
ASK_MAX = 4
ASK_DEADLINE = 5
ASK_REVIEW = 6
ASK_CLASSES = 7

_DAY_INDEX = {d: i for i, d in enumerate(ALL_DAYS)}


def _sorted_days(days):
    return sorted(days, key=lambda d: _DAY_INDEX.get(d, 99))


def _schedule_is_valid(days, time_slots) -> bool:
    """A publishable OT needs at least one day and slots for every chosen day."""
    if not days or not time_slots:
        return False
    return all(time_slots.get(day) for day in days)


def _wizard_has_valid_schedule(context) -> bool:
    return _schedule_is_valid(
        context.user_data.get("admin_selected_days"),
        context.user_data.get("admin_time_slots"),
    )


async def _restart_day_selection(target, context):
    """Recover from stale/incomplete wizard state instead of publishing a broken OT."""
    context.user_data["admin_available_days"] = list(ALL_DAYS)
    context.user_data["admin_selected_days"] = []
    context.user_data["admin_time_slots"] = {}
    context.user_data["admin_pending_days"] = []
    context.user_data.pop("admin_current_slot_day", None)
    context.user_data.pop("admin_final_days", None)
    context.user_data.pop("admin_final_time_slots", None)
    text = (
        "Let's set up the schedule again.\n"
        "Select the days for this OT event, then press Done."
    )
    markup = days_keyboard([], list(ALL_DAYS))
    if hasattr(target, "edit_message_text"):
        await target.edit_message_text(text, reply_markup=markup)
    else:
        await target.reply_text(text, reply_markup=markup)
    return ASK_DAYS


def _deadline_label(deadline) -> str:
    if not deadline:
        return "none"
    return timezone.localtime(deadline).strftime("%d %b %Y %H:%M") + " EAT"


def _review_keyboard() -> InlineKeyboardMarkup:
    """Final confirmation before publishing/editing an event."""
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("✅ Publish", callback_data="review_publish"),
            InlineKeyboardButton("✏️ Edit again", callback_data="review_edit"),
        ]]
    )


async def _tg_call(coro_factory, retries: int = 3, delay_seconds: float = 0.8):
    """Retry Telegram API calls for transient network timeouts/errors."""
    import asyncio
    last_exc = None
    for attempt in range(retries):
        try:
            return await coro_factory()
        except (TimedOut, NetworkError) as exc:
            last_exc = exc
            if attempt < retries - 1:
                await asyncio.sleep(delay_seconds * (attempt + 1))
                continue
            raise
    if last_exc:
        raise last_exc


# ── Dynamic admin management ─────────────────────────────────────────────────

_dynamic_admins: set[int] = set()
_admins_loaded: bool = False


async def _ensure_admins_loaded():
    global _dynamic_admins, _admins_loaded
    if not _admins_loaded:
        from bot.models import AdminUser
        ids = await sync_to_async(list)(
            AdminUser.objects.values_list('telegram_id', flat=True)
        )
        _dynamic_admins = set(ids)
        _admins_loaded = True


# ── Helpers ──────────────────────────────────────────────────────────────────

def is_admin(user_id: int) -> bool:
    return user_id in settings.ADMIN_IDS or user_id in _dynamic_admins


async def _answer_query(query, text=None, show_alert=False) -> None:
    """Acknowledge a callback exactly once, tolerating duplicate taps."""
    try:
        await query.answer(text, show_alert=show_alert)
    except BadRequest as exc:
        if "query was already answered" not in str(exc).lower():
            raise


async def _deny_callback(query) -> None:
    """Acknowledge and visibly reject an unauthorised callback."""
    await _answer_query(query, "Not authorised.", show_alert=True)
    try:
        await query.edit_message_text("Not authorised.")
    except Exception:
        pass


_ADMIN_WIZARD_KEYS = (
    "admin_edit_event_id",
    "admin_title",
    "admin_selected_days",
    "admin_time_slots",
    "admin_max_agents",
    "admin_existing_deadline",
    "admin_is_editing",
    "admin_available_days",
    "admin_pending_days",
    "admin_current_slot_day",
    "admin_final_days",
    "admin_final_time_slots",
    "admin_pending_deadline",
    "admin_allowed_classes",
    "admin_final_allowed_classes",
    "admin_disableday_pending",
)


def _clear_admin_wizard(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reset admin wizard state without clearing the agent's signup state."""
    for key in _ADMIN_WIZARD_KEYS:
        context.user_data.pop(key, None)


def admin_only(func):
    """Decorator that rejects non-admin users without assuming a message update."""
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await _ensure_admins_loaded()
        uid = update.effective_user.id if update.effective_user else None
        if uid is not None and is_admin(uid):
            return await func(update, context)

        if update.callback_query:
            await _deny_callback(update.callback_query)
        if update.effective_message:
            await update.effective_message.reply_text("You are not authorised to use this command.")
        return ConversationHandler.END
    return wrapper


@sync_to_async
def _create_event(
    title, telegram_id, days, time_slots, max_agents, deadline=None, allowed_classes=None
):
    return OTEvent.objects.create(
        title=title,
        created_by_telegram_id=telegram_id,
        days=days,
        time_slots=time_slots,
        max_agents=max_agents,
        deadline=deadline,
        allowed_classes=normalize_class_codes(allowed_classes),
        group_chat_id=settings.GROUP_CHAT_ID,
    )


@sync_to_async
def _update_event(event_id, title, days, time_slots, max_agents, deadline, allowed_classes=None):
    """Updates an existing OTEvent and cascade deletes any signups spanning removed days."""
    event = OTEvent.objects.get(pk=event_id)
    event.title = title
    event.days = days
    event.time_slots = time_slots
    event.max_agents = max_agents
    event.deadline = deadline
    if allowed_classes is not None:
        event.allowed_classes = normalize_class_codes(allowed_classes)
    event.save()
    
    # Remove any signups for days that were just removed
    OTSignup.objects.filter(ot_event=event).exclude(day__in=days).delete()
    return event


@sync_to_async
def _get_open_events():
    """Open OT events only. Do not silently flip is_open here — deadline/capacity flows notify admins first."""
    return list(OTEvent.objects.filter(is_open=True).order_by("-created_at"))


@sync_to_async
def _get_signup_count(event_id: int) -> int:
    return OTSignup.objects.filter(ot_event_id=event_id).count()


@sync_to_async
def _get_event(event_id):
    try:
        return OTEvent.objects.get(pk=event_id)
    except OTEvent.DoesNotExist:
        return None


@sync_to_async
def _get_signups(event):
    return list(
        OTSignup.objects.filter(ot_event=event)
        .select_related("agent")
        .order_by("day", "confirmed_at")
    )


@sync_to_async
def _delete_closure_signup(event_id: int, signup_id: int) -> bool:
    """Remove one signup from the final list; scoped to the correct event."""
    deleted, _ = OTSignup.objects.filter(pk=signup_id, ot_event_id=event_id).delete()
    return deleted > 0


@sync_to_async
def _get_closure_signup_details(event_id: int, signup_id: int):
    """Return the data needed to notify an agent about a closure-list removal."""
    try:
        signup = OTSignup.objects.select_related("agent", "ot_event").get(
            pk=signup_id, ot_event_id=event_id
        )
    except OTSignup.DoesNotExist:
        return None
    return {
        "day": signup.day,
        "agent_name": signup.agent.agent_name,
        "telegram_id": signup.agent.telegram_id,
        "event_title": signup.ot_event.title,
    }


@sync_to_async
def _close_event(event):
    event.is_open = False
    event.closed_at = timezone.now()
    event.save()


@sync_to_async
def _save_message_id(event, msg_id):
    event.announcement_message_id = msg_id
    event.save()


@sync_to_async
def _db_add_admin(telegram_id, username, name, added_by):
    from bot.models import AdminUser
    AdminUser.objects.get_or_create(
        telegram_id=telegram_id,
        defaults={'telegram_username': username or '', 'telegram_name': name or '', 'added_by': added_by}
    )


@sync_to_async
def _db_remove_admin(telegram_id):
    from bot.models import AdminUser
    AdminUser.objects.filter(telegram_id=telegram_id).delete()


@sync_to_async
def _get_all_dynamic_admins():
    from bot.models import AdminUser
    return list(AdminUser.objects.all())


@sync_to_async
def _delete_event(event_id: int):
    """Delete an OT event and all its signups by ID."""
    OTEvent.objects.filter(pk=event_id).delete()


@sync_to_async
def _get_booked_days() -> set:
    """Return set of day names already in any open OT event."""
    days: set = set()
    for event in OTEvent.objects.filter(is_open=True):
        days.update(event.days)
    return days


# ── Admin approval before posting final list (deadline / capacity) ───────────

def _closure_prompt_cache_key(reason: str, event_id: int) -> str:
    return f"ot_admin_closure_prompt:{reason}:{event_id}"


def _group_posted_cache_key(event_id: int) -> str:
    return f"ot_group_closure_posted:{event_id}"


@sync_to_async
def _close_event_if_still_open(event_id: int) -> bool:
    """Return True if we closed an open event, False if already closed/missing."""
    updated = OTEvent.objects.filter(pk=event_id, is_open=True).update(
        is_open=False, closed_at=timezone.now()
    )
    return updated > 0


def closure_approval_keyboard(event_id: int) -> InlineKeyboardMarkup:
    """Admin-review keyboard attached to the final list DM."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✏️ Edit list", callback_data=f"closure_edit:{event_id}"),
            InlineKeyboardButton(
                "📢 Post final list",
                callback_data=f"approve_closure:{event_id}",
            ),
        ],
        [InlineKeyboardButton(
            "⏸ Keep for later", callback_data=f"skip_closure:{event_id}"
        )],
    ])


def closure_edit_keyboard(event_id: int, signups) -> InlineKeyboardMarkup:
    """One remove button per signup, plus review/publish actions."""
    buttons = []
    for signup in signups:
        agent_name = signup.agent.agent_name
        label = f"🗑 {signup.day} — {agent_name} ({_hours_label(signup.day, float(signup.hours))})"
        buttons.append([
            InlineKeyboardButton(
                label[:60],
                callback_data=f"closure_remove:{event_id}:{signup.id}",
            )
        ])
    buttons.append([
        InlineKeyboardButton("✅ Done editing", callback_data=f"closure_done:{event_id}"),
        InlineKeyboardButton(
            "📢 Post final list",
            callback_data=f"approve_closure:{event_id}",
        ),
    ])
    return InlineKeyboardMarkup(buttons)


def _closure_review_text(event, signups, *, editing: bool) -> str:
    header = "✏️ *Edit Final Signup List*" if editing else "🔒 *Final Signup List — Review*"
    footer = (
        "Tap a signup to remove it, then press Done editing or Post final list.\n"
        "The CSV is generated only after you confirm."
        if editing
        else "Edit the list if needed, then publish it to the group. The CSV is generated after confirmation."
    )
    return (
        f"{header}\n\n"
        f"*{_esc(event.title)}*\n\n"
        f"{format_signup_list(event, signups)}\n\n"
        f"_{footer}_"
    )


async def _show_closure_review(query, event_id: int, *, editing: bool) -> None:
    event = await _get_event(event_id)
    if not event:
        await query.edit_message_text("This OT event no longer exists.")
        return
    signups = await _get_signups(event)
    markup = (
        closure_edit_keyboard(event_id, signups)
        if editing
        else closure_approval_keyboard(event_id)
    )
    try:
        await query.edit_message_text(
            _closure_review_text(event, signups, editing=editing),
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=markup,
        )
    except Exception as exc:
        if not is_message_not_modified(exc):
            raise


async def mark_announcement_closed(bot, event) -> None:
    """Disable the original announcement's Sign Up button and mark it closed.

    Even in review-first mode, agents must not keep tapping a live signup link
    after the event has closed.
    """
    if not (event.announcement_message_id and event.group_chat_id):
        return
    signups = await _get_signups(event)
    closed_text = (
        format_signup_list(event, signups)
        + "\n\n_Signups are now CLOSED. Final list is with the admins for review._"
    )
    try:
        await _tg_call(
            lambda: bot.edit_message_text(
                chat_id=event.group_chat_id,
                message_id=event.announcement_message_id,
                text=closed_text,
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=InlineKeyboardMarkup([]),
            )
        )
    except Exception as exc:
        if not is_message_not_modified(exc):
            logger.warning("Could not mark announcement closed for event %s: %s", event.id, exc)


async def post_final_list_to_group(bot, event) -> None:
    """Publish the reviewed final list to the announcement group (once)."""
    signups = await _get_signups(event)
    final_notice = (
        "📢 *OT CLOSED — Final Signup List*\n\n"
        + format_signup_list(event, signups)
    )
    await _tg_call(
        lambda: bot.send_message(
            chat_id=settings.GROUP_CHAT_ID,
            text=final_notice,
            parse_mode=ParseMode.MARKDOWN,
        )
    )


async def begin_ot_closure_with_admin_approval(bot, event_id: int, reason: str) -> None:
    """
    Close signups for this OT, then DM all admins with an editable final list.
    The CSV is generated only after an admin confirms the final list.
    reason: 'deadline' | 'capacity'
    Idempotent per (reason, event_id) via cache.
    """
    from bot.utils import format_signup_list

    ck = _closure_prompt_cache_key(reason, event_id)
    if not cache.add(ck, reason, timeout=86400 * 30):
        return

    closed = await _close_event_if_still_open(event_id)
    if not closed:
        cache.delete(ck)
        return

    event = await _get_event(event_id)
    if not event:
        cache.delete(ck)
        return

    # Disable the group's Sign Up button immediately; posting the final list
    # itself stays an explicit admin action (review-first).
    await mark_announcement_closed(bot, event)

    signups = await _get_signups(event)
    signup_text = format_signup_list(event, signups)

    if reason == "deadline":
        title_line = "⏰ *Signup deadline reached*"
    else:
        title_line = "🎯 *Signup limit reached*"

    admin_msg = (
        f"{title_line}\n\n"
        f"*{_esc(event.title)}* — signups are now *closed*.\n\n"
        f"{signup_text}\n\n"
        "_Review the list above. Edit it if needed, then publish to the group. The CSV is generated after confirmation._"
    )

    await _ensure_admins_loaded()
    all_admin_ids = set(list(settings.ADMIN_IDS) + list(_dynamic_admins))

    for admin_id in all_admin_ids:
        try:
            parts = split_text_for_telegram_messages(admin_msg)
            for idx, part in enumerate(parts):
                markup = closure_approval_keyboard(event_id) if idx == len(parts) - 1 else None
                async def _send_prompt(aid=admin_id, text=part, reply_markup=markup):
                    return await bot.send_message(
                        chat_id=aid,
                        text=text,
                        parse_mode=ParseMode.MARKDOWN,
                        reply_markup=reply_markup,
                    )
                await _tg_call(_send_prompt)

        except Exception as exc:
            logger.warning(f"Could not DM admin {admin_id} final list: {exc}")

    logger.info(f"OT {event_id} closed ({reason}); final list sent to admins.")


async def closure_edit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the editable final list with one remove button per signup."""
    query = update.callback_query
    await _answer_query(query)
    await _ensure_admins_loaded()
    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return

    try:
        event_id = int(query.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await query.edit_message_text("Invalid closure request.")
        return
    await _show_closure_review(query, event_id, editing=True)


async def closure_remove_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remove one person from the final list and refresh the editable review."""
    query = update.callback_query
    await _answer_query(query)
    await _ensure_admins_loaded()
    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return

    try:
        _, event_id_text, signup_id_text = query.data.split(":")
        event_id = int(event_id_text)
        signup_id = int(signup_id_text)
    except (ValueError, TypeError):
        await query.edit_message_text("Invalid removal request.")
        return

    details = await _get_closure_signup_details(event_id, signup_id)
    if not details or not await _delete_closure_signup(event_id, signup_id):
        await _show_closure_review(query, event_id, editing=True)
        return

    try:
        await context.bot.send_message(
            chat_id=details["telegram_id"],
            text=(
                f"An admin removed your *{details['day']}* signup for "
                f"*{_esc(details['event_title'])}* while reviewing the final list.\n"
                "Use /myot to see your remaining signups."
            ),
            parse_mode=ParseMode.MARKDOWN,
        )
    except Exception as exc:
        logger.warning(
            "Could not notify agent %s about closure removal: %s",
            details["telegram_id"],
            exc,
        )

    await _show_closure_review(query, event_id, editing=True)


async def closure_done_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Leave edit mode and return to the review/publish prompt."""
    query = update.callback_query
    await _answer_query(query)
    await _ensure_admins_loaded()
    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return

    try:
        event_id = int(query.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await query.edit_message_text("Invalid closure request.")
        return
    await _show_closure_review(query, event_id, editing=False)


async def approve_closure_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-approved, once-only publish of the final list to the group."""
    from bot.utils import generate_csv

    query = update.callback_query
    await _answer_query(query)
    await _ensure_admins_loaded()
    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return

    try:
        event_id = int(query.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await query.edit_message_text("Invalid closure request.")
        return

    event = await _get_event(event_id)
    if not event:
        await query.edit_message_text("This OT event no longer exists.")
        return

    ck = _group_posted_cache_key(event_id)
    if not cache.add(ck, True, timeout=86400 * 30):
        await query.edit_message_text("The final list has already been posted to the group.")
        return

    # The CSV is generated here, after the admin has approved the edited list.
    try:
        signups = await _get_signups(event)
        csv_bytes = generate_csv(event, signups)
        csv_filename = f"ot_{event.id}_{event.title.replace(' ', '_')[:30]}.csv"
    except Exception as exc:
        cache.delete(ck)
        logger.error("Could not generate closure CSV for event %s: %s", event_id, exc)
        await query.edit_message_text("Could not generate the CSV. Please try again.")
        return

    try:
        await post_final_list_to_group(context.bot, event)
    except Exception as exc:
        cache.delete(ck)
        logger.error("Failed to publish final list for event %s: %s", event_id, exc)
        await query.edit_message_text("Could not post to the group. Please try again.")
        return

    all_admin_ids = set(list(settings.ADMIN_IDS) + list(_dynamic_admins))
    for admin_id in all_admin_ids:
        try:
            async def _send_export(aid=admin_id):
                return await context.bot.send_document(
                    chat_id=aid,
                    document=BytesIO(csv_bytes),
                    filename=csv_filename,
                    caption=f"📊 Final list CSV — *{_esc(event.title)}*",
                    parse_mode=ParseMode.MARKDOWN,
                )
            await _tg_call(_send_export)
        except Exception as exc:
            logger.warning("Could not DM closure CSV to admin %s: %s", admin_id, exc)

    await query.edit_message_text(
        f"✅ Final list for *{_esc(event.title)}* posted to the group. "
        "The CSV has been sent to all admins.",
        parse_mode=ParseMode.MARKDOWN,
    )


async def skip_closure_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Keep the final-list review available for a later publish."""
    query = update.callback_query
    await _ensure_admins_loaded()
    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return
    await _answer_query(query, "Kept for later — you can post from this message.")

    try:
        event_id = int(query.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await query.edit_message_text("Invalid closure request.")
        return

    # Re-render the review instead of replacing it with plain text: dismissing
    # must never hide the list or the publish/edit buttons.
    await _show_closure_review(query, event_id, editing=False)


def _job_queue_from(source):
    """Accept either an Application (post_init) or a Job context (sweep job)."""
    job_queue = getattr(source, "job_queue", None)
    if job_queue is None:
        application = getattr(source, "application", None)
        job_queue = getattr(application, "job_queue", None)
    return job_queue


def _ensure_deadline_sweep(source) -> None:
    """Register the periodic deadline sweep once, for polling and webhook alike."""
    job_queue = _job_queue_from(source)
    if job_queue is None:
        return
    if any(getattr(job, "name", None) == "overdue_deadline_sweep" for job in job_queue.jobs()):
        return
    job_queue.run_repeating(
        scan_overdue_deadlines_on_startup,
        interval=300,
        first=30,
        name="overdue_deadline_sweep",
    )


async def scan_overdue_deadlines_on_startup(source) -> None:
    """Close overdue OTs and keep the deadline sweep alive.

    ``source`` is an Application on startup and a PTB job context on each
    recurring run; both expose ``bot`` and ``job_queue``.
    """
    _ensure_deadline_sweep(source)
    bot = getattr(source, "bot", None)
    if bot is None:
        application = getattr(source, "application", None)
        bot = getattr(application, "bot", None)
    if bot is None:
        return

    await _ensure_admins_loaded()
    now = timezone.now()

    @sync_to_async
    def _overdue_ids():
        return list(
            OTEvent.objects.filter(
                is_open=True,
                deadline__isnull=False,
                deadline__lt=now,
            ).values_list("id", flat=True)
        )

    try:
        ids = await _overdue_ids()
        for eid in ids:
            await begin_ot_closure_with_admin_approval(bot, eid, "deadline")
    except Exception as e:
        logger.error(f"Overdue deadline scan failed: {e}")


@admin_only
async def editot_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Step 1: Admin triggers /editot to modify an existing open event."""
    events = await _get_open_events()
    if not events:
        await update.message.reply_text("There are no open OT events to edit.")
        return ConversationHandler.END

    if len(events) == 1:
        event = events[0]
        return await _init_edit_flow(update, context, event)

    keyboard = select_event_keyboard(events, "edit_event")
    await update.message.reply_text(
        "Select the OT event you want to edit:",
        reply_markup=keyboard,
    )
    return ASK_EDIT_SELECT


ASK_EDIT_SELECT = 20


async def edit_select_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await _answer_query(query)
    try:
        eid = int(query.data.split(":")[1])
        event = await _get_event(eid)
        if not event or not event.is_open:
            await query.edit_message_text("This event is no longer open for editing.")
            return ConversationHandler.END
        return await _init_edit_flow(update, context, event)
    except Exception:
        await query.edit_message_text("Invalid selection.")
        return ConversationHandler.END


async def _init_edit_flow(update: Update, context: ContextTypes.DEFAULT_TYPE, event):
    _clear_admin_wizard(context)
    context.user_data["admin_edit_event_id"] = event.id
    context.user_data["admin_title"] = event.title
    context.user_data["admin_selected_days"] = _sorted_days(list(event.days))
    context.user_data["admin_time_slots"] = event.time_slots.copy()
    context.user_data["admin_max_agents"] = event.max_agents
    context.user_data["admin_existing_deadline"] = event.deadline
    context.user_data["admin_allowed_classes"] = list(event.allowed_class_codes)
    context.user_data["admin_is_editing"] = True

    msg = f"Editing OT: *{_esc(event.title)}*\n\nEnter the new title (or type `skip` to keep current):"
    if update.callback_query:
        await update.callback_query.edit_message_text(msg, parse_mode=ParseMode.MARKDOWN)
    else:
        await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)
    return ASK_TITLE


@admin_only
async def newot_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Step 1: Admin triggers /newot.
    Multiple OT events are allowed; we just start a fresh definition flow.
    """
    _clear_admin_wizard(context)
    context.user_data["admin_is_editing"] = False
    context.user_data["admin_allowed_classes"] = default_allowed_classes()
    await update.message.reply_text(
        "Creating a new OT event.\n\nPlease enter the *title* for this OT (e.g. 'Monday Night Shift'):",
        parse_mode=ParseMode.MARKDOWN,
    )
    return ASK_TITLE


# ── /newot flow ──────────────────────────────────────────────────────────────


async def receive_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    if text.lower() in ("skip", "/skip"):
        title = context.user_data.get("admin_title")
        if not title:
            await update.message.reply_text("There is no current title to keep. Please enter one.")
            return ASK_TITLE
    else:
        title = text
    if not title:
        await update.message.reply_text("Please enter a valid title.")
        return ASK_TITLE
    context.user_data["admin_title"] = title
    context.user_data.setdefault("admin_allowed_classes", default_allowed_classes())

    # Allow overlapping OT schedules across different shifts/groups.
    from bot.utils import ALL_DAYS
    available = list(ALL_DAYS)
    context.user_data["admin_available_days"] = available

    selected = context.user_data.get("admin_selected_days")
    if selected is None:
        selected = []
        context.user_data["admin_selected_days"] = selected
        context.user_data["admin_time_slots"] = {}

    await update.message.reply_text(
        "Select the days for this OT event.\nTap a day to toggle it, then press Done.",
        reply_markup=days_keyboard(selected, available),
        parse_mode=ParseMode.MARKDOWN,
    )
    return ASK_DAYS


async def toggle_day(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await _answer_query(query)
    day = query.data.split(":", 1)[1]
    selected = context.user_data["admin_selected_days"]
    if day in selected:
        selected.remove(day)
    else:
        selected.append(day)
    available = context.user_data.get("admin_available_days")
    try:
        await _tg_call(lambda: query.edit_message_reply_markup(
            reply_markup=days_keyboard(selected, available)
        ))
    except Exception as exc:
        if not is_message_not_modified(exc):
            raise
    return ASK_DAYS


async def days_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    selected = context.user_data["admin_selected_days"]
    if not selected:
        await _answer_query(query, "Please select at least one day!", show_alert=True)
        return ASK_DAYS
    await _answer_query(query)

    # Normalize to calendar order regardless of click order.
    selected = _sorted_days(list(selected))
    context.user_data["admin_selected_days"] = selected
    # Store which days still need slot configuration
    context.user_data["admin_pending_days"] = list(selected)
    return await _ask_next_slot(query, context)


async def _ask_next_slot(query_or_msg, context: ContextTypes.DEFAULT_TYPE):
    """Ask the admin to configure slots for the next pending day."""
    pending = context.user_data.get("admin_pending_days", [])
    if not pending:
        # All days configured – move to max agents step
        await query_or_msg.edit_message_text(
            "Set the *maximum number of agents* who can sign up.\n"
            "Send a number, or type `0` for no limit.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return ASK_MAX

    day = pending[0]
    context.user_data["admin_current_slot_day"] = day
    selected = context.user_data["admin_time_slots"].setdefault(day, [])
    
    if day in WEEKEND_DAYS:
        kb = slot_keyboard_weekend(day, selected)
    else:
        kb = slot_keyboard_weekday(day, selected)

    await query_or_msg.edit_message_text(
        f"Configure time slots for *{day}*:\n(Select all options you want to offer to agents, then press Done)",
        reply_markup=kb,
        parse_mode=ParseMode.MARKDOWN,
    )
    return ASK_SLOTS


async def toggle_slot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await _answer_query(query)
    _, day, value = query.data.split(":", 2)
    hours = float(value)

    selected = context.user_data["admin_time_slots"].setdefault(day, [])
    if hours in selected:
        selected.remove(hours)
    else:
        selected.append(hours)

    kb = slot_keyboard_weekend(day, selected) if day in WEEKEND_DAYS else slot_keyboard_weekday(day, selected)
    try:
        await _tg_call(lambda: query.edit_message_reply_markup(reply_markup=kb))
    except Exception as exc:
        if not is_message_not_modified(exc):
            raise
    return ASK_SLOTS


async def ask_custom_slot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await _answer_query(query)
    _, day = query.data.split(":", 1)
    context.user_data["admin_current_slot_day"] = day
    await query.edit_message_text(
        f"Enter custom hours for *{day}* (e.g. `6` or `3.5`):",
        parse_mode=ParseMode.MARKDOWN,
    )
    return ASK_SLOT_CUSTOM


async def slot_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin finishes slot config for a day."""
    query = update.callback_query
    _, day = query.data.split(":", 1)
    
    selected = context.user_data["admin_time_slots"].get(day, [])
    if not selected:
        await _answer_query(query, "Please select at least one time slot!", show_alert=True)
        return ASK_SLOTS
        
    await _answer_query(query)
    context.user_data["admin_pending_days"].pop(0)
    return await _ask_next_slot(query, context)


async def receive_custom_slot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        hours = float(update.message.text.strip())
        if hours <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Please enter a valid positive number.")
        return ASK_SLOT_CUSTOM

    day = context.user_data["admin_current_slot_day"]
    selected = context.user_data["admin_time_slots"].setdefault(day, [])
    if hours not in selected:
        selected.append(hours)

    kb = slot_keyboard_weekend(day, selected) if day in WEEKEND_DAYS else slot_keyboard_weekday(day, selected)
    await update.message.reply_text(
        f"Configure time slots for *{day}*:\n(Added {hours}h custom slot)",
        reply_markup=kb,
        parse_mode=ParseMode.MARKDOWN,
    )
    return ASK_SLOTS


async def receive_max_agents(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _wizard_has_valid_schedule(context):
        return await _restart_day_selection(update.message, context)

    text = update.message.text.strip()
    try:
        max_agents = int(text)
        if max_agents < 0:
            raise ValueError
        max_agents = max_agents if max_agents > 0 else None
    except ValueError:
        await update.message.reply_text("Please enter a valid non-negative integer (0 = no limit).")
        return ASK_MAX

    context.user_data["admin_max_agents"] = max_agents
    await update.message.reply_text(
        "Optional: How many *hours* until signup closes automatically?\n"
        "E.g. `24` for 1 day, `48` for 2 days.\n"
        "Type `0` or `skip` for no deadline.",
        parse_mode=ParseMode.MARKDOWN,
    )
    return ASK_DEADLINE


async def _ask_allowed_classes(target, context, *, use_edit: bool = False):
    """Admin step: choose which agent classes may sign up for this OT."""
    selected = normalize_class_codes(
        context.user_data.get("admin_allowed_classes") or default_allowed_classes()
    )
    context.user_data["admin_allowed_classes"] = selected
    text = (
        "*Class access* — choose who can sign up for this OT.\n\n"
        "All classes are selected by default. Tap a class to add/remove it, "
        "then press Done."
    )
    markup = admin_class_keyboard(selected)
    if use_edit:
        await target.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=markup)
    else:
        await target.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=markup)
    return ASK_CLASSES


async def toggle_admin_class(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await _answer_query(query)
    code = query.data.split(":", 1)[1].upper()
    selected = normalize_class_codes(
        context.user_data.get("admin_allowed_classes") or default_allowed_classes()
    )
    if code in selected:
        selected.remove(code)
    else:
        selected.append(code)
    context.user_data["admin_allowed_classes"] = normalize_class_codes(selected)
    try:
        await _tg_call(lambda: query.edit_message_reply_markup(
            reply_markup=admin_class_keyboard(context.user_data["admin_allowed_classes"])
        ))
    except Exception as exc:
        if not is_message_not_modified(exc):
            raise
    return ASK_CLASSES


async def classes_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await _answer_query(query)
    selected = normalize_class_codes(context.user_data.get("admin_allowed_classes"))
    if not selected:
        await _answer_query(query, "Select at least one class!", show_alert=True)
        return ASK_CLASSES
    context.user_data["admin_final_allowed_classes"] = selected
    return await _show_admin_review(query, context, use_edit=True)


async def receive_classes_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Text fallback for class selection when the inline picker is unavailable."""
    text = (update.message.text or "").strip()
    if text.lower() in ("all", "any", "skip", "/skip", "0"):
        selected = default_allowed_classes()
    else:
        label_to_code = {label.lower(): code for code, label in CLASS_TYPES}
        codes = []
        for part in text.split(","):
            part = part.strip().lower()
            if not part:
                continue
            code = part.upper() if part.upper() in dict(CLASS_TYPES) else label_to_code.get(part)
            if code:
                codes.append(code)
        selected = normalize_class_codes(codes)
    if not selected:
        await update.message.reply_text(
            "Please name at least one class, e.g. `IB, Supervisor`, or type `all`.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return ASK_CLASSES
    context.user_data["admin_final_allowed_classes"] = selected
    return await _show_admin_review(update.message, context)


async def _show_admin_review(target, context, *, use_edit: bool = False):
    editing = bool(context.user_data.get("admin_is_editing"))
    title = context.user_data["admin_title"]
    days = context.user_data["admin_final_days"]
    ordered_time_slots = context.user_data["admin_final_time_slots"]
    deadline = context.user_data.get("admin_pending_deadline")
    max_agents = context.user_data.get("admin_max_agents")
    allowed_codes = normalize_class_codes(
        context.user_data.get("admin_final_allowed_classes")
        or context.user_data.get("admin_allowed_classes")
        or default_allowed_classes()
    )

    slot_lines = [
        f"  • {day}: " + " / ".join(f"{int(float(s))}h" for s in sorted(set(slots)))
        for day, slots in ordered_time_slots.items()
    ]
    review_lines = [
        f"*Review {'Edit' if editing else 'New OT'}*",
        "",
        f"*Title:* {_esc(title)}",
        f"*Days:* {', '.join(days)}",
        "*Slots:*",
        *slot_lines,
        f"*Max agents:* {max_agents if max_agents else 'Unlimited'}",
        f"*Allowed classes:* {class_summary(allowed_codes)}",
        f"*Closes:* {_deadline_label(deadline)}",
        "",
        "Publish this to the announcement group?",
    ]
    text = "\n".join(review_lines)
    if use_edit:
        await target.edit_message_text(
            text, parse_mode=ParseMode.MARKDOWN, reply_markup=_review_keyboard()
        )
    else:
        await target.reply_text(
            text, parse_mode=ParseMode.MARKDOWN, reply_markup=_review_keyboard()
        )
    return ASK_REVIEW


async def receive_deadline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Parse the deadline, then ask which classes may sign up."""
    if not _wizard_has_valid_schedule(context):
        return await _restart_day_selection(update.message, context)

    text = update.message.text.strip().lower()
    editing = bool(context.user_data.get("admin_is_editing"))

    if text in ("0", "skip", "no", "/skip"):
        # Editing keeps the existing deadline unless a new one is given.
        deadline = context.user_data.get("admin_existing_deadline") if editing else None
    else:
        try:
            hours = float(text)
            if hours <= 0:
                raise ValueError
            deadline = timezone.now() + timedelta(hours=hours)
        except ValueError:
            await update.message.reply_text(
                "Please enter a number of hours (e.g. `48`) or type `skip`.",
                parse_mode=ParseMode.MARKDOWN,
            )
            return ASK_DEADLINE

    days = _sorted_days(list(context.user_data["admin_selected_days"]))
    time_slots = context.user_data["admin_time_slots"]

    for day in days:
        if day not in time_slots:
            time_slots[day] = [8.0] if day in WEEKEND_DAYS else [2.0, 4.0]
    ordered_time_slots = {day: time_slots[day] for day in days if day in time_slots}

    context.user_data["admin_final_days"] = days
    context.user_data["admin_final_time_slots"] = ordered_time_slots
    context.user_data["admin_pending_deadline"] = deadline

    try:
        return await _ask_allowed_classes(update.message, context)
    except Exception as exc:
        # The wizard must never die just because Telegram rejected the inline
        # picker. Log the real error and offer the same step as plain text.
        logger.exception("Could not show inline class picker: %s", exc)
        await update.message.reply_text(
            "*Class access* — reply with the classes allowed for this OT.\n"
            f"Available: {class_summary(default_allowed_classes())}\n"
            "Type class names separated by commas (e.g. `IB, Supervisor`), or `all`.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return ASK_CLASSES


async def publish_reviewed_event(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Create/update the event after admin review."""
    title = context.user_data["admin_title"]
    days = context.user_data["admin_final_days"]
    ordered_time_slots = context.user_data["admin_final_time_slots"]
    max_agents = context.user_data.get("admin_max_agents")
    deadline = context.user_data.get("admin_pending_deadline")
    allowed_classes = normalize_class_codes(
        context.user_data.get("admin_final_allowed_classes")
        or context.user_data.get("admin_allowed_classes")
        or default_allowed_classes()
    )
    uid = update.effective_user.id if update.effective_user else 0

    query = update.callback_query
    if query:
        await query.edit_message_text("Publishing…")

    if not _schedule_is_valid(
        context.user_data.get("admin_final_days"),
        context.user_data.get("admin_final_time_slots"),
    ):
        return await _restart_day_selection(query or update.message, context)

    edit_event_id = context.user_data.get("admin_edit_event_id")
    if edit_event_id:
        event = await _update_event(
            edit_event_id, title, days, ordered_time_slots, max_agents, deadline, allowed_classes
        )
        announcement = format_announcement(event)
        keyboard = announcement_keyboard(await resolve_bot_username(context.bot), event.id)
        if getattr(event, "announcement_message_id", None):
            try:
                await _tg_call(lambda: context.bot.edit_message_text(
                    chat_id=settings.GROUP_CHAT_ID,
                    message_id=event.announcement_message_id,
                    text=announcement,
                    parse_mode=ParseMode.MARKDOWN,
                    reply_markup=keyboard,
                ))
            except Exception as exc:
                if not is_message_not_modified(exc):
                    logger.warning("Could not refresh announcement for event %s: %s", event.id, exc)
        confirmation = (
            f"✅ OT Event *{_esc(title)}* updated.\n"
            f"Days: {', '.join(days)}\n"
            f"Classes: {class_summary(allowed_classes)}\n"
            f"Closes: {_deadline_label(deadline)}"
        )
    else:
        event = await _create_event(
            title, uid, days, ordered_time_slots, max_agents, deadline, allowed_classes
        )
        announcement = format_announcement(event)
        keyboard = announcement_keyboard(await resolve_bot_username(context.bot), event.id)
        msg = await _tg_call(lambda: context.bot.send_message(
            chat_id=settings.GROUP_CHAT_ID,
            text=announcement,
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=keyboard,
        ))
        await _save_message_id(event, msg.message_id)
        confirmation = (
            f"✅ OT Event *{_esc(title)}* published!\n"
            f"Days: {', '.join(days)}\n"
            f"Classes: {class_summary(allowed_classes)}\n"
            f"Closes: {_deadline_label(deadline)}\n\n"
            "Use /closesignup to close manually, or it will auto-close at the deadline."
        )

    if deadline and context.job_queue:
        try:
            context.job_queue.run_once(
                deadline_alert,
                when=deadline,
                data={"event_id": event.id},
                name=f"deadline_alert_{event.id}",
            )
        except Exception as exc:
            # The event is already published; the recurring overdue sweep will
            # still close it, so a scheduling failure must not abort the flow.
            logger.warning("Could not schedule deadline job for event %s: %s", event.id, exc)

    _clear_admin_wizard(context)
    try:
        if query:
            await query.edit_message_text(confirmation, parse_mode=ParseMode.MARKDOWN)
        else:
            await update.message.reply_text(confirmation, parse_mode=ParseMode.MARKDOWN)
    except Exception as exc:
        if not is_message_not_modified(exc):
            logger.warning("Could not send publish confirmation: %s", exc)
        try:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=confirmation,
                parse_mode=ParseMode.MARKDOWN,
            )
        except Exception:
            pass
    return ConversationHandler.END


async def review_publish_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await _answer_query(query)
    await _ensure_admins_loaded()
    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return ConversationHandler.END
    return await publish_reviewed_event(update, context)


async def review_edit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await _answer_query(query)
    await _ensure_admins_loaded()
    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return ConversationHandler.END
    await query.edit_message_text(
        "Enter the new title (or type `skip` to keep current):",
        parse_mode=ParseMode.MARKDOWN,
    )
    return ASK_TITLE


# ── Deadline alert job ────────────────────────────────────────────────────────


async def deadline_alert(context) -> None:
    """JobQueue: fires at deadline — close signups and DM admins an editable list."""
    job_data = context.job.data
    event_id = job_data["event_id"]
    try:
        await begin_ot_closure_with_admin_approval(context.bot, event_id, "deadline")
    except Exception as e:
        logger.error(f"Failed in deadline_alert for event {event_id}: {e}")


async def cancel_newot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _clear_admin_wizard(context)
    await update.message.reply_text("OT creation cancelled.")
    return ConversationHandler.END


# ── /cancelot flow ────────────────────────────────────────────────────────────

@admin_only
async def cancel_event_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin runs /cancelot — shows active events with a confirm button."""
    events = await _get_open_events()
    if not events:
        await update.message.reply_text("There are no open OT events to cancel.")
        return

    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    for event in events:
        signup_count = await sync_to_async(event.signups.count)()
        buttons = [
            [InlineKeyboardButton(
                f"Yes, delete '{event.title}' and all {signup_count} signup(s)",
                callback_data=f"cancelot_confirm:{event.id}"
            )],
            [InlineKeyboardButton("No, keep it", callback_data="cancelot_abort")],
        ]
        await update.message.reply_text(
            f"Are you sure you want to *cancel and delete* the OT event:\n\n"
            f"*{_esc(event.title)}*\n\n"
            f"This will delete all {signup_count} signup(s) and cannot be undone.",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode=ParseMode.MARKDOWN,
        )


async def cancel_event_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles confirmation of OT event cancellation."""
    query = update.callback_query
    await _answer_query(query)

    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return

    if query.data == "cancelot_abort":
        await query.edit_message_text("Cancellation aborted. The OT event is still active.")
        return

    event_id = int(query.data.split(":", 1)[1])

    try:
        event = await _get_event(event_id)
        title = event.title
        ann_msg_id = event.announcement_message_id
        ann_chat_id = event.group_chat_id

        await _delete_event(event_id)

        # Try to edit the group announcement to mark as cancelled
        if ann_msg_id:
            try:
                await context.bot.edit_message_text(
                    chat_id=ann_chat_id,
                    message_id=ann_msg_id,
                    text="CANCELLED\n\n(This OT event has been cancelled by an admin.)",
                    reply_markup=InlineKeyboardMarkup([]),
                )
            except Exception:
                pass

        await query.edit_message_text(
            f"OT event *{_esc(title)}* has been deleted along with all its signups.",
            parse_mode=ParseMode.MARKDOWN,
        )

    except Exception as e:
        await query.edit_message_text(f"Failed to delete event: {e}")


# ── /cleanup flow ────────────────────────────────────────────────────────────

CLEANUP_DEFAULT_DAYS = 30


def _old_closed_event_rows(days: int) -> list[dict]:
    """Return closed OTs whose closure date is older than *days* days.

    New closures use the recorded ``closed_at``. Older rows fall back to the
    deadline (for scheduled closures) and finally to the creation date.
    """
    cutoff = timezone.now() - timedelta(days=days)
    now = timezone.now()
    rows = []
    events = (
        OTEvent.objects.filter(is_open=False)
        .annotate(signup_total=Count("signups"))
        .order_by("-created_at")
    )
    for event in events:
        if event.closed_at:
            basis, basis_label = event.closed_at, "closed"
        elif event.deadline and event.deadline <= now:
            basis, basis_label = event.deadline, "deadline"
        else:
            basis, basis_label = event.created_at, "created"
        if basis < cutoff:
            rows.append({
                "id": event.id,
                "title": event.title,
                "signup_count": event.signup_total,
                "basis": basis,
                "basis_label": basis_label,
            })
    return rows


@sync_to_async
def _find_old_closed_events(days: int) -> list[dict]:
    return _old_closed_event_rows(days)


@sync_to_async
def _delete_old_events(event_ids: list[int], days: int) -> tuple[int, int]:
    """Delete closed OT events by ID. Returns (events_deleted, signups_deleted).

    The age rule is rechecked at delete time: an event reopened or reclosed
    after the preview must never be removed by a stale confirmation button.
    """
    from django.db import transaction
    requested = set(event_ids)
    eligible_ids = [row["id"] for row in _old_closed_event_rows(days) if row["id"] in requested]
    with transaction.atomic():
        events = OTEvent.objects.filter(pk__in=eligible_ids, is_open=False)
        event_count = events.count()
        signup_count = OTSignup.objects.filter(ot_event__in=events).count()
        events.delete()
    return event_count, signup_count


@admin_only
async def cleanup_old_events(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/cleanup [days] — preview and confirm deletion of old closed OTs."""
    args = context.args or []
    if len(args) > 1:
        await update.message.reply_text("Usage: /cleanup [days] (e.g. /cleanup 30)")
        return
    try:
        days = int(args[0]) if args else CLEANUP_DEFAULT_DAYS
    except ValueError:
        await update.message.reply_text("Usage: /cleanup [days] — days must be a whole number.")
        return
    if days < 1 or days > 3650:
        await update.message.reply_text("Please choose a period between 1 and 3650 days.")
        return

    rows = await _find_old_closed_events(days)
    if not rows:
        await update.message.reply_text(
            f"No closed OT events older than {days} days were found. Nothing to clean."
        )
        return

    session = secrets.token_hex(4)
    context.user_data["cleanup_session"] = session
    context.user_data["cleanup_days"] = days
    context.user_data["cleanup_event_ids"] = [row["id"] for row in rows]

    total_signups = sum(row["signup_count"] for row in rows)
    lines = [
        f"*Cleanup preview — closed OTs older than {days} days*",
        "",
    ]
    for row in rows[:15]:
        date = timezone.localtime(row["basis"]).strftime("%d %b %Y")
        lines.append(
            f"• {_esc(row['title'])} — {row['signup_count']} signup(s) "
            f"({row['basis_label']} {date})"
        )
    if len(rows) > 15:
        lines.append(f"…and {len(rows) - 15} more event(s).")

    lines += [
        "",
        f"Delete *{len(rows)}* OT event(s) and *{total_signups}* signup(s)?",
        "This cannot be undone. Agents and Telegram group messages are kept.",
    ]
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(
            f"✅ Delete {len(rows)} events / {total_signups} signups",
            callback_data=f"cleanup_confirm:{session}",
        )],
        [InlineKeyboardButton("Cancel", callback_data=f"cleanup_cancel:{session}")],
    ])
    await update.message.reply_text(
        "\n".join(lines), parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard
    )


async def cleanup_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /cleanup confirmation. Admin-only and single-use per preview."""
    query = update.callback_query
    await _answer_query(query)
    await _ensure_admins_loaded()
    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return

    try:
        action, session = query.data.split(":", 1)
    except ValueError:
        await query.edit_message_text("Invalid cleanup request. Run /cleanup again.")
        return

    if context.user_data.get("cleanup_session") != session:
        try:
            await query.edit_message_text("This cleanup preview has expired. Run /cleanup again.")
        except Exception:
            pass
        return

    event_ids = context.user_data.pop("cleanup_event_ids", [])
    days = context.user_data.pop("cleanup_days", CLEANUP_DEFAULT_DAYS)
    context.user_data.pop("cleanup_session", None)

    if action == "cleanup_cancel":
        await query.edit_message_text("Cleanup cancelled. Nothing was deleted.")
        return

    if not event_ids:
        await query.edit_message_text("Nothing left to delete. Run /cleanup again.")
        return

    event_count, signup_count = await _delete_old_events(event_ids, days)
    await query.edit_message_text(
        f"✅ Deleted {event_count} old OT event(s) and {signup_count} signup(s)."
    )


# ── /closesignup flow ────────────────────────────────────────────────────────

@admin_only
async def close_signup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin selects one open OT event to close."""
    events = await _get_open_events()
    if not events:
        await update.message.reply_text("There are no open OT events right now.")
        return

    if len(events) == 1:
        event = events[0]
        await _send_close_confirmation_prompt(update.message, event)
        return

    keyboard = select_event_keyboard(events, "close_event")
    await update.message.reply_text(
        "Select which OT event to close:",
        reply_markup=keyboard,
    )


async def close_signup_selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Callback handler for selecting a specific event to close."""
    query = update.callback_query
    await _answer_query(query)
    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return

    try:
        event_id = int(query.data.split(":", 1)[1])
        event = await _get_event(event_id)
    except Exception:
        await query.edit_message_text("Invalid event selection.")
        return

    if not event or not event.is_open:
        await query.edit_message_text("This OT event is already closed.")
        return

    await _send_close_confirmation_prompt(query, event, use_edit=True)


async def _send_close_confirmation_prompt(target, event, use_edit: bool = False):
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Yes, close now",
                    callback_data=f"close_confirm:{event.id}",
                ),
                InlineKeyboardButton("Cancel", callback_data="close_abort"),
            ]
        ]
    )
    text = (
        f"Are you sure you want to close *{_esc(event.title)}* now?\n\n"
        "The final signup list will be sent to all admins privately for review. "
        "You can edit it before publishing."
    )
    if use_edit:
        await target.edit_message_text(
            text,
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=keyboard,
        )
    else:
        await target.reply_text(
            text,
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=keyboard,
        )


async def close_signup_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Final confirmation for closing an OT event."""
    query = update.callback_query
    await _answer_query(query)
    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return

    if query.data == "close_abort":
        await query.edit_message_text("Close cancelled. OT remains open.")
        return

    try:
        event_id = int(query.data.split(":", 1)[1])
        event = await _get_event(event_id)
    except Exception:
        await query.edit_message_text("Invalid close request.")
        return

    if not event or not event.is_open:
        await query.edit_message_text("This OT event is already closed.")
        return

    await _close_signup_for_event(event, context)
    await query.edit_message_text(
        f"✅ *{_esc(event.title)}* has been closed. The final list has been sent to all admins for review.",
        parse_mode=ParseMode.MARKDOWN,
    )


async def _close_signup_for_event(event, context):
    """Close one OT event and DM the editable final list to all admins for review."""
    await _close_event(event)
    await mark_announcement_closed(context.bot, event)

    signup_text = _closure_review_text(event, await _get_signups(event), editing=False)
    await _ensure_admins_loaded()
    all_admin_ids = set(list(settings.ADMIN_IDS) + list(_dynamic_admins))
    for admin_id in all_admin_ids:
        try:
            parts = split_text_for_telegram_messages(signup_text)
            for idx, part in enumerate(parts):
                markup = closure_approval_keyboard(event.id) if idx == len(parts) - 1 else None
                async def _send_list(aid=admin_id, text=part, reply_markup=markup):
                    return await context.bot.send_message(
                        chat_id=aid,
                        text=text,
                        parse_mode=ParseMode.MARKDOWN,
                        reply_markup=reply_markup,
                    )
                await _tg_call(_send_list)
        except Exception as exc:
            logger.warning(f"Could not DM admin {admin_id}: {exc}")


# ── Extra Admin Commands ──────────────────────────────────────────────────────


async def _send_text(target, text: str, **kwargs) -> None:
    """Reply to a message or a callback query's message."""
    if hasattr(target, "message") and hasattr(target, "answer"):
        await target.message.reply_text(text, **kwargs)
    else:
        await target.reply_text(text, **kwargs)


async def _pick_event_or_target(update, context, prefix: str, prompt: str):
    """Shared event picker for status/summary/export commands."""
    events = await _get_open_events()
    if not events:
        await update.message.reply_text("There are no open OT events right now.")
        return None
    if len(events) == 1:
        return events[0]
    await update.message.reply_text(
        prompt,
        reply_markup=select_event_keyboard(events, prefix),
    )
    return None


@admin_only
async def status_ot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin checks the current signup list without closing the event."""
    event = await _pick_event_or_target(
        update, context, "stat_event", "Select the OT to check:"
    )
    if event:
        await _send_status(update.message, event)


async def _send_status(target, event) -> None:
    signups = await _get_signups(event)
    full = f"*CURRENT STATUS (Not Closed)*\n\n{format_signup_list(event, signups)}"
    for part in split_text_for_telegram_messages(full):
        await _send_text(target, part, parse_mode=ParseMode.MARKDOWN)


async def status_event_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await _answer_query(query)
    await _ensure_admins_loaded()
    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return
    try:
        event = await _get_event(int(query.data.split(":", 1)[1]))
    except (IndexError, ValueError):
        await query.edit_message_text("Invalid selection.")
        return
    if not event or not event.is_open:
        await query.edit_message_text("That OT is no longer open.")
        return
    await query.edit_message_reply_markup(reply_markup=None)
    await _send_status(query, event)


@admin_only
async def remove_ot_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Step 1: If multiple OTs are open, let admin pick which one to remove from."""
    events = await _get_open_events()
    if not events:
        await update.message.reply_text("There are no open OT events right now.")
        return

    if len(events) == 1:
        # Only one OT — go straight to agent list
        await _show_remove_agent_list(update.message, events[0])
        return

    # Multiple OTs — show picker
    keyboard = select_event_keyboard(events, "rm_event")
    await update.message.reply_text(
        "Select the OT you want to remove an agent from:",
        reply_markup=keyboard,
    )


async def remove_select_event_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Callback: admin picked which OT to remove from."""
    query = update.callback_query
    await _answer_query(query)

    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return

    try:
        event_id = int(query.data.split(":")[1])
    except (IndexError, ValueError):
        await query.edit_message_text("Invalid selection.")
        return

    event = await _get_event(event_id)
    if not event or not event.is_open:
        await query.edit_message_text("That OT is no longer open.")
        return

    await _show_remove_agent_list(query, event)


async def _show_remove_agent_list(query_or_msg, event):
    """Render the inline agent-selection keyboard for a given OT event."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    signups = await _get_signups(event)
    if not signups:
        text = f"Nobody has signed up for *{_esc(event.title)}* yet."
        if hasattr(query_or_msg, "edit_message_text"):
            await query_or_msg.edit_message_text(text, parse_mode=ParseMode.MARKDOWN)
        else:
            await query_or_msg.reply_text(text, parse_mode=ParseMode.MARKDOWN)
        return

    seen_agents = {}
    for signup in signups:
        aid = signup.agent.id
        if aid not in seen_agents:
            seen_agents[aid] = signup.agent.agent_name

    buttons = [
        [InlineKeyboardButton(name, callback_data=f"rm_agent:{aid}:{event.id}")]
        for aid, name in seen_agents.items()
    ]
    buttons.append([InlineKeyboardButton("Cancel", callback_data="rm_agent:cancel")])

    kb = InlineKeyboardMarkup(buttons)
    text = f"*Remove from: {_esc(event.title)}*\n\nSelect the agent to remove:"
    if hasattr(query_or_msg, "edit_message_text"):
        await query_or_msg.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN)
    else:
        await query_or_msg.reply_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN)


async def remove_agent_selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Step 2: Agent was selected — show their individual day signups for removal."""
    query = update.callback_query
    await _answer_query(query)

    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return

    parts = query.data.split(":")
    if parts[1] == "cancel":
        await query.edit_message_text("Removal cancelled.")
        return

    agent_id = int(parts[1])
    event_id = int(parts[2])

    from bot.models import Agent, OTSignup
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from bot.utils import _hours_label, CLASS_TYPES

    agent = await sync_to_async(Agent.objects.get)(pk=agent_id)
    event = await _get_event(event_id)
    signups = await sync_to_async(list)(
        OTSignup.objects.filter(agent=agent, ot_event=event).order_by("day")
    )

    if not signups:
        await query.edit_message_text(f"No signups found for {_esc(agent.agent_name)}.")
        return

    buttons = []
    for signup in signups:
        hrs = float(signup.hours)
        label = _hours_label(signup.day, hrs)
        class_label = dict(CLASS_TYPES).get(signup.class_type, signup.class_type)
        text = f"Remove: {signup.day} ({label}, {class_label})"
        buttons.append([InlineKeyboardButton(text, callback_data=f"rm_day:{signup.id}:{agent_id}:{event_id}")])

    buttons.append([InlineKeyboardButton("Back to agents", callback_data=f"rm_agent_back:{event_id}")])

    await query.edit_message_text(
        f"*{_esc(agent.agent_name)}* — select the day(s) to remove:",
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode=ParseMode.MARKDOWN,
    )


async def remove_day_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Step 3: A specific day signup was tapped — delete it and refresh the day list."""
    query = update.callback_query
    await _answer_query(query)

    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return

    parts = query.data.split(":")
    signup_id = int(parts[1])
    agent_id = int(parts[2])
    event_id = int(parts[3])

    from bot.models import Agent, OTSignup
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from bot.utils import _hours_label, CLASS_TYPES

    try:
        signup = await sync_to_async(OTSignup.objects.select_related("agent", "ot_event").get)(id=signup_id)
        day = signup.day
        agent_name = signup.agent.agent_name
        telegram_id = signup.agent.telegram_id
        event_title = signup.ot_event.title
        await sync_to_async(signup.delete)()
    except OTSignup.DoesNotExist:
        await query.edit_message_text("Already deleted.")
        return

    # Tell the agent so their /myot view doesn't silently change.
    try:
        await context.bot.send_message(
            chat_id=telegram_id,
            text=(
                f"An admin removed your *{day}* signup for *{_esc(event_title)}*.\n"
                "Use /myot to see your remaining signups."
            ),
            parse_mode=ParseMode.MARKDOWN,
        )
    except Exception as exc:
        logger.warning("Could not notify agent %s about removed signup: %s", telegram_id, exc)

    # Refresh remaining signups for this agent
    agent = await sync_to_async(Agent.objects.get)(pk=agent_id)
    event = await _get_event(event_id)
    remaining = await sync_to_async(list)(
        OTSignup.objects.filter(agent=agent, ot_event=event).order_by("day")
    )

    if not remaining:
        await query.edit_message_text(
            f"Removed *{_esc(agent_name)}* ({day}).\n\nNo more signups for this agent.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    buttons = []
    for s in remaining:
        hrs = float(s.hours)
        label = _hours_label(s.day, hrs)
        class_label = dict(CLASS_TYPES).get(s.class_type, s.class_type)
        text = f"Remove: {s.day} ({label}, {class_label})"
        buttons.append([InlineKeyboardButton(text, callback_data=f"rm_day:{s.id}:{agent_id}:{event_id}")])

    buttons.append([InlineKeyboardButton("Back to agents", callback_data=f"rm_agent_back:{event_id}")])

    await query.edit_message_text(
        f"Removed *{_esc(agent_name)}* ({day}).\n\n*{_esc(agent.agent_name)}* — remaining signups:",
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode=ParseMode.MARKDOWN,
    )


async def remove_back_to_agents(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Go back to the agent list from the day-selection screen."""
    query = update.callback_query
    await _answer_query(query)

    if not is_admin(query.from_user.id):
        return

    event_id = int(query.data.split(":")[1])
    event = await _get_event(event_id)
    await _show_remove_agent_list(query, event)



# ── ConversationHandler factory ───────────────────────────────────────────────

# ── /summary, /export ────────────────────────────────────────────────────────

@admin_only
async def summary_ot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin gets a quick breakdown of hours and slots per day and class."""
    await _ensure_admins_loaded()
    event = await _pick_event_or_target(
        update, context, "sum_event", "Select the OT to summarise:"
    )
    if event:
        await _send_summary(update.message, event)


async def _send_summary(target, event) -> None:
    from collections import defaultdict

    signups = await _get_signups(event)
    if not signups:
        await _send_text(
            target,
            f"No signups for *{_esc(event.title)}* yet.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    day_data = defaultdict(lambda: {'count': 0, 'hours': 0.0})
    class_hours = defaultdict(float)
    total_hours = 0.0
    for signup in signups:
        hrs = float(signup.hours)
        day_data[signup.day]['count'] += 1
        day_data[signup.day]['hours'] += hrs
        class_hours[signup.class_type] += hrs
        total_hours += hrs

    unique_agents = len({s.agent_id for s in signups})
    lines = [f"*OT SUMMARY - {_esc(event.title)}*\n"]
    lines.append(f"Agents: {unique_agents}  |  Slots: {len(signups)}  |  Total: {total_hours:.1f}h\n")
    lines.append("*By Day:*")
    for day in event.days:
        if day in day_data:
            d = day_data[day]
            lines.append(f"  {day}: {d['count']} agent(s), {d['hours']:.1f}h")
    lines.append("\n*By Class:*")
    for code, label in CLASS_TYPES:
        if code in class_hours:
            lines.append(f"  {label}: {class_hours[code]:.1f}h")
    await _send_text(target, "\n".join(lines), parse_mode=ParseMode.MARKDOWN)


async def summary_event_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await _answer_query(query)
    await _ensure_admins_loaded()
    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return
    try:
        event = await _get_event(int(query.data.split(":", 1)[1]))
    except (IndexError, ValueError):
        await query.edit_message_text("Invalid selection.")
        return
    if not event or not event.is_open:
        await query.edit_message_text("That OT is no longer open.")
        return
    await query.edit_message_reply_markup(reply_markup=None)
    await _send_summary(query, event)


@admin_only
async def export_ot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin exports the signup list as a CSV file."""
    await _ensure_admins_loaded()
    event = await _pick_event_or_target(
        update, context, "export_event", "Select the OT to export:"
    )
    if event:
        await _send_export(context, update.effective_chat.id, event)


async def _send_export(context, chat_id: int, event) -> None:
    from bot.utils import generate_csv

    signups = await _get_signups(event)
    csv_bytes = generate_csv(event, signups)
    filename = f"OT_{event.title.replace(' ', '_')}_{event.created_at.strftime('%Y%m%d')}.csv"
    bio = io.BytesIO(csv_bytes)
    bio.name = filename
    await context.bot.send_document(
        chat_id=chat_id,
        document=bio,
        filename=filename,
        caption=f"OT Export: {event.title} ({len(signups)} signup(s))",
    )


async def export_event_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await _answer_query(query)
    await _ensure_admins_loaded()
    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return
    try:
        event = await _get_event(int(query.data.split(":", 1)[1]))
    except (IndexError, ValueError):
        await query.edit_message_text("Invalid selection.")
        return
    if not event or not event.is_open:
        await query.edit_message_text("That OT is no longer open.")
        return
    await query.edit_message_reply_markup(reply_markup=None)
    await _send_export(context, query.message.chat_id, event)


# ── Admin management ──────────────────────────────────────────────────────────

@admin_only
async def add_admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Add a new admin by replying to their message or passing their ID."""
    await _ensure_admins_loaded()

    if update.message.reply_to_message:
        target = update.message.reply_to_message.from_user
        target_id = target.id
        target_username = target.username or ""
        target_name = target.full_name or str(target_id)
    elif context.args:
        try:
            target_id = int(context.args[0])
            target_username = ""
            target_name = str(target_id)
        except ValueError:
            await update.message.reply_text("Usage: reply to someone's message, or /addadmin <telegram_id>")
            return
    else:
        await update.message.reply_text("Usage: reply to someone's message, or /addadmin <telegram_id>")
        return

    if target_id in settings.ADMIN_IDS:
        await update.message.reply_text("This user is already a super admin.")
        return
    if target_id in _dynamic_admins:
        await update.message.reply_text(f"User {target_id} is already an admin.")
        return

    await _db_add_admin(target_id, target_username, target_name, update.effective_user.id)
    _dynamic_admins.add(target_id)

    display = f"@{target_username}" if target_username else target_name
    await update.message.reply_text(
        f"Admin added: *{_esc(display)}* (ID: `{target_id}`)",
        parse_mode=ParseMode.MARKDOWN,
    )


@admin_only
async def remove_admin_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show list of dynamically added admins to remove."""
    await _ensure_admins_loaded()
    dynamic = await _get_all_dynamic_admins()

    if not dynamic:
        await update.message.reply_text(
            "No bot-managed admins to remove.\n"
            "Super admins from the environment cannot be removed via bot."
        )
        return

    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    buttons = []
    for a in dynamic:
        label = f"@{a.telegram_username}" if a.telegram_username else (a.telegram_name or str(a.telegram_id))
        buttons.append([InlineKeyboardButton(f"Remove: {label}", callback_data=f"rmadmin:{a.telegram_id}")])
    buttons.append([InlineKeyboardButton("Cancel", callback_data="rmadmin:cancel")])

    await update.message.reply_text(
        "Select the admin to remove:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def remove_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await _answer_query(query)
    if not is_admin(query.from_user.id):
        return

    action = query.data.split(":", 1)[1]
    if action == "cancel":
        await query.edit_message_text("Cancelled.")
        return

    target_id = int(action)
    await _db_remove_admin(target_id)
    _dynamic_admins.discard(target_id)
    await query.edit_message_text(f"Admin {target_id} has been removed.")


@admin_only
async def list_admins(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """List all current admins."""
    await _ensure_admins_loaded()
    lines = ["*Current Admins:*\n", "*Super Admins (env):*"]
    for aid in settings.ADMIN_IDS:
        lines.append(f"  - `{aid}`")

    dynamic = await _get_all_dynamic_admins()
    if dynamic:
        lines.append("\n*Bot-managed Admins:*")
        for a in dynamic:
            display = f"@{a.telegram_username}" if a.telegram_username else (a.telegram_name or str(a.telegram_id))
            lines.append(f"  - {_esc(display)} (`{a.telegram_id}`)")
    else:
        lines.append("\nNo bot-managed admins.")

    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)


async def cancel_newot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancel the /newot or /editot flow."""
    _clear_admin_wizard(context)
    msg = "OT creation/edit cancelled."
    if update.callback_query:
        await update.callback_query.edit_message_text(msg)
    else:
        await update.message.reply_text(msg)
    return ConversationHandler.END


# ── /disableday command ───────────────────────────────────────────────────────

@sync_to_async
def _set_disabled_days(event_id: int, disabled_days: list) -> None:
    """Persist the disabled_days list for a single OT event."""
    OTEvent.objects.filter(pk=event_id).update(disabled_days=disabled_days)


@sync_to_async
def _count_signups_on_days(event_id: int, days: list) -> int:
    """Existing signups on days an admin is about to close."""
    if not days:
        return 0
    return OTSignup.objects.filter(ot_event_id=event_id, day__in=days).count()


async def refresh_group_announcement(bot, event_id: int) -> None:
    """Keep the group announcement in sync with day/config changes."""
    event = await _get_event(event_id)
    if not event or not event.is_open or not event.announcement_message_id:
        return
    keyboard = announcement_keyboard(await resolve_bot_username(bot), event.id)
    try:
        await _tg_call(lambda: bot.edit_message_text(
            chat_id=settings.GROUP_CHAT_ID,
            message_id=event.announcement_message_id,
            text=format_announcement(event),
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=keyboard,
        ))
    except Exception as exc:
        if not is_message_not_modified(exc):
            logger.warning("Could not refresh announcement for event %s: %s", event_id, exc)


def _disableday_keyboard(event, pending_disabled: list) -> InlineKeyboardMarkup:
    """Build a toggle keyboard: ✅ = open, 🔒 = signups disabled."""
    disabled_set = set(pending_disabled)
    buttons = []
    for day in event.days:
        icon = "🔒" if day in disabled_set else "✅"
        buttons.append([
            InlineKeyboardButton(
                f"{icon} {day}",
                callback_data=f"disableday_toggle:{event.id}:{day}",
            )
        ])
    buttons.append([
        InlineKeyboardButton("✔️ Done", callback_data=f"disableday_done:{event.id}"),
        InlineKeyboardButton("Cancel", callback_data="disableday_cancel"),
    ])
    return InlineKeyboardMarkup(buttons)


@admin_only
async def disableday_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin runs /disableday — show event picker or go straight to day toggle."""
    await _ensure_admins_loaded()
    events = await _get_open_events()
    if not events:
        await update.message.reply_text("There are no open OT events right now.")
        return

    if len(events) == 1:
        event = events[0]
        context.user_data["admin_disableday_pending"] = list(event.disabled_days or [])
        await update.message.reply_text(
            f"Toggle days for *{_esc(event.title)}*:\n"
            "✅ = open to signups  |  🔒 = signups disabled",
            reply_markup=_disableday_keyboard(event, context.user_data["admin_disableday_pending"]),
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    # Multiple OT events — show picker first
    keyboard = select_event_keyboard(events, "disableday_event")
    await update.message.reply_text(
        "Select the OT event to manage days for:",
        reply_markup=keyboard,
    )


async def disableday_select_event_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin picked an event from the multi-OT picker for /disableday."""
    query = update.callback_query
    await _answer_query(query)
    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return

    try:
        event_id = int(query.data.split(":")[1])
    except (IndexError, ValueError):
        await query.edit_message_text("Invalid selection.")
        return

    event = await _get_event(event_id)
    if not event or not event.is_open:
        await query.edit_message_text("That OT event is no longer open.")
        return

    context.user_data["admin_disableday_pending"] = list(event.disabled_days or [])
    await query.edit_message_text(
        f"Toggle days for *{_esc(event.title)}*:\n"
        "✅ = open to signups  |  🔒 = signups disabled",
        reply_markup=_disableday_keyboard(event, context.user_data["admin_disableday_pending"]),
        parse_mode=ParseMode.MARKDOWN,
    )


async def disableday_toggle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Toggle a single day's disabled state (in-memory, not yet saved)."""
    query = update.callback_query
    await _answer_query(query)
    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return

    try:
        _prefix, event_id_str, day = query.data.split(":", 2)
        event_id = int(event_id_str)
    except (ValueError, TypeError):
        await query.edit_message_text("Invalid data.")
        return

    event = await _get_event(event_id)
    if not event or not event.is_open:
        await query.edit_message_text("This OT event is no longer open.")
        return

    pending = context.user_data.setdefault("admin_disableday_pending", list(event.disabled_days or []))
    if day in pending:
        pending.remove(day)
    else:
        pending.append(day)

    try:
        await query.edit_message_reply_markup(
            reply_markup=_disableday_keyboard(event, pending)
        )
    except Exception:
        pass  # No-op if keyboard is identical


async def disableday_done_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Save the toggled disabled_days to the DB and confirm."""
    query = update.callback_query
    await _answer_query(query)
    if not is_admin(query.from_user.id):
        await _deny_callback(query)
        return

    try:
        event_id = int(query.data.split(":")[1])
    except (IndexError, ValueError):
        await query.edit_message_text("Invalid selection.")
        return

    event = await _get_event(event_id)
    if not event or not event.is_open:
        await query.edit_message_text("This OT event is no longer open.")
        return

    pending = context.user_data.pop("admin_disableday_pending", [])
    previously_disabled = set(event.disabled_days or [])
    newly_disabled = [d for d in pending if d not in previously_disabled]
    affected_signups = await _count_signups_on_days(event_id, newly_disabled)

    await _set_disabled_days(event_id, pending)
    await refresh_group_announcement(context.bot, event_id)

    open_days = [d for d in event.days if d not in pending]
    locked_days = [d for d in event.days if d in pending]

    parts = []
    if open_days:
        parts.append("✅ *Open:* " + ", ".join(open_days))
    if locked_days:
        parts.append("🔒 *Disabled:* " + ", ".join(locked_days))
    if affected_signups:
        parts.append(
            f"⚠️ {affected_signups} existing signup(s) on newly closed days were kept. "
            "Contact those agents yourself if needed."
        )

    await query.edit_message_text(
        f"*{_esc(event.title)}* — day status updated:\n\n" + "\n".join(parts),
        parse_mode=ParseMode.MARKDOWN,
    )


async def disableday_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancel without saving."""
    query = update.callback_query
    await _answer_query(query)
    context.user_data.pop("admin_disableday_pending", None)
    await query.edit_message_text("Cancelled. No changes were saved.")


# ── ConversationHandler factory ───────────────────────────────────────────────

def build_admin_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[
            CommandHandler("newot", newot_start, filters=filters.ChatType.PRIVATE),
            CommandHandler("editot", editot_start, filters=filters.ChatType.PRIVATE),
        ],
        states={
            ASK_EDIT_SELECT: [CallbackQueryHandler(edit_select_callback, pattern=r"^edit_event:")],
            ASK_TITLE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_title),
                CommandHandler("skip", receive_title),
            ],
            ASK_DAYS: [
                CallbackQueryHandler(toggle_day, pattern=r"^day_toggle:"),
                CallbackQueryHandler(days_done, pattern=r"^days_done$"),
            ],
            ASK_SLOTS: [
                CallbackQueryHandler(toggle_slot, pattern=r"^slot_toggle:"),
                CallbackQueryHandler(ask_custom_slot, pattern=r"^slot_custom:"),
                CallbackQueryHandler(slot_done, pattern=r"^slot_done:"),
            ],
            ASK_SLOT_CUSTOM: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_custom_slot)
            ],
            ASK_MAX: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_max_agents)
            ],
            ASK_DEADLINE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_deadline),
                CommandHandler("skip", receive_deadline),
            ],
            ASK_CLASSES: [
                CallbackQueryHandler(toggle_admin_class, pattern=r"^class_toggle:"),
                CallbackQueryHandler(classes_done, pattern=r"^classes_done$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_classes_text),
            ],
            ASK_REVIEW: [
                CallbackQueryHandler(review_publish_callback, pattern=r"^review_publish$"),
                CallbackQueryHandler(review_edit_callback, pattern=r"^review_edit$"),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_newot)],
        # Without this, /newot and /editot are ignored mid-flow (entry points only run when state is None).
        allow_reentry=True,
        per_user=True,
        per_chat=True,
        per_message=False,
    )
