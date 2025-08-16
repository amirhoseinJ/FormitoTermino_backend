# users/telegram_utils.py

import asyncio
from datetime import timedelta
from django.utils import timezone
from django.conf import settings
import pytz
from telegram import Bot
from telegram.error import TelegramError
from asgiref.sync import sync_to_async
from users.models import UserEvent, TelegramLink, EventReminder
from users.utils import get_user_timezone


@sync_to_async
def _check_reminder_exists(event):
    return EventReminder.objects.filter(event=event, sent=True).exists()


@sync_to_async
def _get_telegram_link(user):
    try:
        return TelegramLink.objects.get(user=user, is_verified=True)
    except TelegramLink.DoesNotExist:
        return None


@sync_to_async
def _create_reminder(event, now):
    return EventReminder.objects.create(event=event, sent_at=now, sent=True)


@sync_to_async
def _get_upcoming_events():
    now = timezone.now()
    return list(UserEvent.objects.filter(
        start__gte=now + timedelta(minutes=5),
        start__lte=now + timedelta(hours=1)
    ).select_related('user'))


async def send_immediate_reminder_if_needed(event: UserEvent):
    """
    Send immediate reminder if event is due in less than 1 hour
    Call this when creating events or when bot starts up
    """
    now = timezone.now()
    time_until_event = event.start - now

    # If event is in less than 1 hour but more than 5 minutes, send reminder
    if timedelta(minutes=5) <= time_until_event <= timedelta(hours=1):
        token = getattr(settings, "TELEGRAM_BOT_TOKEN", None)
        if not token:
            return

        # Check if reminder already sent
        reminder_exists = await _check_reminder_exists(event)
        if reminder_exists:
            return

        # Get user's telegram connection
        telegram_link = await _get_telegram_link(event.user)
        if not telegram_link:
            return

        bot = Bot(token=token)
        await _send_immediate_reminder(bot, telegram_link.telegram_user_id, event)

        # Mark reminder as sent
        await _create_reminder(event, now)


async def _send_immediate_reminder(bot: Bot, telegram_user_id: int, event: UserEvent):
    """Send immediate reminder message"""
    try:
        # Get user timezone for display
        user_tz = await sync_to_async(get_user_timezone)(event.user)
        tz = pytz.timezone(user_tz)

        # Convert to user timezone
        local_start = event.start.astimezone(tz)
        now = timezone.now().astimezone(tz)
        time_until = event.start - timezone.now()

        # Calculate time remaining
        minutes_until = int(time_until.total_seconds() / 60)
        if minutes_until >= 60:
            hours = minutes_until // 60
            mins = minutes_until % 60
            time_remaining = f"{hours}h {mins}m" if mins > 0 else f"{hours}h"
        else:
            time_remaining = f"{minutes_until}m"

        # Format reminder message
        time_str = local_start.strftime("%H:%M")
        date_str = local_start.strftime("%Y-%m-%d")

        message = f"⚡ **Urgent Event Reminder**\n\n"
        message += f"📅 **{event.title}**\n"
        message += f"⏰ Starting in {time_remaining} at {time_str}\n"
        message += f"📅 {date_str}\n"

        if event.location:
            message += f"📍 {event.location}\n"

        if event.description:
            desc = event.description[:200] + "..." if len(event.description) > 200 else event.description
            message += f"📝 {desc}\n"

        message += f"\n🚨 This event is coming up soon!"

        await bot.send_message(
            chat_id=telegram_user_id,
            text=message,
            parse_mode='Markdown'
        )

    except TelegramError as e:
        print(f"Failed to send immediate reminder to user {telegram_user_id}: {e}")
    except Exception as e:
        print(f"Unexpected error sending immediate reminder: {e}")


async def check_boot_time_reminders():
    """
    Check for events that need immediate reminders when bot starts up
    Call this when the bot starts
    """
    upcoming_events = await _get_upcoming_events()
    for event in upcoming_events:
        await send_immediate_reminder_if_needed(event)


# Add this function to your views_events.py create_event function
def trigger_immediate_reminder(event: UserEvent):
    """
    Sync wrapper to trigger immediate reminder check
    Call this after creating an event
    """
    import threading

    def run_async_reminder():
        try:
            # Create a new event loop for this thread
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(send_immediate_reminder_if_needed(event))
        except Exception as e:
            print(f"Error sending immediate reminder: {e}")
        finally:
            loop.close()

    # Run in a separate thread to avoid blocking the request
    thread = threading.Thread(target=run_async_reminder)
    thread.daemon = True
    thread.start()