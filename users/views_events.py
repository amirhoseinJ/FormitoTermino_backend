# users/views_events.py

import zoneinfo
from users.models import UserEvent
from users.serializers import CreateEventSerializer
from users.google_utils import get_google_calendar_service_for_user
import pytz
from django.utils.dateparse import parse_datetime
from users.models import UserEvent
from users.serializers import UserEventOutSerializer
from datetime import datetime, timedelta
import logging
from django.utils import timezone as dj_tz
from django.db import transaction
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from users.utils import get_user_timezone
from users.models import UserEvent
from users.serializers import UpdateEventSerializer   # from earlier message
from users.google_utils import get_google_calendar_service_for_user
from users.utils import get_user_timezone
from rest_framework import status as drf_status
from zoneinfo import ZoneInfo




@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_event(request):
    """
    Create an event in local DB and, if Google is connected, also insert into Google Calendar.
    """
    ser = CreateEventSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    data = ser.validated_data
    tz = get_user_timezone(request.user) #e.g Asia/Tehran

    # 1) Create local event



    evt = UserEvent.objects.create(
        user=request.user,
        title=data["title"],
        start=data["start_iso"].replace(tzinfo=zoneinfo.ZoneInfo(tz)).isoformat(),
        end=data["end_iso"].replace(tzinfo=zoneinfo.ZoneInfo(tz)).isoformat(),
        location=data.get("location", ""),
        description=data.get("description", ""),
        source="manual",
    )

    # 2) Try Google insert (optional)
    google_id = None
    svc = get_google_calendar_service_for_user(request.user)
    if svc is not None:
        try:
            g_body = {
                "summary": evt.title,
                "location": evt.location or None,
                "description": evt.description or None,
                "start": {"dateTime": datetime.fromisoformat(evt.start.isoformat()).replace(tzinfo=zoneinfo.ZoneInfo(tz)).isoformat(), "timeZone": tz},
                "end": {"dateTime": datetime.fromisoformat(evt.end.isoformat()).replace(tzinfo=zoneinfo.ZoneInfo(tz)).isoformat(), "timeZone": tz},
            }


            g_res = svc.events().insert(calendarId="primary", body=g_body).execute()
            google_id = g_res.get("id")
            evt.google_event_id = google_id
            evt.source = "google-sync"  # show blue dot in your UI
            evt.save(update_fields=["google_event_id", "source"])
        except Exception as e:
            # Log and continue; local event already created
            logging.getLogger(__name__).exception("Google insert failed")



    return Response(
        {
            "id": evt.id,
            "title": evt.title,
            "date": datetime.fromisoformat(evt.start).date().isoformat(),
            "time": datetime.fromisoformat(evt.start).strftime("%H:%M"),
            "location": evt.location,
            "description": evt.description,
            "type": evt.source,  # "manual" or "google-sync"
            "google_event_id": google_id,
        },
        status=drf_status.HTTP_201_CREATED,
    )


def _parse_dt(value: str):
    # Accept ISO strings with or without 'Z'
    if not value:
        return None
    dt = parse_datetime(value)
    return dt

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def list_events(request):
    """
    GET /api/users/events/?from=2025-08-01T00:00:00Z&to=2025-08-31T23:59:59Z
    Returns user's events. If no range is passed, returns all (you can cap it if needed).
    """
    qs = UserEvent.objects.filter(user=request.user).order_by("start")
    dt_from = _parse_dt(request.GET.get("from"))
    dt_to   = _parse_dt(request.GET.get("to"))
    tz = get_user_timezone(request.user) #e.g Asia/Tehran

    if dt_from:
        qs = qs.filter(start__gte=dt_from)
    if dt_to:
        qs = qs.filter(start__lte=dt_to)

    data = UserEventOutSerializer(qs, many=True).data
    # Optional: also include convenience date/time fields
    out = []
    for r in data:
        start = r["start"]  # ISO string from DRF
        # cut out date/time for your UI (HH:MM 24h)
        dt_start = datetime.fromisoformat(start.replace("Z",""))
        dt_end = datetime.fromisoformat(r["end"].replace("Z",""))
        out.append({
            "id": r["id"],
            "title": r["title"],
            "date": pytz.timezone("UTC").localize(dt_start).astimezone(pytz.timezone(tz)).date().isoformat(),
            "time": pytz.timezone("UTC").localize(dt_start).astimezone(pytz.timezone(tz)).strftime("%H:%M"),
            "location": r["location"],
            "description": r["description"],
            "type": r["source"],                 # "manual" | "ai-booked" | "google-sync"
            "google_event_id": r["google_event_id"],
            "start_iso": pytz.timezone("UTC").localize(dt_start).astimezone(pytz.timezone(tz)).isoformat(),
            "end_iso": pytz.timezone("UTC").localize(dt_end).astimezone(pytz.timezone(tz)).isoformat(),
        })


    return Response(out)




