import datetime
import logging
import requests
from urllib.parse import urlencode
from django.conf import settings
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.core.signing import TimestampSigner, BadSignature, SignatureExpired
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.response import Response
from rest_framework import status as drf_status
from users.models import GoogleCalendarToken

log = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"

def _require_settings():
    missing = []
    for key in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_CAL_REDIRECT_URI", "GOOGLE_OAUTH_SCOPES"):
        if getattr(settings, key, None) in (None, "", []):
            missing.append(key)
    if missing:
        # Helpful 500 so you see exactly what's wrong in dev
        raise RuntimeError(f"Missing settings: {', '.join(missing)}")

def _scopes_str():
    return " ".join(settings.GOOGLE_OAUTH_SCOPES)

def _sign_user_id(user_pk: str) -> str:
    signer = TimestampSigner(salt="google-oauth")
    return signer.sign(user_pk)

def _unsign_user_id(state: str, max_age=600) -> str:
    signer = TimestampSigner(salt="google-oauth")
    raw = signer.unsign(state, max_age=max_age)
    return str(raw)

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def google_status(request):
    connected = GoogleCalendarToken.objects.filter(user=request.user).exists()
    log.info("google_status user=%s connected=%s", request.user.pk, connected)
    return Response({"connected": connected})

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def google_start(request):
    _require_settings()
    user_pk = str(request.user.pk)
    state = _sign_user_id(user_pk)
    params = {
        "client_id": settings.GOOGLE_CLIENT_ID,
        "redirect_uri": settings.GOOGLE_CAL_REDIRECT_URI,
        "response_type": "code",
        "scope": _scopes_str(),
        "access_type": "offline",
        "include_granted_scopes": "true",
        "prompt": "consent",
        "state": state,
    }
    auth_url = f"{AUTH_URL}?{urlencode(params)}"
    log.info("google_start user=%s state=%s redirect_uri=%s", user_pk, state, settings.GOOGLE_CAL_REDIRECT_URI)
    return Response({"auth_url": auth_url})

@api_view(["GET"])
@permission_classes([AllowAny])
def google_callback(request):
    _require_settings()
    code = request.GET.get("code")
    state = request.GET.get("state")
    error = request.GET.get("error")
    log.info("google_callback hit with code=%s error=%s state_present=%s", bool(code), error, bool(state))

    if error:
        log.error("google_callback error: %s", error)
        return Response({"error": error}, status=drf_status.HTTP_400_BAD_REQUEST)
    if not code or not state:
        log.error("google_callback missing params: code=%s state=%s", code, state)
        return Response({"error": "Missing code/state"}, status=drf_status.HTTP_400_BAD_REQUEST)

    try:
        user_pk = _unsign_user_id(state, max_age=600)
        log.info("google_callback state ok for user_pk=%s", user_pk)
    except SignatureExpired:
        log.error("google_callback state expired")
        return Response({"error": "State expired"}, status=drf_status.HTTP_400_BAD_REQUEST)
    except BadSignature:
        log.error("google_callback invalid state")
        return Response({"error": "Invalid state"}, status=drf_status.HTTP_400_BAD_REQUEST)

    User = get_user_model()
    try:
        user = User.objects.get(pk=user_pk)
        log.info("google_callback user resolved: %s", user.pk)
    except User.DoesNotExist:
        log.error("google_callback user not found: %s", user_pk)
        return Response({"error": "User not found"}, status=drf_status.HTTP_400_BAD_REQUEST)

    # Exchange code → tokens
    data = {
        "code": code,
        "client_id": settings.GOOGLE_CLIENT_ID,
        "client_secret": settings.GOOGLE_CLIENT_SECRET,
        "redirect_uri": settings.GOOGLE_CAL_REDIRECT_URI,
        "grant_type": "authorization_code",
    }
    try:
        r = requests.post(TOKEN_URL, data=data, timeout=15)
    except requests.RequestException as e:
        log.exception("google_callback token exchange network error")
        return Response({"error": "Token exchange failed", "detail": str(e)}, status=drf_status.HTTP_400_BAD_REQUEST)

    if r.status_code != 200:
        log.error("google_callback token exchange failed: %s %s", r.status_code, r.text[:500])
        return Response({"error": "Token exchange failed", "detail": r.text}, status=drf_status.HTTP_400_BAD_REQUEST)

    tok = r.json()
    log.info("google_callback token exchange ok: has_refresh=%s expires_in=%s",
             bool(tok.get("refresh_token")), tok.get("expires_in"))

    expires_in = tok.get("expires_in")
    expiry = timezone.now() + datetime.timedelta(seconds=expires_in) if expires_in else None

    obj, created = GoogleCalendarToken.objects.update_or_create(
        user=user,
        defaults=dict(
            access_token=tok.get("access_token"),
            refresh_token=tok.get("refresh_token"),
            token_uri=TOKEN_URL,
            client_id=settings.GOOGLE_CLIENT_ID,
            client_secret=settings.GOOGLE_CLIENT_SECRET,
            scopes=_scopes_str(),
            expiry=expiry,
        ),
    )
    log.info("google_callback token saved user=%s created=%s", user.pk, created)

    html = """
    <html><body>
      <script>
        if (window.opener) {
          try { window.opener.postMessage({type:"google_calendar_connected"}, "*"); } catch(e) {}
          window.close();
        } else {
          document.write("Google Calendar connected. You can close this tab.");
        }
      </script>
      <p>Google Calendar connected. You can close this tab.</p>
    </body></html>
    """
    return Response(html, content_type="text/html")

@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def google_disconnect(request):
    try:
        g = GoogleCalendarToken.objects.get(user=request.user)
    except GoogleCalendarToken.DoesNotExist:
        log.info("google_disconnect: nothing to do for user=%s", request.user.pk)
        return Response({"disconnected": True})

    token_to_revoke = g.refresh_token or g.access_token
    try:
        requests.post(REVOKE_URL, params={"token": token_to_revoke}, timeout=10)
    except requests.RequestException:
        pass

    g.delete()
    log.info("google_disconnect: removed token for user=%s", request.user.pk)
    return Response({"disconnected": True})
