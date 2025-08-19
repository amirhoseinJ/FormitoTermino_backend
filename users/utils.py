# utils.py

from google import genai
from google.genai import types
from google.genai.types import Part
import json
import asyncio
import re
from urllib.parse import urlparse
from django.core.files.base import ContentFile
from django.utils.text import slugify
from pyppeteer import launch
from django.conf import settings

def get_gemini_form_description(image_path: str) -> str:
    client = genai.Client(api_key=settings.GENAI_API_KEY)
    with open(image_path, "rb") as f:
        img_bytes = f.read()
    # try jpg first, fall back to png
    image_part = Part.from_bytes(data=img_bytes, mime_type="image/jpeg")
    try:
        response = client.models.generate_content(
            model="gemini-2.5-flash-lite",
            contents=["in short, what is this form for and about.", image_part],
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=-1)
            ),
        )

        return response.text.strip()
    except Exception as e:
        print("Gemini error:", e)
        return "Could not generate description."







# form-chat utils

# The prompt
GEMINI_ALLOWED = [
    "fullName","email","phone","dateOfBirth","address",
    "occupation","emergencyContactName","emergencyContactRelationship","emergencyContactPhone",
    "language","timezone","dark","profileImage"
]

GEMINI_SCHEMA_IMAGE_PROMPT = f"""
You are reading a scanned PAPER FORM or an image of a form.

TASK:
Return a JSON object whose keys are ONLY the fields that visibly appear as labeled
inputs on this form. Use a subset of this allowed list exactly (case sensitive):
{GEMINI_ALLOWED}

Rules:
- For field names which have a close match to one of the items on the allowed list provided above, use exact field name from that list as key.
- For field names which do NOT have a close match to one of the items on the allowed list provided above, create your own key. The key must be human friendly.
- Include a key ONLY if you can clearly see a matching label on the form.
- If a field is not present on the page, DO NOT include it.
- Values must be empty strings ("").
- Keep the order of the dict keys as they are in the image.
- Return ONLY the JSON object. No comments or extra text.
- if there are multiple fieldnames with same requested data, append numbers to it (e.g. phone_2).
- Remember that if there are two separate fields form first name and last name, generate two keys (and not one fullName).
"""

def get_gemini_schema_from_file(image_path: str) -> dict:
    client = genai.Client(api_key=settings.GENAI_API_KEY)
    with open(image_path, "rb") as f:
        img_bytes = f.read()
    image_part = Part.from_bytes(data=img_bytes, mime_type="image/jpeg")
    try:
        resp = client.models.generate_content(
            model="gemini-2.5-flash-lite",
            contents=[GEMINI_SCHEMA_IMAGE_PROMPT, image_part],
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=0)
            ),
        )
        text = (resp.text or "").strip()
        print(text)
        try:
            data = json.loads(text)
        except Exception:
            m = re.search(r"\{[\s\S]*\}", text)
            data = json.loads(m.group(0)) if m else {}
        # Hard filter to allowed keys only (safety net)
        return {k: "" for k in data.keys()}
    except Exception:
        return {}

# --- Map free-form form field names to your serializer/profile keys.
# Left side = possible keys Gemini might emit. Right side = canonical keys you use.
FIELD_ALIASES = {
    "full name": "fullName",
    "fullname": "fullName",
    "last name": "lastName",
    "lastname": "lastName",
    "date of birth": "dateOfBirth",
    "dateofbirth": "dateOfBirth",
    "dob": "dateOfBirth",
    "phoneee number": "phone",
    "zip": "zipCode",
    "zipcode": "zipCode",
    "postal code": "zipCode",
    "emergency contact name": "emergencyContactName",
    "emergency contact phone": "emergencyContactPhone",
    "emergency contact relationship": "emergencyContactRelationship",
    "dark mode": "dark",
    "profile image": "profileImage",
}

CANONICAL_KEYS = {
    # Canonical set we will accept/save
    "fullName",
    "name",
    "lastName",
    "email",  # read-only
    "phone",
    "dateOfBirth",
    "address",
    "occupation",
    "emergencyContactName",
    "emergencyContactRelationship",
    "emergencyContactPhone",
    "language",
    "timezone",
    "dark",
    "profileImage",
}

def canonicalize_key(k: str) -> str:
    kk = (k or "").strip()
    low = kk.lower()
    if low in FIELD_ALIASES:
        return FIELD_ALIASES[low]
    # Convert "zip code" -> "zipCode", etc.
    parts = re_split_words(kk)
    candidate = parts[0] + "".join(p.capitalize() for p in parts[1:])
    return candidate

def re_split_words(s: str):
    s = s.replace("_", " ")
    s = re.sub(r"[^A-Za-z0-9 ]", " ", s)
    words = [w for w in s.split() if w]
    if not words: return [s]
    return [words[0].lower()] + [w.lower() for w in words[1:]]