def _combine_date_time(date_obj, time_obj, minutes=60, tz_name: str | None = None):
    """Return (start_dt, end_dt) as aware datetimes in current timezone."""
    tz = ZoneInfo(tz_name) if tz_name else dj_tz.get_current_timezone()
    start_naive = datetime.combine(date_obj, time_obj.replace(tzinfo=None) if hasattr(time_obj, "tzinfo") else time_obj)
    start = start_naive.replace(tzinfo=tz)
    end = start + timedelta(minutes=minutes or 60)
    return start, end


@api_view(["PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def event_detail(request, event_id: int):
    """PATCH/DELETE in one endpoint. Do NOT call other @api_view funcs from here."""
    # Fetch event
    try:
        evt = UserEvent.objects.get(id=event_id, user=request.user)
    except UserEvent.DoesNotExist:
        return Response({"error": "Event not found"}, status=drf_status.HTTP_404_NOT_FOUND)

    # DELETE branch
    if request.method == "DELETE":
        if evt.google_event_id:
            svc = get_google_calendar_service_for_user(request.user)
            if svc is not None:
                try:
                    svc.events().delete(calendarId="primary", eventId=evt.google_event_id).execute()
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Failed to delete Google event %s for user %s",
                        evt.google_event_id, request.user.id
                    )
        evt.delete()
        return Response({"deleted": True})

    # PATCH branch
    ser = UpdateEventSerializer(data=request.data, partial=True)
    ser.is_valid(raise_exception=True)
    data = ser.validated_data

    changed_fields = set()
    new_start = None
    new_end = None
    tz = get_user_timezone(request.user) #e.g Asia/Tehran

    # compute new start/end if provided
    if "start_iso" in data or "end_iso" in data:
        duration = (evt.end - evt.start).total_seconds() / 60.0
        if "start_iso" in data and "end_iso" in data:
            new_start = data["start_iso"]
            new_end = data["end_iso"]
        elif "start_iso" in data:
            new_start = data["start_iso"]
            new_end = new_start + timedelta(minutes=duration or 60)
        elif "end_iso" in data:
            new_end = data["end_iso"]
            new_start = new_end - timedelta(minutes=duration or 60)
        changed_fields.update(["start", "end"])
    elif "date" in data or "time" in data:
        minutes = data.get("minutes") or int((evt.end - evt.start).total_seconds() / 60.0) or 60
        date_obj = data.get("date") or evt.start.date()
        time_obj = data.get("time") or evt.start.timetz()
        time_obj = getattr(time_obj, "replace")(tzinfo=None) if hasattr(time_obj, "tzinfo") else time_obj
        user_tz = get_user_timezone(request.user)  # <-- NEW
        new_start, new_end = _combine_date_time(date_obj, time_obj, minutes, tz_name=user_tz)
        changed_fields.update(["start", "end"])

    if "title" in data and data["title"] != evt.title:
        evt.title = data["title"]; changed_fields.add("title")
    if "location" in data and data["location"] != evt.location:
        evt.location = data["location"]; changed_fields.add("location")
    if "description" in data and data["description"] != evt.description:
        evt.description = data["description"]; changed_fields.add("description")

    if new_start is not None and new_end is not None:
        evt.start = new_start
        evt.end = new_end





    if "start" in changed_fields or "end" in changed_fields:
        # If time changed, allow a new 1h reminder for the new time
        evt.reminder_1h_sent = False




    with transaction.atomic():
        evt.save()

    # Patch Google if linked
    if evt.google_event_id:
        svc = get_google_calendar_service_for_user(request.user)
        if svc is not None:
            try:
                body = {}
                # tz = data.get("timezone") or "UTC"
                tz = get_user_timezone(request.user)
                if "title" in changed_fields:
                    body["summary"] = evt.title
                if "location" in changed_fields:
                    body["location"] = evt.location or None
                if "description" in changed_fields:
                    body["description"] = evt.description or None
                if "start" in changed_fields or "end" in changed_fields:
                    body["start"] = {"dateTime": datetime.fromisoformat(evt.start.isoformat()).replace(tzinfo=zoneinfo.ZoneInfo(tz)).isoformat(), "timeZone": tz}
                    body["end"]   = {"dateTime": datetime.fromisoformat(evt.end.isoformat()).replace(tzinfo=zoneinfo.ZoneInfo(tz)).isoformat(),   "timeZone": tz}
                if body:
                    svc.events().patch(calendarId="primary", eventId=evt.google_event_id, body=body).execute()
            except Exception:
                logging.getLogger(__name__).exception("Google patch failed for event %s", evt.id)

    return Response({
        "id": evt.id,
        "title": evt.title,
        "date": evt.start.date().isoformat(),
        "time": evt.start.strftime("%H:%M"),
        "location": evt.location,
        "description": evt.description,
        "type": "google-sync" if evt.google_event_id else evt.source,
        "google_event_id": evt.google_event_id or None,
    })


######## sync local to google

logger = logging.getLogger(__name__)

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def sync_google_event(request, event_id: int):
    """
    POST /api/users/events/<event_id>/sync-google/
    Create (or update if already linked) a Google Calendar event for the given local event.
    """
    # 1) Load event
    try:
        evt = UserEvent.objects.get(id=event_id, user=request.user)
    except UserEvent.DoesNotExist:
        return Response({"error": "Event not found"}, status=drf_status.HTTP_404_NOT_FOUND)

    # 2) Ensure Google is connected
    svc = get_google_calendar_service_for_user(request.user)
    if svc is None:
        return Response(
            {"error": "Google Calendar is not connected."},
            status=drf_status.HTTP_400_BAD_REQUEST,
        )

    # 3) Build Google body with user's timezone
    tz_name = get_user_timezone(request.user) or "UTC"
    tz = ZoneInfo(tz_name)

    # evt.start / evt.end should be aware; if not, treat as UTC then convert
    start_aware = evt.start if evt.start.tzinfo else evt.start.replace(tzinfo=ZoneInfo("UTC"))
    end_aware   = evt.end   if evt.end.tzinfo   else evt.end.replace(tzinfo=ZoneInfo("UTC"))

    start_local = start_aware.astimezone(tz)
    end_local   = end_aware.astimezone(tz)

    g_body = {
        "summary": evt.title,
        "location": evt.location or None,
        "description": evt.description or None,
        "start": {"dateTime": start_local.isoformat(), "timeZone": tz_name},
        "end":   {"dateTime": end_local.isoformat(),   "timeZone": tz_name},
    }

    # 4) Insert or patch in Google
    try:
        if evt.google_event_id:
            # Already linked -> update it
            svc.events().patch(calendarId="primary", eventId=evt.google_event_id, body=g_body).execute()
            google_id = evt.google_event_id
        else:
            # Not linked -> create new
            g_res = svc.events().insert(calendarId="primary", body=g_body).execute()
            google_id = g_res.get("id")
            evt.google_event_id = google_id
            evt.source = "google-sync"

        evt.save(update_fields=["google_event_id", "source"])
    except Exception as e:
        logger.exception("Failed to sync event %s to Google for user %s", evt.id, request.user.id)
        return Response(
            {"error": "Failed to sync to Google", "detail": str(e)},
            status=drf_status.HTTP_502_BAD_GATEWAY,
        )

    # 5) Return in your established shape (localized date/time)
    date_str = start_local.date().toordinal() and start_local.date().isoformat()  # keep style with other endpoints
    time_str = start_local.strftime("%H:%M")

    return Response(
        {
            "id": evt.id,
            "title": evt.title,
            "date": date_str,
            "time": time_str,
            "location": evt.location,
            "description": evt.description,
            "type": "google-sync",
            "google_event_id": google_id,
            "start_iso": start_local.isoformat(),
            "end_iso": end_local.isoformat(),
        },
        status=drf_status.HTTP_200_OK,
    )


