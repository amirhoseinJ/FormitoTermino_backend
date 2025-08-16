# users/management/commands/run_tgbot.py

from django.core.management.base import BaseCommand
from django.conf import settings
from asgiref.sync import sync_to_async

import asyncio
from datetime import timedelta
from django.utils import timezone
import pytz
import logging

from telegram.ext import Application, CommandHandler, ContextTypes
from telegram import Update
from telegram.error import NetworkError, TimedOut, RetryAfter, Forbidden, BadRequest

from users.models import TelegramLink, UserEvent
from users.utils import get_user_timezone


log = logging.getLogger(__name__)

# ---- DB helpers (sync functions wrapped via sync_to_async) ----

@sync_to_async
def _get_link_or_none(code: str):
    try:
        return TelegramLink.objects.get(code=code, is_verified=False)
    except TelegramLink.DoesNotExist:
        return None

@sync_to_async
def _mark_verified(link: TelegramLink, telegram_user_id: int):
    link.telegram_user_id = telegram_user_id
    link.is_verified = True
    link.save(update_fields=["telegram_user_id", "is_verified"])

@sync_to_async
def _is_expired(link: TelegramLink) -> bool:
    expiry_minutes = getattr(settings, "TELEGRAM_LINK_EXPIRY_MINUTES", 15)
    return link.created_at + timedelta(minutes=expiry_minutes) < timezone.now()

@sync_to_async
def _get_user_by_telegram_id(telegram_user_id: int):
    try:
        link = TelegramLink.objects.get(telegram_user_id=telegram_user_id, is_verified=True)
        return link.user
    except TelegramLink.DoesNotExist:
        return None

@sync_to_async
def _get_upcoming_events(user):
    """Get events from now to one month later"""
    now = timezone.now()
    one_month_later = now + timedelta(days=30)
    events = UserEvent.objects.filter(
        user=user,
        start__gte=now,
        start__lte=one_month_later
    ).order_by('start')
    return list(events)

# NEW: helpers for reminder scanning
@sync_to_async
def _get_due_events_for_next_hour():
    """
    Return events that start within the next hour and haven't been reminded yet.
    Only returns events starting after 'now' (we don't send for events that already started).
    """
    now = timezone.now()
    horizon = now + timedelta(hours=1)
    qs = (
        UserEvent.objects
        .select_related("user")
        .filter(
            start__gt=now,
            start__lte=horizon,
            reminder_1h_sent=False,
        )
        .order_by("start")
    )
    return list(qs)

@sync_to_async
def _get_verified_link_for_user(user_id: int):
    return (
        TelegramLink.objects
        .filter(user_id=user_id, is_verified=True, telegram_user_id__isnull=False)
        .order_by("-created_at")
        .first()
    )

@sync_to_async
def _mark_event_reminded(event_id: int):
    """
    Mark the 1h reminder as sent. Returns True if we actually updated the row.
    Keep this separate so you can decide to mark after a successful send.
    """
    updated = UserEvent.objects.filter(id=event_id, reminder_1h_sent=False).update(reminder_1h_sent=True)
    return updated == 1


# --- NEW: robust send helper with retry-on-connection-error ---
async def _send_text_with_retry(bot, chat_id: int, text: str):
    """
    Send a Telegram message, retrying every 5s on transient connection issues.
    - Respects RetryAfter if Telegram rate-limits us.
    - Does NOT retry on Forbidden/BadRequest (permanent errors).
    """
    while True:
        try:
            await bot.send_message(chat_id=chat_id, text=text)
            return
        except RetryAfter as e:
            delay = max(1, int(getattr(e, "retry_after", 5)))
            log.warning("Rate limited by Telegram. Retrying in %s seconds...", delay)
            await asyncio.sleep(delay)
        except (NetworkError, TimedOut, asyncio.TimeoutError, OSError) as e:
            log.warning("Network/connection error while sending message: %s. Retrying in 5s...", e)
            await asyncio.sleep(5)
        except (Forbidden, BadRequest) as e:
            # Permanent problems: user blocked bot, invalid chat, malformed message, etc.
            log.error("Permanent error sending message to %s: %s (no retry).", chat_id, e)
            raise
        except Exception as e:
            # Unknown error - log and retry conservatively
            log.exception("Unexpected error sending message to %s: %s. Retrying in 5s...", chat_id, e)
            await asyncio.sleep(5)