def prefill_from_user(user, schema: dict) -> dict:
    """
    Returns a new dict where values are prefilled from the user/profile
    when available.
    Only for keys in CANONICAL_KEYS (others are kept but won’t be saved).
    """
    # gather current values via your serializer’s getters
    prof = getattr(user, "profile", None)
    out = {}
    for k, v in schema.items():
        ck = canonicalize_key(k)
        # print(ck)
        out_key = ck if ck in CANONICAL_KEYS else k  # preserve unknowns
        # fetch from user/profile:
        if ck == "fullName":
            val = f"{user.first_name} {user.last_name}".strip()
        elif prof and ck == "phone":
            val = prof.phone or ""
        elif ck == "name":
            val = f"{user.first_name}".strip()
        elif ck == "lastName":
            val = f"{user.last_name}".strip()
        elif prof and ck == "dateOfBirth":
            val = prof.date_of_birth or ""
        elif prof and ck == "address":
            val = prof.address or ""
        elif prof and ck == "occupation":
            val = prof.occupation or ""
        elif prof and ck == "emergencyContactName":
            val = prof.emergency_contact_name or ""
        elif prof and ck == "emergencyContactRelationship":
            val = prof.emergency_contact_relationship or ""
        elif prof and ck == "emergencyContactPhone":
            val = prof.emergency_contact_phone or ""
        elif prof and ck == "language":
            val = prof.language or ""
        elif prof and ck == "timezone":
            val = prof.timezone or ""
        elif prof and ck == "dark":
            val = prof.dark_mode
            val = "true" if val else "false"
        elif prof and ck == "profileImage":
            val = prof.profile_image_base64 or ""
        elif ck == "email":
            val = user.email or ""
        else:
            try:
                val = prof.extra_fields.get(k)
            except Exception:
                try:
                    val = prof.extra_fields.get(ck)
                except Exception:
                    val = ""
        out[out_key] = val if val is not None else ""
    return out

def save_single_field(user, canonical_key: str, text_value: str):
    """
    Saves exactly one field to the DB — only if the field exists in your model.
    For fullName, split into first/last. For dark, coerce bool.
    """
    prof = user.profile

    def commit():
        prof.save()
        user.save()

    tv = (text_value or "").strip()

    if canonical_key == "fullName":
        parts = tv.split()
        user.first_name = parts[0] if parts else ""
        user.last_name = " ".join(parts[1:]) if len(parts) > 1 else ""
        user.save()
        return

    if canonical_key == "name":
        user.first_name = tv
        user.save()
        return

    if canonical_key == "lastName":
        user.last_name = tv
        user.save()
        return

    if canonical_key == "dark":
        val = tv.lower() in {"true","1","yes","on","enabled"}
        prof.dark_mode = val
        commit(); return

    if canonical_key == "phone": prof.phone = tv
    elif canonical_key == "dateOfBirth": prof.date_of_birth = tv
    elif canonical_key == "address": prof.address = tv
    elif canonical_key == "occupation": prof.occupation = tv
    elif canonical_key == "emergencyContactName": prof.emergency_contact_name = tv
    elif canonical_key == "emergencyContactRelationship": prof.emergency_contact_relationship = tv
    elif canonical_key == "emergencyContactPhone": prof.emergency_contact_phone = tv
    elif canonical_key == "language": prof.language = tv
    elif canonical_key == "timezone": prof.timezone = tv
    elif canonical_key == "profileImage": prof.profile_image_base64 = tv
    else:
        # unknown -> stash in JSON
        if not hasattr(prof, "extra_fields") or prof.extra_fields is None:
            prof.extra_fields = {}
        prof.extra_fields[canonical_key] = tv
        commit()
        return









# submit-link



# ---- pyppeteer (safe in non-main threads) ----
async def _screenshot_bytes(url: str) -> bytes:
    browser = await launch(
        headless=True,
        args=["--no-sandbox", "--disable-dev-shm-usage"],
        handleSIGINT=False, handleSIGTERM=False, handleSIGHUP=False,
    )
    try:
        page = await browser.newPage()
        await page.setViewport({"width": 1366, "height": 768, "deviceScaleFactor": 1})
        await page.goto(url, {"waitUntil": "networkidle2", "timeout": 60000})
        return await page.screenshot({"fullPage": True, "type": "png"})
    finally:
        await browser.close()

def _run_in_new_loop(coro):
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)
    finally:
        try:
            loop.run_until_complete(asyncio.sleep(0))
        finally:
            loop.close()
            asyncio.set_event_loop(None)

def screenshot_url_to_bytes(url: str) -> bytes:
    if not re.match(r"^https?://", url, flags=re.I):
        url = "https://" + url
    return _run_in_new_loop(_screenshot_bytes(url))

def build_pretty_filename(url: str) -> str:
    """
    docs.google.com/forms/... -> 'docsgooglecom-forms.png'
    If no path segment exists -> 'docsgooglecom-home.png'
    """
    if not re.match(r"^https?://", url, flags=re.I):
        url = "https://" + url

    parsed = urlparse(url)
    host = (parsed.hostname or "document").lower()
    # remove dots and any non-alphanumerics
    root = re.sub(r"[^a-z0-9]", "", host)

    first_seg = (parsed.path or "/").strip("/").split("/", 1)[0] or "home"
    # slugify, then remove hyphens to keep it compact
    path_slug = re.sub(r"-", "", slugify(first_seg)) or "home"

    return f"{root}-{path_slug}.png"

def make_content_file(url: str) -> ContentFile:
    png = screenshot_url_to_bytes(url)
    name = build_pretty_filename(url)
    return ContentFile(png, name=name)


# users/utils.py


def get_user_timezone(user) -> str:
    """
    Return the user's IANA timezone string if set, else your project default,
    else UTC. Examples: "Asia/Dubai", "America/New_York".
    """
    try:
        tz = (getattr(user, "profile", None) and user.profile.timezone) or ""
    except Exception:
        tz = ""
    tz = (tz or getattr(settings, "TIME_ZONE", "") or "UTC").strip()
    return tz

# tts


