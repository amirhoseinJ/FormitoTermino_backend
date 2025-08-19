# models.py

from django.db import models
from django.contrib.auth.models import User

class Profile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    phone = models.CharField(max_length=32, blank=True)
    date_of_birth = models.CharField(max_length=32, blank=True, null=True)
    address = models.CharField(max_length=128, blank=True, null=True)
    occupation = models.CharField(max_length=128, blank=True)
    emergency_contact_name = models.CharField(max_length=128, blank=True)
    emergency_contact_relationship = models.CharField(max_length=64, blank=True)
    emergency_contact_phone = models.CharField(max_length=32, blank=True)
    language = models.CharField(max_length=32, blank=True)
    timezone = models.CharField(max_length=32, blank=True, default='UTC')
    dark_mode = models.BooleanField(default=False)
    profile_image_base64 = models.TextField(blank=True, null=True)
    extra_fields = models.JSONField(default=dict, blank=True)  # {"Nationality": "IR", "Passport No": "..."}

    def __str__(self):
        return f"Profile for {self.user.username}"



# docs

from django.db.models.signals import post_save
from django.dispatch import receiver

@receiver(post_save, sender=User)
def create_user_profile(sender, instance, created, **kwargs):
    if created:
        Profile.objects.create(user=instance)

from django.db import models
from django.contrib.auth.models import User
import uuid

class UserDocument(models.Model):
    public_id = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)  # NEW
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="documents")
    file = models.FileField(upload_to="documents/", null=True, blank=True)
    tag = models.CharField(max_length=32, default="uploaded")
    uploaded_at = models.DateTimeField(auto_now_add=True)
    name = models.CharField(max_length=255, blank=True)
    def __str__(self):
        return f"{self.user.username} - {self.name or self.file.name}"

# chat session (form-chat)

import uuid
from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone

class FormChatSession(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="form_chat_sessions")
    description = models.TextField()
    schema = models.JSONField(default=dict)               # {"fullName":"", ...}
    order = models.JSONField(default=list, blank=True)    # ["fullName", "dateOfBirth", ...]
    cursor = models.IntegerField(default=0)
    done = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    def next_key(self):
        if self.done:
            return None
        keys = self.order or list(self.schema.keys())
        while self.cursor < len(keys) and (self.schema.get(keys[self.cursor], "") or "") != "":
            self.cursor += 1
        if self.cursor >= len(keys):
            self.done = True
            self.save(update_fields=["cursor", "done", "updated_at"])
            return None
        return keys[self.cursor]


# Telegram

# app/models.py
from django.conf import settings
from django.db import models
from django.utils import timezone
from datetime import timedelta

class TelegramLink(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    code = models.CharField(max_length=64, unique=True)
    telegram_user_id = models.BigIntegerField(null=True, blank=True, unique=True)
    is_verified = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def is_expired(self):
        from django.conf import settings as dj_settings
        expiry = self.created_at + timedelta(minutes=getattr(dj_settings, "TELEGRAM_LINK_EXPIRY_MINUTES", 15))
        return timezone.now() > expiry

# google calendar

from django.conf import settings
from django.db import models

class GoogleCalendarToken(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    access_token = models.TextField()
    refresh_token = models.TextField(blank=True, null=True)
    token_uri = models.CharField(max_length=255, default="https://oauth2.googleapis.com/token")
    client_id = models.CharField(max_length=255)
    client_secret = models.CharField(max_length=255)
    scopes = models.TextField()  # space-joined
    expiry = models.DateTimeField(null=True, blank=True)

    def is_connected(self) -> bool:
        return bool(self.access_token)

class GoogleSyncState(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    calendar_id = models.CharField(max_length=255, default="primary")
    sync_token = models.TextField(blank=True, null=True)   # for incremental sync
    last_sync = models.DateTimeField(blank=True, null=True)

# Local calendar

# users/models.py
from django.conf import settings
from django.db import models

class UserEvent(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="events")
    title = models.CharField(max_length=255)
    start = models.DateTimeField()
    end = models.DateTimeField()
    location = models.CharField(max_length=255, blank=True)
    description = models.TextField(blank=True)
    source = models.CharField(max_length=32, default="manual")  # manual | ai-booked | google-sync
    google_event_id = models.CharField(max_length=128, blank=True)  # store Google id if created
    created_at = models.DateTimeField(auto_now_add=True)

# Reminders
    reminder_1h_sent = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.title} ({self.start.isoformat()})"