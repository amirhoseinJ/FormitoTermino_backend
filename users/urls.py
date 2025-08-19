from django.urls import path

from . import views_events
from .views import RegisterUserAPI, EmailLoginAPIView, GoogleAuthCodeAPIView, UserProfileAPIView, \
    UserDocumentListCreateView, UserDocumentDetailView, ChatAPIView, FormChatSessionView, FormChatMessageView, \
    ConfirmSessionView, UserDocumentFromLinkView, create_telegram_link, telegram_connection_status, telegram_disconnect, \
    AiBookingChatAPIView, VoiceTranscribeView
from .views_events import list_events
from .views_google import google_status, google_start, google_callback, google_disconnect
from .views_events import create_event
from .views_google_sync import google_sync_now

urlpatterns = [
    path("register/", RegisterUserAPI.as_view(), name="register"),
    path("login/", EmailLoginAPIView.as_view(), name="login"),
    path('google-auth-code/', GoogleAuthCodeAPIView.as_view(), name='google_auth_code'),
    path('profile/', UserProfileAPIView.as_view(), name='user-profile'),
    path("documents/", UserDocumentListCreateView.as_view(), name="user-document-list-create"),
    path("documents/<uuid:documentId>/", UserDocumentDetailView.as_view(), name="user-document-detail"),
    path("chat/", ChatAPIView.as_view(), name="chat"),
    path("form-chat/sessions", FormChatSessionView.as_view(), name="formchat_start"),
    path("form-chat/sessions/<uuid:session_id>/message", FormChatMessageView.as_view(), name="formchat_message"),
    path("form-chat/sessions/<uuid:session_id>/confirm", ConfirmSessionView.as_view(), name="confirm_session"),
    path("documents/from-link/", UserDocumentFromLinkView.as_view()),
    path("telegram/create-link/", create_telegram_link, name="create-telegram-link"),
    path("telegram/status/", telegram_connection_status, name="telegram-status"),
    path("telegram/disconnect/", telegram_disconnect, name="telegram-disconnect"),
    path("google/status/", google_status, name="google-status"),
    path("google/start/", google_start, name="google-start"),
    path("google/callback/", google_callback, name="google-callback"),
    path("google/disconnect/", google_disconnect, name="google-disconnect"),
    path("events/", create_event),  # POST
    path("events/list/", list_events, name="events-list"),  # GET
    path("google/sync/", google_sync_now),
    path("events/<int:event_id>/", views_events.event_detail),  # PATCH (and also DELETE if you add it)
    path("ai-booking/chat/", AiBookingChatAPIView.as_view(), name="ai_booking_chat"),
    path("events/<int:event_id>/sync-google/", views_events.sync_google_event, name="sync-google-event"),
    path("voice/", VoiceTranscribeView.as_view(), name="ai_booking_voice"),
]