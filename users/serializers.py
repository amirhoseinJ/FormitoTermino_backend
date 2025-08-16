# serializers.py

from django.contrib.auth.models import User
from rest_framework import serializers
from rest_framework.exceptions import APIException

class EmailAlreadyExists(APIException):
    status_code = 409
    default_detail = "A user with that email already exists."
    default_code = "email_exists"

class RegisterSerializer(serializers.ModelSerializer):
    fullName = serializers.CharField(write_only=True)
    email = serializers.EmailField(write_only=True)
    password = serializers.CharField(write_only=True, min_length=8)
    confirmPassword = serializers.CharField(write_only=True)

    class Meta:
        model = User
        fields = ["fullName", "email", "password", "confirmPassword"]

    def validate_email(self, value):
        if User.objects.filter(email=value).exists():
            # this will return a 429 response
            raise EmailAlreadyExists()
        return value

    def validate(self, attrs):
        if attrs["password"] != attrs["confirmPassword"]:
            raise serializers.ValidationError({
                "confirmPassword": "Passwords do not match."
            })
        return attrs

    def create(self, validated_data):
        full_name = validated_data.pop("fullName")
        validated_data.pop("confirmPassword")
        email = validated_data.pop("email")
        password = validated_data.pop("password")

        parts = full_name.strip().split()
        first_name = parts[0]
        last_name = " ".join(parts[1:]) if len(parts) > 1 else ""

        user = User(
            username=email,
            email=email,
            first_name=first_name,
            last_name=last_name,
        )
        user.set_password(password)
        user.save()
        return user


# Profile

from rest_framework import serializers
from django.contrib.auth.models import User

class UserProfileSerializer(serializers.ModelSerializer):
    fullName = serializers.CharField(source='get_full_name', required=False)
    phone = serializers.CharField(source='profile.phone', allow_blank=True, required=False)
    dateOfBirth = serializers.CharField(source='profile.date_of_birth', allow_blank=True, required=False)
    address = serializers.CharField(source='profile.address', allow_blank=True, required=False)
    occupation = serializers.CharField(source='profile.occupation', allow_blank=True, required=False)
    emergencyContactName = serializers.CharField(source='profile.emergency_contact_name', allow_blank=True, required=False)
    emergencyContactRelationship = serializers.CharField(source='profile.emergency_contact_relationship', allow_blank=True, required=False)
    emergencyContactPhone = serializers.CharField(source='profile.emergency_contact_phone', allow_blank=True, required=False)
    language = serializers.CharField(source='profile.language', allow_blank=True, required=False)
    timezone = serializers.CharField(source='profile.timezone', allow_blank=True, required=False)
    dark = serializers.BooleanField(source='profile.dark_mode', required=False)
    profileImage = serializers.CharField(source='profile.profile_image_base64', allow_blank=True, allow_null=True,
                                         required=False)

    class Meta:
        model = User
        fields = [
            'fullName', 'email', 'phone', 'dateOfBirth',
            'address', 'occupation',
            'emergencyContactName', 'emergencyContactRelationship', 'emergencyContactPhone',
            'language', 'timezone', 'dark', 'profileImage'
        ]
        read_only_fields = ('email',)

    def update(self, instance, validated_data):
        # Handle User fields
        full_name = validated_data.pop('get_full_name', None)
        if full_name:
            names = full_name.split(" ")
            instance.first_name = names[0]
            instance.last_name = " ".join(names[1:]) if len(names) > 1 else ""
        # Handle Profile fields
        profile_data = validated_data.pop('profile', {})
        for attr, value in profile_data.items():
            setattr(instance.profile, attr, value)
        instance.profile.save()
        instance.save()
        return instance

    def get_fullName(self, obj):
        return f"{obj.first_name} {obj.last_name}".strip()

    def get_address(self, obj):
        profile = getattr(obj, "profile", None)
        if profile:
            return {
                "address": profile.address or "",
            }
        # fallback to blanks if no profile exists
        return {
            "address": "",
        }

    def get_emergencyContact(self, obj):
        profile = getattr(obj, "profile", None)
        if profile:
            return {
                "name": profile.emergency_contact_name or "",
                "relationship": profile.emergency_contact_relationship or "",
                "phone": profile.emergency_contact_phone or "",
            }
        return {
            "name": "",
            "relationship": "",
            "phone": "",
        }

    def get_preferences(self, obj):
        profile = getattr(obj, "profile", None)
        if profile:
            return {
                "language": profile.language or "",
                "timezone": profile.timezone or "",
                "dark": profile.dark_mode if profile.dark_mode is not None else False,
            }
        return {
            "language": "",
            "timezone": "",
            "dark": False,
        }


