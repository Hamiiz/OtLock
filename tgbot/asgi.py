import os
from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tgbot.settings")

django_application = get_asgi_application()


async def application(scope, receive, send):
    """ASGI entry point with PTB lifecycle management.

    Django's default ASGI app has no lifespan handling for the Telegram
    Application, which is required to start its JobQueue and run the startup
    overdue-deadline scan. Webhook requests still route to Django normally.
    """
    if scope["type"] != "lifespan":
        await django_application(scope, receive, send)
        return

    # Imported lazily so Django's app registry is ready.
    from bot.bot_app import ensure_ptb_started, shutdown_ptb

    while True:
        message = await receive()
        if message["type"] == "lifespan.startup":
            try:
                await ensure_ptb_started()
            except Exception as exc:
                await send({"type": "lifespan.startup.failed", "message": str(exc)})
                return
            await send({"type": "lifespan.startup.complete"})
        elif message["type"] == "lifespan.shutdown":
            try:
                await shutdown_ptb()
            finally:
                await send({"type": "lifespan.shutdown.complete"})
            return
