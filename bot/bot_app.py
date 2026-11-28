import asyncio
import logging
from telegram import Update
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes, filters
from django.conf import settings
from telegram.request import HTTPXRequest

from bot.handlers.admin_handlers import (
    build_admin_conversation,
    close_signup,
    close_signup_selected,
    close_signup_confirm_callback,
    closure_edit_callback,
    closure_remove_callback,
    closure_done_callback,
    approve_closure_callback,
    skip_closure_callback,
    scan_overdue_deadlines_on_startup,
    status_ot,
    remove_ot_start,
    remove_select_event_callback,
    remove_agent_selected,
    remove_day_callback,
    remove_back_to_agents,
    cancel_event_start,
    cancel_event_confirm,
    cleanup_old_events,
    cleanup_callback,
    summary_ot,
    export_ot,
    add_admin_cmd,
    remove_admin_start,
    remove_admin_callback,
    list_admins,
    editot_start,
    disableday_start,
    disableday_select_event_callback,
    disableday_toggle_callback,
    disableday_done_callback,
    disableday_cancel_callback,
    status_event_callback,
    summary_event_callback,
    export_event_callback,
)
from bot.handlers.user_handlers import (
    build_user_conversation,
    my_ot,
    cancel_signup,
    help_cmd,
    _outdated_signup_callback,
)

logger = logging.getLogger(__name__)


