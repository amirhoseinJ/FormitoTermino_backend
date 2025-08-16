# users/google_utils.py
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from google.auth.transport.requests import Request
from users.models import GoogleCalendarToken

def get_google_calendar_service_for_user(user):
    try:
        tok = GoogleCalendarToken.objects.get(user=user)
    except GoogleCalendarToken.DoesNotExist:
        return None

    scopes = tok.scopes.split() if isinstance(tok.scopes, str) else tok.scopes
    creds = Credentials(
        token=tok.access_token,
        refresh_token=tok.refresh_token,
        token_uri=tok.token_uri,
        client_id=tok.client_id,
        client_secret=tok.client_secret,
        scopes=scopes,
    )
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        tok.access_token = creds.token
        try:
            tok.expiry = creds.expiry or tok.expiry
        except Exception:
            pass
        tok.save(update_fields=["access_token", "expiry"])

    return build("calendar", "v3", credentials=creds)