# documents

from rest_framework import serializers
from .models import UserDocument
import base64, uuid
from django.core.files.base import ContentFile

class UserDocumentSerializer(serializers.ModelSerializer):
    # allow client to supply a new display name
    documentId = serializers.UUIDField(source="public_id", read_only=True)
    name = serializers.CharField(required=False, allow_blank=True)
    # for image uploads (camera)
    image = serializers.CharField(write_only=True, required=False)
    # for future file uploads (pdf, etc.)
    file = serializers.FileField(write_only=True, required=False)
    tag = serializers.CharField(required=False, default="uploaded")

    class Meta:
        model = UserDocument
        fields = ['documentId', 'name', 'tag', 'uploaded_at', 'file', 'image']
        read_only_fields = ['id', 'uploaded_at']

    def create(self, validated_data):
        user = self.context['request'].user
        tag = validated_data.get("tag", "uploaded")
        # Extract optional display name
        display_name = validated_data.pop("name", "").strip()

        # Handle base64 image
        image_data = validated_data.pop("image", None)
        file_obj = validated_data.pop("file", None)

        if image_data:
            # parse out "data:image/TYPE;base64," header
            parts = image_data.split(';base64,')
            header = parts[0] if len(parts) > 1 else ''
            data_b64 = parts[-1]
            ext = header.split('/')[-1] if '/' in header else 'png'
            img_bytes = base64.b64decode(data_b64)
            filename = f"{uuid.uuid4()}.{ext}"
            file = ContentFile(img_bytes, name=filename)
        elif file_obj:
            file = file_obj
        else:
            raise serializers.ValidationError("No document data provided.")

        # Create the model instance
        doc = UserDocument.objects.create(
            user=user,
            file=file,
            tag=tag,
        )

        # Set the display name: either provided or default to timestamp
        if display_name:
            doc.name = display_name
        else:
            # use ISO timestamp if no name given
            doc.name = doc.uploaded_at.strftime("%Y-%m-%d_%H-%M-%S")
        doc.save()
        return doc

    def update(self, instance, validated_data):
        # Only `name` and `tag` are editable after upload
        name = validated_data.get("name", None)
        tag = validated_data.get("tag", None)
        if name is not None:
            instance.name = name.strip() or instance.name
        if tag is not None:
            instance.tag = tag
        instance.save()
        return instance

    def to_representation(self, instance):
        rep = super().to_representation(instance)
        # include download URL for the file
        request = self.context.get("request")
        if instance.file and request:
            rep['file_url'] = request.build_absolute_uri(instance.file.url)
        # surface the display name
        rep['name'] = instance.name
        # surface the tag and upload date
        rep['tag'] = instance.tag
        rep['uploaded_at'] = instance.uploaded_at
        return rep

# calendar

# users/serializers.py
from rest_framework import serializers

class CreateEventSerializer(serializers.Serializer):
    title = serializers.CharField()
    start_iso = serializers.DateTimeField()  # RFC3339/ISO8601
    end_iso = serializers.DateTimeField()
    location = serializers.CharField(required=False, allow_blank=True)
    description = serializers.CharField(required=False, allow_blank=True)

from rest_framework import serializers
from users.models import UserEvent

class UserEventOutSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserEvent
        fields = ("id", "title", "start", "end", "location", "description", "source", "google_event_id")

from rest_framework import serializers

class UpdateEventSerializer(serializers.Serializer):
    # All fields optional for PATCH
    title = serializers.CharField(required=False)
    location = serializers.CharField(required=False, allow_blank=True)
    description = serializers.CharField(required=False, allow_blank=True)

    # Option A: direct ISO datetimes
    start_iso = serializers.DateTimeField(required=False)
    end_iso = serializers.DateTimeField(required=False)

    # Option B: date + time (+ optional minutes; default 60)
    date = serializers.DateField(required=False)
    time = serializers.TimeField(required=False)
    minutes = serializers.IntegerField(required=False, min_value=1)

    # Optional IANA timezone (used for Google body)
    timezone = serializers.CharField(required=False, allow_blank=True)
