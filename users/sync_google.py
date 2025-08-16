# users/sync_google.py
from datetime import datetime, timedelta, timezone
from django.utils import timezone as dj_tz
from users.google_utils import get_google_calendar_service_for_user
from users.models import UserEvent, GoogleSyncState

def _iso(dt):  # RFC3339 with Z
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()

def sync_google_to_local(user, calendar_id="primary", days_back=90, days_forward=365):
    """
    Pull changes from Google Calendar into local DB. Returns (imported, updated, deleted, next_sync_token)
    """
    svc = get_google_calendar_service_for_user(user)
    if svc is None:
        return (0, 0, 0, None)

    state, _ = GoogleSyncState.objects.get_or_create(user=user, defaults={"calendar_id": calendar_id})

    imported = updated = deleted = 0
    page_token = None

    events_api = svc.events()

    if state.sync_token:
        # Incremental sync
        kwargs = dict(calendarId=calendar_id, syncToken=state.sync_token, maxResults=2500, showDeleted=True)
    else:
        # First full window sync
        now = dj_tz.now()
        time_min = now - timedelta(days=days_back)
        time_max = now + timedelta(days=days_forward)
        kwargs = dict(
            calendarId=calendar_id,
            timeMin=_iso(time_min),
            timeMax=_iso(time_max),
            singleEvents=True,
            orderBy="startTime",
            maxResults=2500,
            showDeleted=True
        )

    while True:
        resp = events_api.list(pageToken=page_token, **kwargs).execute()
        items = resp.get("items", [])

        for it in items:
            gid = it.get("id")
            status = it.get("status")  # "confirmed" | "cancelled"
            if status == "cancelled":
                # mark local as deleted (or delete)
                qs = UserEvent.objects.filter(user=user, google_event_id=gid)
                deleted += qs.delete()[0]
                continue

            # Only handle timed events (ignore all-day for now)
            start = it.get("start", {})
            end   = it.get("end", {})
            if "dateTime" not in start or "dateTime" not in end:
                continue

            title = it.get("summary") or "(No title)"
            loc = it.get("location") or ""
            desc = it.get("description") or ""
            start_dt = start.get("dateTime")
            end_dt   = end.get("dateTime")

            # Upsert by google_event_id
            obj, created = UserEvent.objects.update_or_create(
                user=user,
                google_event_id=gid,
                defaults=dict(
                    title=title,
                    location=loc,
                    description=desc,
                    start=start_dt,
                    end=end_dt,
                    source="google-sync",
                ),
            )
            if created:
                imported += 1
            else:
                updated += 1

        page_token = resp.get("nextPageToken")
        if page_token:
            continue

        new_sync_token = resp.get("nextSyncToken")
        if new_sync_token:
            state.sync_token = new_sync_token
            state.last_sync = dj_tz.now()
            state.save(update_fields=["sync_token", "last_sync"])
        break

    return (imported, updated, deleted, state.sync_token)