class Command(BaseCommand):
    help = "Run Telegram bot with long polling (no webhook needed)"

    def handle(self, *args, **options):
        token = getattr(settings, "TELEGRAM_BOT_TOKEN", None)
        if not token:
            self.stderr.write("TELEGRAM_BOT_TOKEN not set in settings.")
            return
        asyncio.run(self._run(token))

    async def _run(self, token: str):
        """
        Start the bot and keep it alive. On any connection-related failure,
        cleanly shut down and retry the whole startup after 5 seconds.
        """
        while True:
            app = None
            reminder_task = None
            try:
                app = Application.builder().token(token).build()

                async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
                    # /start <code>
                    args = context.args
                    if not args:
                        await _safe_reply(update, "Open the link from the app to connect your account.")
                        return

                    code = args[0]
                    link = await _get_link_or_none(code)
                    if not link:
                        await _safe_reply(update, "Invalid or already used code. Please try connecting again from the app.")
                        return

                    if await _is_expired(link):
                        await _safe_reply(update, "This code has expired. Please generate a new one from the app.")
                        return

                    await _mark_verified(link, update.effective_user.id)
                    await _safe_reply(update, "Your account is connected ✅. You'll receive updates here.")

                async def viewevents(update: Update, context: ContextTypes.DEFAULT_TYPE):
                    """Show all events from now up to a month later"""
                    user = await _get_user_by_telegram_id(update.effective_user.id)
                    if not user:
                        await _safe_reply(update, "❌ Your account is not connected. Please connect first using the app.")
                        return

                    events = await _get_upcoming_events(user)

                    if not events:
                        await _safe_reply(update, "🗓 No upcoming events in the next month.")
                        return

                    message_lines = ["🗓 **Your Upcoming Events (Next 30 Days):**\n"]

                    for event in events:
                        user_tz = await sync_to_async(get_user_timezone)(user)
                        tz = pytz.timezone(user_tz)
                        local_start = event.start.astimezone(tz)
                        local_end = event.end.astimezone(tz)
                        date_str = local_start.strftime("%Y-%m-%d")
                        start_time = local_start.strftime("%H:%M")
                        end_time = local_end.strftime("%H:%M")

                        event_line = f"🗓 **{event.title}**\n"
                        event_line += f"   🗓 {date_str} | ⏰ {start_time} - {end_time}"
                        if event.location:
                            event_line += f"\n   📍 {event.location}"
                        if event.description:
                            desc = event.description[:1000] + "..." if len(event.description) > 1000 else event.description
                            event_line += f"\n   📝 {desc}"
                        source_icon = "🔵" if event.source == "google-sync" else "⚪"
                        event_line += f"\n   {source_icon} {event.source}"
                        message_lines.append(event_line + "\n")

                    message = "\n".join(message_lines)
                    if len(message) > 4000:
                        await _safe_reply(update, message[:4000] + "...\n\n(Message truncated due to length)")
                    else:
                        await _safe_reply(update, message)

                app.add_handler(CommandHandler("start", start))
                app.add_handler(CommandHandler("viewevents", viewevents))

                # NEW: periodic reminder loop
                async def _check_and_send_reminders():
                    """
                    - Runs repeatedly while the bot is alive.
                    - Finds events starting within 1 hour (and > now), not yet reminded.
                    - Sends the 1h reminder once, in user's timezone.
                    """
                    try:
                        events = await _get_due_events_for_next_hour()
                        for evt in events:
                            link = await _get_verified_link_for_user(evt.user_id)
                            if not link:
                                # User not connected -> skip (do not mark as sent)
                                continue

                            # Prepare message in user's timezone
                            tz_name = await sync_to_async(get_user_timezone)(evt.user)
                            tz = pytz.timezone(tz_name)
                            local_start = evt.start.astimezone(tz)
                            mins_left = max(0, int((evt.start - timezone.now()).total_seconds() // 60))

                            text = (
                                f"⏰ Reminder: “{evt.title}” starts in {mins_left} minute(s).\n"
                                f"🗓 {local_start.strftime('%Y-%m-%d')} ⏰ {local_start.strftime('%H:%M')} ({tz_name})"
                                + (f"\n📍 {evt.location}" if evt.location else "")
                            )

                            # Send with retry on transient errors, then mark as sent
                            try:
                                await _send_text_with_retry(app.bot, chat_id=link.telegram_user_id, text=text)
                                updated_ok = await _mark_event_reminded(evt.id)
                                if not updated_ok:
                                    # Already marked elsewhere; nothing more to do
                                    pass
                            except (Forbidden, BadRequest):
                                # Do NOT mark as sent if we can't reach the user permanently
                                log.warning("Skipping reminder for event %s due to permanent error.", evt.id)
                            except Exception:
                                log.exception("Failed to send Telegram reminder for event %s", evt.id)
                                # Do NOT mark as sent if sending failed

                    except Exception:
                        log.exception("Reminder loop iteration failed")

                async def _reminder_loop():
                    # First immediate check on startup (covers catch-up scenario)
                    await _check_and_send_reminders()
                    # Then repeat
                    while True:
                        await asyncio.sleep(15)  # 10–30s is fine; shorter helps near-edge cases
                        await _check_and_send_reminders()

                # Run long-polling + reminder loop
                await app.initialize()
                await app.start()
                self.stdout.write("Telegram bot polling started.")
                reminder_task = asyncio.create_task(_reminder_loop())

                # Start polling (may raise on connection failure)
                await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)

                # Keep alive until something stops us
                await asyncio.Event().wait()

            except (NetworkError, TimedOut, asyncio.TimeoutError, OSError) as e:
                log.error("Telegram connection error: %s. Will retry in 5 seconds...", e)
                self.stdout.write(self.style.WARNING("Connection error. Retrying in 5 seconds..."))
                # fall through to finally for cleanup, then sleep and restart
            except Exception as e:
                log.exception("Unexpected fatal error in bot loop: %s", e)
                self.stdout.write(self.style.WARNING("Unexpected error. Retrying in 5 seconds..."))
            finally:
                # Cleanup if partially/fully started
                try:
                    if reminder_task:
                        reminder_task.cancel()
                        with contextlib.suppress(Exception):
                            await reminder_task
                except Exception:
                    pass
                if app is not None:
                    with contextlib.suppress(Exception):
                        await app.updater.stop()
                    with contextlib.suppress(Exception):
                        await app.stop()
                    with contextlib.suppress(Exception):
                        await app.shutdown()

                # Wait 5 seconds before retrying the whole startup
                await asyncio.sleep(5)


async def _safe_reply(update: Update, text: str):
    try:
        if update.message:
            await update.message.reply_text(text, parse_mode='Markdown')
        elif update.callback_query:
            await update.callback_query.answer()
            await update.callback_query.edit_message_text(text, parse_mode='Markdown')
    except RetryAfter as e:
        delay = max(1, int(getattr(e, "retry_after", 5)))
        await asyncio.sleep(delay)
        # one retry after rate limit
        if update.message:
            await update.message.reply_text(text, parse_mode='Markdown')
        elif update.callback_query:
            await update.callback_query.edit_message_text(text, parse_mode='Markdown')
    except (NetworkError, TimedOut, asyncio.TimeoutError, OSError):
        # transient error: retry once after 5s
        await asyncio.sleep(5)
        if update.message:
            await update.message.reply_text(text, parse_mode='Markdown')
        elif update.callback_query:
            await update.callback_query.edit_message_text(text, parse_mode='Markdown')
    except (Forbidden, BadRequest):
        # permanent, don't retry
        log.warning("Permanent error replying to user (no retry).")
    except Exception:
        log.exception("Unexpected error in _safe_reply")


# Small helper for contextlib in finally block
import contextlib