async def _ptb_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log and swallow handler exceptions so one bad update does not stall the bot.

    Callback queries are acknowledged here as a last resort: if a handler
    raised before calling ``answer()``, Telegram would otherwise leave an
    endless loading spinner on the button.
    """
    callback_data = None
    user_id = None
    if isinstance(update, Update):
        callback_data = update.callback_query.data if update.callback_query else None
        user_id = update.effective_user.id if update.effective_user else None
    logger.error(
        "Exception while handling Telegram update (user=%s, callback=%r, error=%r)",
        user_id,
        callback_data,
        context.error,
        exc_info=context.error,
    )

    if not isinstance(update, Update):
        return

    message = "Something went wrong. Please try that step again."
    try:
        if update.callback_query:
            query = update.callback_query
            try:
                await query.answer(message, show_alert=True)
            except Exception:
                # Already answered by the handler; that is fine.
                pass
            try:
                await query.edit_message_text(message)
            except Exception:
                pass
            return
        if update.effective_message:
            await update.effective_message.reply_text(message)
    except Exception:
        logger.exception("Failed to notify user after handler error")


_ptb_application = None
_lifecycle_lock = asyncio.Lock()
_update_lock = asyncio.Lock()
_ptb_started = False

def get_ptb_application():
    """
    Returns the singleton instance of the Telegram Application.
    Builds it on the first call.
    """
    global _ptb_application
    if _ptb_application is None:
        token = settings.TELEGRAM_BOT_TOKEN
        if not token:
            logger.error("TELEGRAM_BOT_TOKEN is not set.")
            return None

        # Telegram requests can be slow/unreliable when testing locally (tunnels,
        # intermittent connectivity). Increase timeouts so handlers don't crash
        # on transient latency.
        request = HTTPXRequest(
            connect_timeout=15.0,
            read_timeout=30.0,
            write_timeout=30.0,
            pool_timeout=15.0,
        )

        app = (
            Application.builder()
            .token(token)
            .request(request)
            # Sequential updates reduce lag and race issues with ConversationHandler.
            .concurrent_updates(False)
            .post_init(scan_overdue_deadlines_on_startup)
            .build()
        )
        app.add_error_handler(_ptb_error_handler)

        # Register admin conversation (/newot flow)
        app.add_handler(build_admin_conversation())

        # Register user conversation (/start flow)
        app.add_handler(build_user_conversation())

        # Standalone command handlers (outside conversation)
        app.add_handler(CommandHandler("closesignup", close_signup, filters=filters.ChatType.PRIVATE))
        app.add_handler(CommandHandler("status", status_ot, filters=filters.ChatType.PRIVATE))
        app.add_handler(CommandHandler("remove", remove_ot_start, filters=filters.ChatType.PRIVATE))
        app.add_handler(CommandHandler("cancelot", cancel_event_start, filters=filters.ChatType.PRIVATE))
        app.add_handler(CommandHandler("cleanup", cleanup_old_events, filters=filters.ChatType.PRIVATE))
        app.add_handler(CommandHandler("myot", my_ot, filters=filters.ChatType.PRIVATE))
        app.add_handler(CommandHandler("summary", summary_ot, filters=filters.ChatType.PRIVATE))
        app.add_handler(CommandHandler("export", export_ot, filters=filters.ChatType.PRIVATE))
        app.add_handler(CommandHandler("addadmin", add_admin_cmd, filters=filters.ChatType.PRIVATE))
        app.add_handler(CommandHandler("removeadmin", remove_admin_start, filters=filters.ChatType.PRIVATE))
        app.add_handler(CommandHandler("listadmins", list_admins, filters=filters.ChatType.PRIVATE))
        app.add_handler(CommandHandler("disableday", disableday_start, filters=filters.ChatType.PRIVATE))
        app.add_handler(CommandHandler("help", help_cmd, filters=filters.ChatType.PRIVATE))
        # Conversation fallbacks handle /cancel inside a wizard; this covers
        # presses outside any wizard so the command never looks broken.
        app.add_handler(CommandHandler("cancel", cancel_signup, filters=filters.ChatType.PRIVATE))

        # Inline button callbacks that live outside a conversation
        app.add_handler(CallbackQueryHandler(remove_select_event_callback, pattern=r"^rm_event:"))
        app.add_handler(CallbackQueryHandler(remove_agent_selected, pattern=r"^rm_agent:"))
        app.add_handler(CallbackQueryHandler(remove_day_callback, pattern=r"^rm_day:"))
        app.add_handler(CallbackQueryHandler(remove_back_to_agents, pattern=r"^rm_agent_back:"))
        app.add_handler(CallbackQueryHandler(cancel_event_confirm, pattern=r"^cancelot_confirm:"))
        app.add_handler(CallbackQueryHandler(cancel_event_confirm, pattern=r"^cancelot_abort$"))
        app.add_handler(CallbackQueryHandler(cleanup_callback, pattern=r"^cleanup_confirm:"))
        app.add_handler(CallbackQueryHandler(cleanup_callback, pattern=r"^cleanup_cancel:"))
        app.add_handler(CallbackQueryHandler(remove_admin_callback, pattern=r"^rmadmin:"))
        app.add_handler(CallbackQueryHandler(close_signup_selected, pattern=r"^close_event:"))
        app.add_handler(CallbackQueryHandler(close_signup_confirm_callback, pattern=r"^close_confirm:"))
        app.add_handler(CallbackQueryHandler(close_signup_confirm_callback, pattern=r"^close_abort$"))
        app.add_handler(CallbackQueryHandler(closure_edit_callback, pattern=r"^closure_edit:"))
        app.add_handler(CallbackQueryHandler(closure_remove_callback, pattern=r"^closure_remove:"))
        app.add_handler(CallbackQueryHandler(closure_done_callback, pattern=r"^closure_done:"))
        app.add_handler(CallbackQueryHandler(approve_closure_callback, pattern=r"^approve_closure:"))
        app.add_handler(CallbackQueryHandler(skip_closure_callback, pattern=r"^skip_closure:"))
        app.add_handler(CallbackQueryHandler(disableday_select_event_callback, pattern=r"^disableday_event:"))
        app.add_handler(CallbackQueryHandler(disableday_toggle_callback, pattern=r"^disableday_toggle:"))
        app.add_handler(CallbackQueryHandler(disableday_done_callback, pattern=r"^disableday_done:"))
        app.add_handler(CallbackQueryHandler(disableday_cancel_callback, pattern=r"^disableday_cancel$"))
        app.add_handler(CallbackQueryHandler(status_event_callback, pattern=r"^stat_event:"))
        app.add_handler(CallbackQueryHandler(summary_event_callback, pattern=r"^sum_event:"))
        app.add_handler(CallbackQueryHandler(export_event_callback, pattern=r"^export_event:"))

        # User inline callbacks from old keyboards (day/hour selection). We don't use them anymore,
        # but answering them prevents the Telegram loading spinner.
        app.add_handler(
            CallbackQueryHandler(
                _outdated_signup_callback,
                pattern=r"^(user_signup:|uday_toggle:|udays_done:|uhour:|uclass:|uconfirm:)",
            )
        )

        _ptb_application = app
    return _ptb_application


async def ensure_ptb_started():
    """Initialize and start the PTB application exactly once per process.

    ``Application.initialize()`` does *not* call ``post_init`` and does not
    start the JobQueue (verified with python-telegram-bot 22.x). Webhook
    deployments must therefore start the application explicitly.
    """
    global _ptb_started
    app = get_ptb_application()
    if app is None:
        return None
    if _ptb_started:
        return app

    async with _lifecycle_lock:
        if _ptb_started:
            return app
        if not getattr(app, "_initialized", False):
            await app.initialize()
        if not app.running:
            await app.start()

        # post_init is only called by run_polling/run_webhook, not by our
        # custom webhook view, so run the overdue scan explicitly here.
        await scan_overdue_deadlines_on_startup(app)

        # scan_overdue_deadlines_on_startup also registers the periodic sweep
        # for dashboard-created events, so polling and webhook share one path.
        _ptb_started = True
        return app


async def shutdown_ptb() -> None:
    """Stop the PTB application cleanly during ASGI shutdown."""
    app = _ptb_application
    if app is None:
        return
    async with _lifecycle_lock:
        try:
            if app.running:
                await app.stop()
            if getattr(app, "_initialized", False):
                await app.shutdown()
        except Exception:
            logger.exception("Failed to shut down PTB application cleanly")


async def process_update_safely(update: Update) -> None:
    """Serialize webhook updates.

    PTB's ``concurrent_updates(False)`` only governs updates delivered through
    its own update queue. Our webhook calls ``process_update`` directly, so we
    need an explicit lock to prevent two HTTP requests from racing over the
    same ``context.user_data``.
    """
    app = await ensure_ptb_started()
    if app is None:
        raise RuntimeError("Telegram bot application is not configured")
    async with _update_lock:
        await app.process_update(update)
