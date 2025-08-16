# users/google_pull.py
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, date, time, timedelta
from typing import Iterable, Optional, Tuple
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone as dj_tz
from zoneinfo import ZoneInfo
import logging
from users.models import UserEvent
from users.utils import get_user_timezone
from users.google_utils import get_google_calendar_service_for_user

logger = logging.getLogger(__name__)
User = get_user_model()


@dataclass
class SyncWindow:
    lookback_days: int = 30
    lookahead_days: int = 60


def _to_local_aware(dt: datetime, tz_name: str) -> datetime:
    """
    Ensure `dt` is aware and converted to the given time zone.
    If naive, treat it as UTC (Google RFC3339 usually has an offset).
    """
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo("UTC"))
    return dt.astimezone(ZoneInfo(tz_name))


def _parse_google_start_end(item: dict, tz_name: str) -> Tuple[datetime, datetime]:
    """
    Handle both timed and all-day events.

    - Timed events: Google provides RFC3339 with offset; we convert to user's TZ.
    - All-day events: Google uses 'date' and 'end.date' is exclusive; we map to
      [start@00:00, end@00:00) in user's TZ (end = start + 1 day when missing).
    """
    tz = ZoneInfo(tz_name)
    start = item.get("start", {}) or {}
    end = item.get("end", {}) or {}

    if "dateTime" in start:  # timed
        # Replace trailing Z with +00:00 so fromisoformat works cleanly.
        s = start["dateTime"].replace("Z", "+00:00")
        e = (end.get("dateTime") or s).replace("Z", "+00:00")
        sdt = datetime.fromisoformat(s)
        edt = datetime.fromisoformat(e)
        return _to_local_aware(sdt, tz_name), _to_local_aware(edt, tz_name)

    # all-day
    sd = date.fromisoformat(start["date"])  # required for all-day
    start_local = datetime.combine(sd, time(0, 0)).replace(tzinfo=tz)

    if "date" in end:
        ed = date.fromisoformat(end["date"])  # exclusive
        end_local = datetime.combine(ed, time(0, 0)).replace(tzinfo=tz)
    else:
        end_local = start_local + timedelta(days=1)

    return start_local, end_local


def _upsert_local_event_from_google(user: User, item: dict, tz_name: str) -> None:
    """Create or update a UserEvent based on a Google Calendar item (status != cancelled)."""
    gid = item.get("id")
    title = item.get("summary") or "(No title)"
    location = item.get("location") or ""
    description = item.get("description") or ""

    start_local, end_local = _parse_google_start_end(item, tz_name)

    try:
        evt = UserEvent.objects.get(user=user, google_event_id=gid)
        changed = False

        if evt.title != title:
            evt.title = title; changed = True
        if evt.location != location:
            evt.location = location; changed = True
        if evt.description != description:
            evt.description = description; changed = True
        if evt.start != start_local or evt.end != end_local:
            evt.start = start_local
            evt.end = end_local
            changed = True
            # If your model has reminder flag, reset it when time changes
            if hasattr(evt, "reminder_1h_sent"):
                setattr(evt, "reminder_1h_sent", False)

        if evt.source != "google-sync":
            evt.source = "google-sync"; changed = True

        if changed:
            evt.save()
    except UserEvent.DoesNotExist:
        UserEvent.objects.create(
            user=user,
            title=title,
            start=start_local,
            end=end_local,
            location=location,
            description=description,
            source="google-sync",
            google_event_id=gid,
        )


def sync_user_from_google(user: User, window: SyncWindow = SyncWindow()) -> dict:
    """
    One-way sync from Google → local for a single user.
    Uses a time window (lookback/lookahead); can be swapped to syncToken storage later.
    Returns stats: {"created": int, "updated": int, "deleted": int, "scanned": int}
    """
    svc = get_google_calendar_service_for_user(user)
    if svc is None:
        return {"created": 0, "updated": 0, "deleted": 0, "scanned": 0, "skipped": "not_connected"}

    tz_name = get_user_timezone(user) or "UTC"

    # Build window in UTC; Google expects RFC3339
    now = dj_tz.now()
    time_min = (now - timedelta(days=window.lookback_days)).astimezone(ZoneInfo("UTC")).isoformat()
    time_max = (now + timedelta(days=window.lookahead_days)).astimezone(ZoneInfo("UTC")).isoformat()

    stats = {"created": 0, "updated": 0, "deleted": 0, "scanned": 0}

    # We request single expanded instances & also showDeleted to handle cancellations.
    kwargs = dict(
        calendarId="primary",
        singleEvents=True,
        showDeleted=True,
        orderBy="startTime",
        timeMin=time_min,
        timeMax=time_max,
        maxResults=2500,
    )

    page_token: Optional[str] = None
    while True:
        if page_token:
            kwargs["pageToken"] = page_token
        resp = svc.events().list(**kwargs).execute()
        items = resp.get("items", [])
        stats["scanned"] += len(items)

        with transaction.atomic():
            for item in items:
                status = item.get("status")
                gid = item.get("id")
                if status == "cancelled":
                    # Delete locally if present
                    deleted, _ = UserEvent.objects.filter(user=user, google_event_id=gid).delete()
                    stats["deleted"] += int(bool(deleted))
                    continue

                # Upsert
                before = UserEvent.objects.filter(user=user, google_event_id=item["id"]).values_list("id", flat=True).first()
                _upsert_local_event_from_google(user, item, tz_name)
                after = UserEvent.objects.filter(user=user, google_event_id=item["id"]).values_list("id", flat=True).first()
                if before and after:
                    stats["updated"] += 1
                elif after and not before:
                    stats["created"] += 1

        page_token = resp.get("nextPageToken")
        if not page_token:
            break

    return stats
