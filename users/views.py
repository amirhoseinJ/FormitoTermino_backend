# views.py

import zoneinfo
from users.models import TelegramLink
from .serializers import RegisterSerializer
from django.contrib.auth import authenticate
from .serializers import UserProfileSerializer
from rest_framework.generics import RetrieveUpdateAPIView
import io
from django.core.files import File
from rest_framework import generics, permissions, status
from .serializers import UserDocumentSerializer
import platform, subprocess, tempfile, logging, threading, shutil
from pathlib import Path
from rest_framework.decorators import api_view, permission_classes
from users.models import TelegramLink
import secrets
from django.http import JsonResponse, HttpResponseBadRequest
from .models import TelegramLink
from .utils import screenshot_url_to_bytes, build_pretty_filename
import uuid
from typing import List, Tuple, Dict, Any
import numpy as np
import cv2
from PIL import Image, ImageDraw, ImageFont
from django.core.files.base import ContentFile
from django.shortcuts import get_object_or_404
from .utils import (
    get_gemini_form_description,
    save_single_field,
)
from .models import FormChatSession, UserDocument
from .utils import (
    get_gemini_schema_from_file,
    prefill_from_user, canonicalize_key, CANONICAL_KEYS,
)
import json
import re
from datetime import datetime, timedelta
from rest_framework.permissions import IsAuthenticated
from .models import UserEvent
import google.genai as genai
from google.genai import types
from users.utils import get_user_timezone
import requests
from django.contrib.auth.models import User
from rest_framework.permissions import AllowAny
from rest_framework_simplejwt.tokens import RefreshToken
from google.oauth2 import id_token as google_id_token
from google.auth.transport import requests as google_requests
import fitz  # PyMuPDF
from pdf2image import convert_from_path
import pythoncom  # pywin32
import win32com.client  # type: ignore
from docx2pdf import convert as docx2pdf_convert  # type: ignore
from tempfile import NamedTemporaryFile
import os
from typing import Optional
from django.conf import settings
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
import assemblyai as aai

# Register

class RegisterUserAPI(generics.CreateAPIView):
    """
    Public endpoint for creating new users.
    """
    permission_classes = [AllowAny]
    serializer_class = RegisterSerializer
    queryset = User.objects.all()

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()

        refresh = RefreshToken.for_user(user)
        return Response(
            {"access": str(refresh.access_token), "refresh": str(refresh)},
            status=status.HTTP_201_CREATED
        )


# login

class EmailLoginAPIView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        email = request.data.get("email")
        password = request.data.get("password")
        user = authenticate(username=email, password=password)
        if user is None:
            return Response(
                {"detail": "Invalid credentials"},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        refresh = RefreshToken.for_user(user)
        return Response(
            {
                "access": str(refresh.access_token),
                "refresh": str(refresh),
            }
        )


# google login





class GoogleAuthCodeAPIView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):

        # print("CONTENT_TYPE:", request.META.get('CONTENT_TYPE'))
        # print("RAW BODY   :", request.body)        # bytes
        # try:
        #     print("PARSED DATA:", request.data)     # dict or ParseError
        # except Exception as e:
        #     print("DATA PARSE ERROR:", e)
        #     raise  # so you see the full stack in console


        code = request.data.get('code')
        if not code:
            return Response({'detail': 'Missing authorization code'}, status=status.HTTP_400_BAD_REQUEST)

        # 1️⃣ Exchange code for tokens
        token_res = requests.post(
            'https://oauth2.googleapis.com/token',
            data={
                'code':          code,
                'client_id':     settings.GOOGLE_CLIENT_ID,
                'client_secret': settings.GOOGLE_CLIENT_SECRET,
                'redirect_uri':  'postmessage',
                'grant_type':    'authorization_code',
            }
        )
        if not token_res.ok:
            print(token_res.status_code, token_res.text)  # dev-time only
            return Response({'detail': token_res.json().get('error_description', 'Failed to exchange code')},
                            status=status.HTTP_400_BAD_REQUEST)
            # return Response({'detail': 'Failed to exchange code'}, status=status.HTTP_400_BAD_REQUEST)

        tokens = token_res.json()
        id_token_str = tokens.get('id_token')
        if not id_token_str:
            return Response({'detail': 'No ID token returned'}, status=status.HTTP_400_BAD_REQUEST)

        # 2️⃣ Verify the ID token
        try:
            idinfo = google_id_token.verify_oauth2_token(
                id_token_str,
                google_requests.Request(),
                settings.GOOGLE_CLIENT_ID,
                clock_skew_in_seconds = 10  # allow 10 seconds of clock skew
            )
        except ValueError as e:
            print(e)
            return Response({'detail': 'Invalid ID token'}, status=status.HTTP_400_BAD_REQUEST)

        # 3️⃣ Get or create user
        email     = idinfo.get('email')
        full_name = idinfo.get('name', '')
        user, created = User.objects.get_or_create(
            username=email,
            defaults={
                'email':      email,
                'first_name': full_name.split()[0] if full_name else '',
                'last_name':  ' '.join(full_name.split()[1:]),
            }
        )

        # 4️⃣ Issue JWTs
        refresh = RefreshToken.for_user(user)
        return Response({
            'access':  str(refresh.access_token),
            'refresh': str(refresh),
        })


# UserProfile


class UserProfileAPIView(RetrieveUpdateAPIView):
    serializer_class = UserProfileSerializer
    permission_classes = [IsAuthenticated]
    # permission_classes = [AllowAny]

    def get_object(self):
        return self.request.user

# Documents

logger = logging.getLogger(__name__)

# one-Word-at-a-time to avoid COM weirdness under load
_WORD_COM_LOCK = threading.Lock()


# =======================
# Rendering / Conversion
# =======================

def _pdf_pages_to_single_image(pdf_path: str, out_path: str, dpi: int = 200, max_width: int = 1800) -> str:

    images = []
    try:
        zoom = dpi / 72.0
        mat = fitz.Matrix(zoom, zoom)
        with fitz.open(pdf_path) as doc:
            for page in doc:
                pix = page.get_pixmap(matrix=mat, alpha=False)
                img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                images.append(img)
        engine = "pymupdf"
    except Exception:
        try:
            images = convert_from_path(pdf_path, dpi=dpi)
            engine = "pdf2image"
        except Exception as e:
            raise RuntimeError(f"Unable to rasterize PDF: {e}")

    if not images:
        raise RuntimeError("No pages found while rasterizing PDF.")

    target_w = min(max(img.width for img in images), max_width)
    resized = []
    total_h = 0
    for img in images:
        if img.width != target_w:
            scale = target_w / float(img.width)
            new_h = int(img.height * scale)
            img = img.resize((target_w, new_h), Image.LANCZOS)
        resized.append(img)
        total_h += img.height

    canvas = Image.new("RGB", (target_w, total_h), (255, 255, 255))
    y = 0
    for img in resized:
        canvas.paste(img, (0, y))
        y += img.height

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="PNG", optimize=True)
    logger.info("PDF rasterized with %s -> %s", engine, out_path)
    return out_path




def _find_soffice_executable() -> str | None:
    for env_key in ("SOFFICE_PATH", "LIBREOFFICE_PATH"):
        p = os.environ.get(env_key)
        if p and Path(p).exists():
            return p
    candidates = ["soffice"]
    if platform.system() == "Windows":
        candidates = ["soffice.exe", "soffice.com", "soffice"]
    found = shutil.which(candidates[0]) if len(candidates)==1 else None
    if not found:
        for c in candidates:
            f = shutil.which(c)
            if f:
                return f
    if platform.system() == "Windows":
        for p in (
            r"C:\Program Files\LibreOffice\program\soffice.exe",
            r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
        ):
            if Path(p).exists():
                return p
    return found

def _office_to_pdf(input_path: str) -> str:
    """
    .doc/.docx -> PDF path (temp). Raises RuntimeError on failure.
    Windows: Word COM (pywin32) first, then LibreOffice.
    Others : LibreOffice, then docx2pdf.
    """
    src = Path(input_path)
    if src.suffix.lower() not in {".doc", ".docx"}:
        return input_path

    tmp_dir = Path(tempfile.mkdtemp(prefix="doc2pdf_"))
    out_pdf = tmp_dir / (src.stem + ".pdf")
    system = platform.system()

    # ---- Backend 1: Word COM (Windows) ----
    if system == "Windows":
        produced_pdf: str | None = None
        try:


            pythoncom.CoInitialize()
            try:
                with _WORD_COM_LOCK:
                    word = win32com.client.DispatchEx("Word.Application")
                    try:
                        word.Visible = False
                        word.DisplayAlerts = 0  # wdAlertsNone
                        doc = word.Documents.Open(str(src), ReadOnly=True)
                        try:
                            # 17 = wdExportFormatPDF
                            doc.ExportAsFixedFormat(
                                OutputFileName=str(out_pdf),
                                ExportFormat=17,
                                OpenAfterExport=False,
                                OptimizeFor=0,          # wdExportOptimizeForPrint
                                Range=0,                # wdExportAllDocument
                                Item=0,                 # wdExportDocumentContent
                                IncludeDocProps=True,
                                KeepIRM=True,
                                CreateBookmarks=1,      # wdExportCreateHeadingBookmarks
                                DocStructureTags=True,
                                BitmapMissingFonts=True,
                                UseISO19005_1=False,
                            )
                        finally:
                            doc.Close(SaveChanges=0)  # wdDoNotSaveChanges
                    finally:
                        word.Quit()
            finally:
                pythoncom.CoUninitialize()

            if out_pdf.exists():
                produced_pdf = str(out_pdf)
                logger.info("DOC/DOCX -> PDF via Word COM: %s", produced_pdf)
        except Exception as e:
            logger.warning("Word COM conversion failed: %s", e)

        if produced_pdf:
            return produced_pdf

    # ---- Backend 2: LibreOffice ----
    soffice = _find_soffice_executable()
    if soffice:
        try:
            subprocess.run(
                [
                    soffice, "--headless", "--nologo", "--nofirststartwizard",
                    "--convert-to", "pdf",
                    "--outdir", str(tmp_dir),
                    str(src),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            if out_pdf.exists():
                logger.info("DOC/DOCX -> PDF via LibreOffice: %s", out_pdf)
                return str(out_pdf)
            # Some builds output uppercase extension
            alt = next(tmp_dir.glob(src.stem + ".PDF"), None)
            if alt and alt.exists():
                logger.info("DOC/DOCX -> PDF via LibreOffice (uppercase): %s", alt)
                return str(alt)
        except Exception as e:
            logger.warning("LibreOffice conversion failed: %s", e)

    # ---- Backend 3: docx2pdf (last resort) ----
    try:
        docx2pdf_convert(str(src), str(out_pdf))
        if out_pdf.exists():
            logger.info("DOC/DOCX -> PDF via docx2pdf: %s", out_pdf)
            return str(out_pdf)
    except Exception as e:
        logger.warning("docx2pdf conversion failed: %s", e)

    raise RuntimeError(
        "Could not convert Word document to PDF. "
        "Install Microsoft Word (with pywin32) or LibreOffice (set SOFFICE_PATH)."
    )




def _render_if_needed_to_single_image(original_path: str) -> str:
    """
    PDF/DOC/DOCX -> single tall PNG path.
    Images -> return original_path.
    Raises RuntimeError if conversion fails.
    """
    suffix = Path(original_path).suffix.lower()
    if suffix in {".pdf", ".doc", ".docx"}:
        tmp_pdf_path = None
        try:
            pdf_path = original_path if suffix == ".pdf" else _office_to_pdf(original_path)
            if pdf_path != original_path:
                tmp_pdf_path = pdf_path

            out_dir = Path(getattr(settings, "MEDIA_ROOT", Path(original_path).parent))
            out_name = f"{Path(original_path).stem}_allpages.png"
            out_path = str(out_dir / "rendered" / out_name)
            logger.info("Rasterizing to single image: %s", out_path)
            rendered = _pdf_pages_to_single_image(pdf_path, out_path)
            return rendered
        finally:
            # Clean temporary PDF, if created
            if tmp_pdf_path and Path(tmp_pdf_path).exists():
                try:
                    Path(tmp_pdf_path).unlink(missing_ok=True)
                except Exception:
                    pass
    return original_path

# =======================
# Views
# =======================

class UserDocumentListCreateView(generics.ListCreateAPIView):
    serializer_class = UserDocumentSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return UserDocument.objects.filter(user=self.request.user).order_by("-uploaded_at")

    def create(self, request, *args, **kwargs):
        # 1) Save the uploaded file (original)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        original_doc = serializer.save()

        original_path = original_doc.file.path
        suffix = Path(original_path).suffix.lower()

        # 2) Branch by type
        try:
            if suffix in {".doc", ".docx"}:
                # STRICT: must convert -> image, or 400
                png_path = _render_if_needed_to_single_image(original_path)
                if png_path == original_path:
                    # Means conversion didn’t happen; treat as failure for Office files
                    raise RuntimeError("Expected DOC/DOCX to convert to a single image, but it didn’t.")

                # Save PNG as NEW UserDocument (the one we will return)
                rendered_filename = f"{Path(original_path).stem}_allpages.png"
                with open(png_path, "rb") as f:
                    django_file = File(f, name=rendered_filename)
                    converted_doc = UserDocument.objects.create(
                        user=request.user,
                        name=f"{getattr(original_doc, 'name', Path(original_path).name)} (flattened).png",
                        file=django_file,
                    )

                description = get_gemini_form_description(png_path)
                response_serializer = self.get_serializer(converted_doc)
                data = response_serializer.data
                data["description"] = description
                # Optional linkage back to the source DOCX
                # data["sourceDocumentId"] = original_doc.public_id
                return Response(data, status=status.HTTP_201_CREATED)

            elif suffix == ".pdf":
                # Convert PDF to single tall image, save, return converted
                png_path = _render_if_needed_to_single_image(original_path)
                if png_path == original_path:
                    raise RuntimeError("PDF did not convert to a single image as expected.")

                rendered_filename = f"{Path(original_path).stem}_allpages.png"
                with open(png_path, "rb") as f:
                    django_file = File(f, name=rendered_filename)
                    converted_doc = UserDocument.objects.create(
                        user=request.user,
                        name=f"{getattr(original_doc, 'name', Path(original_path).name)} (flattened).png",
                        file=django_file,
                    )

                description = get_gemini_form_description(png_path)
                response_serializer = self.get_serializer(converted_doc)
                data = response_serializer.data
                data["description"] = description
                # data["sourceDocumentId"] = original_doc.public_id
                return Response(data, status=status.HTTP_201_CREATED)

            else:
                # Images: no conversion
                description = get_gemini_form_description(original_path)
                response_serializer = self.get_serializer(original_doc)
                data = response_serializer.data
                data["description"] = description
                return Response(data, status=status.HTTP_201_CREATED)

        except Exception as e:
            # 3) For Office/PDF, fail loudly so we never return the DOC/DOCX by mistake
            logger.exception("Document conversion error: %s", e)
            return Response(
                {
                    "detail": "Document conversion failed.",
                    "error": str(e),
                    "hints": [
                        "On Windows, install Microsoft Word (pywin32) or LibreOffice.",
                        "If using LibreOffice, set SOFFICE_PATH to the full path of soffice.exe.",
                        "Ensure PyMuPDF or pdf2image+Poppler is installed for PDF rasterization.",
                    ],
                },
                status=status.HTTP_400_BAD_REQUEST,
            )


class UserDocumentDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = UserDocumentSerializer
    permission_classes = [permissions.IsAuthenticated]
    lookup_url_kwarg = 'documentId'
    lookup_field = 'public_id'

    def get_queryset(self):
        return UserDocument.objects.filter(user=self.request.user)


# Chat



class ChatAPIView(APIView):
     permission_classes = [IsAuthenticated]

     def post(self, request):

        user_msg = request.data.get("message", "").strip()
        if not user_msg:
            return Response({"detail": "No message provided"}, status=status.HTTP_400_BAD_REQUEST)

        # initialize client
        client = genai.Client(api_key=settings.GENAI_API_KEY)

        try:
            resp = client.models.generate_content(
                model="gemini-2.5-flash-lite",
                contents=["Follow up with this conversation and just answer the user prompts."
                          "Respond with the language that user has."
                          "Do not prepend AI: to your messages.:"
                          +"\n" + user_msg],
                config=types.GenerateContentConfig(
                    thinking_config=types.ThinkingConfig(thinking_budget=-1)
                ),
            )
            return Response({"reply": resp.text}, status=200)
        except Exception as e:
            print(e)
            return Response(
                {"detail": f"GenAI error: {str(e)}"},
                status=status.HTTP_502_BAD_GATEWAY
            )





# Termino Chat

class AiBookingChatAPIView(APIView):
    """
    AI booking chat endpoint:
    - Chats to collect required fields (title, date, time) + optional ones.
    - When complete, model emits a single JSON block between <<<EVENT>>> ... <<<END>>>.
    - We parse that JSON and create a UserEvent with source='ai-booked'.
    """
    permission_classes = [IsAuthenticated]

    EVENT_START = "<<<EVENT>>>"
    EVENT_END = "<<<END>>>"

    SYSTEM_PROMPT = (
        "You are Termino's Appointment Intake assistant.\n"
        "Goal: ask the user the minimum necessary questions to schedule an appointment in their calendar.\n"
        "Required fields: title, date (YYYY-MM-DD), time (HH:MM 24h).\n"
        "If the user does not specify duration, default to 60 minutes (durationMinutes = 60). But ask for duration.\n"
        "Optional fields: apptType, providerName, phone, location, notes.\n"
        "You may ask extra, relevant clarifications (e.g., in-person vs online). Keep turns short (1–2 questions each).\n"
        "\n"
        "VERY IMPORTANT: Ask for all of the fields I mentioned above."
        "\n"
        "VERY IMPORTANT: Do NOT prepend AI: or User: to your Responses."
        "\n"
        "EXTREMLY IMPORTANT: Do NOT hallucinate and add random responses from user yourself."
        "\n"
        "Respond to user in user's language."
        "\n"
        "Build a running summary mentally, but DO NOT show it. As you gather optional info, plan to include it in the final description.\n"
        "\n"
        "When you have all required fields, FIRST write a friendly final message telling the user the questions are over and say something like (translate based on what language user used):\n"
        "All set! I’ll add this to your calendar now.\n"
        "THEN on a NEW line output ONLY one machine-readable JSON block bounded by the markers below:\n"
        "<<<EVENT>>>\n"
        "{\n"
        '  "title": "…",\n'
        '  "date": "YYYY-MM-DD",\n'
        '  "time": "HH:MM",\n'
        '  "durationMinutes": 60,\n'
        '  "apptType": "…",\n'
        '  "providerName": "…",\n'
        '  "phone": "…",\n'
        '  "location": "…",\n'
        '  "notes": "…",\n'
        '  "description": "Type of Appointment:\\n{apptType}\\n\\nProvider/Doctor Name:\\n{providerName}\\n\\nPhone Number:\\n{phone}\\n\\nAdditional Notes:\\n{notes}\\n\\nOther Details:\\n{any other clarifications you asked}"\n'
        "}\n"
        "<<<END>>>\n"
        "\n"
        "Rules:\n"
        "- The JSON MUST be valid and appear exactly once between the markers.\n"
        "- Do NOT include code fences, backticks, or extra commentary inside or around the JSON block.\n"
        "- Use 24h time. If the user gives AM/PM, convert to 24h.\n"
        "- If some optional field is unknown, use an empty string.\n"
    )


    def post(self, request):
        user_msg = (request.data.get("message") or "").strip()
        if not user_msg:
            return Response({"detail": "No message provided"}, status=status.HTTP_400_BAD_REQUEST)

        client = genai.Client(api_key=settings.GENAI_API_KEY)

        try:
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=[self.SYSTEM_PROMPT, "\n---\nCONVERSATION:\n", user_msg],
                config=types.GenerateContentConfig(
                    thinking_config=types.ThinkingConfig(thinking_budget=-1)
                ),
            )
            text = resp.text or ""
        except Exception as e:
            print(e)
            return Response({"detail": f"GenAI error: {str(e)}"}, status=status.HTTP_502_BAD_GATEWAY)

        # Default response (chat only)
        user_visible_reply = text
        created = False
        event_payload = None

        # Extract machine-readable JSON block
        m = re.search(r"<<<EVENT>>>\s*(\{.*?\})\s*<<<END>>>", text, re.DOTALL)
        if m:
            user_visible_reply = (text[:m.start()]).rstrip()  # Hide JSON from chat reply
            try:
                data = json.loads(m.group(1))

                title = (data.get("title") or "").strip()
                date_str = (data.get("date") or "").strip()        # YYYY-MM-DD
                time_str = (data.get("time") or "").strip()        # HH:MM (24h)
                duration = int(data.get("durationMinutes") or 60)
                location = (data.get("location") or "").strip()
                description = (data.get("description") or "").strip()

                if title and date_str and time_str:
                    start_dt = datetime.fromisoformat(f"{date_str}T{time_str}:00")
                    if duration <= 0:
                        duration = 60
                    end_dt = start_dt + timedelta(minutes=duration)
                    print(start_dt, end_dt)
                    # start_dt = self._make_aware_if_needed(start_dt)
                    # end_dt = self._make_aware_if_needed(end_dt)

                    tz = get_user_timezone(request.user)
                    # Create the event with model
                    evt = UserEvent.objects.create(
                        user=request.user,
                        title=title,
                        start=start_dt.replace(tzinfo=zoneinfo.ZoneInfo(tz)),
                        end=end_dt.replace(tzinfo=zoneinfo.ZoneInfo(tz)),
                        location=location,
                        description=description,
                        source="ai-booked",
                        google_event_id="",  # set later on sync if applicable
                    )

                    event_payload = {
                        "id": getattr(evt, "id", None),
                        "title": evt.title,
                        "start": evt.start.isoformat(),
                        "end": evt.end.isoformat(),
                        "location": evt.location,
                        "description": evt.description,
                        "source": evt.source,
                    }
                    created = True

            except Exception as parse_err:
                # If parse fails, we just return the chat text as-is
                print("AI booking parse error:", parse_err)

        return Response(
            {
                "reply": user_visible_reply,
                "event_created": created,
                "event": event_payload,
            },
            status=200,
        )






# form-chat



class FormChatSessionView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        description = (request.data.get("description") or "").strip()
        document_id = request.data.get("documentId")

        # print(description)
        # print("\n")
        # print(document_id)

        raw_schema = {}
        if document_id:
            try:
                doc = UserDocument.objects.get(public_id=document_id, user=request.user)
                raw_schema = get_gemini_schema_from_file(doc.file.path)
            except UserDocument.DoesNotExist:
                pass


        if not isinstance(raw_schema, dict):
            raw_schema = {}

        # Canonicalize and keep only the keys Gemini confirmed on the form
        canon_schema, order = {}, []
        for k in raw_schema.keys():
            ck = canonicalize_key(k)
            key = ck if ck in CANONICAL_KEYS or ck in raw_schema else k
            if key not in canon_schema:
                canon_schema[key] = ""
                order.append(key)

        prefilled = prefill_from_user(request.user, canon_schema)

        session = FormChatSession.objects.create(
            user=request.user,
            description=description,
            schema=prefilled,
            order=order,
            cursor=0,
            done=False
        )

        next_key = session.next_key()
        if next_key is None:
            session.done = True
            session.save(update_fields=["done"])
            return Response({
                "sessionId": str(session.id),
                "message": "I already have everything. Do these details look correct?",
                "schema": session.schema,
                "done": True
            })

        question = render_question(next_key)
        return Response({
            "sessionId": str(session.id),
            "message": question,
            "field": next_key,
            "done": False
        })



class FormChatMessageView(APIView):
    """
    POST /api/form-chat/sessions/<uuid:session_id>/message
      body: { "text": "<user reply>" }

    Saves the reply into the one field currently being asked,
    updates DB, advances cursor, and returns the next question (or final confirm).
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, session_id):
        text = (request.data.get("text") or "").strip()
        try:
            session = FormChatSession.objects.get(id=session_id, user=request.user)
            # print("**************" + str(session.schema))
        except FormChatSession.DoesNotExist:
            return Response({"detail": "Session not found"}, status=404)

        if session.done:
            return Response({
                "message": "We’re already done. Do these details look correct?",
                "schema": session.schema,
                "done": True
            })

        # Ensure cursor is at an empty field
        key = session.next_key()
        if key is None:
            session.done = True
            session.save(update_fields=["done"])
            return Response({
                "message": "We’re already done. Do these details look correct?",
                "schema": session.schema,
                "done": True
            })

        # Save to DB ONLY if it's a known field we support
        can_key = canonicalize_key(key)
        if can_key in CANONICAL_KEYS:
            save_single_field(request.user, can_key, text)

        # Update session schema
        session.schema[key] = text
        session.cursor += 1
        # Check if anything else is empty
        next_key = session.next_key()
        session.save(update_fields=["schema", "cursor", "done", "updated_at"])

        if next_key is None:
            # Completed – ask for confirmation
            return Response({
                "message": "Thanks! Here’s what I’ve got. Is everything correct?",
                "schema": session.schema,
                "done": True
            })

        # Ask the next one
        question = render_question(next_key)
        return Response({
            "message": question,
            "field": next_key,
            "done": False
        })


# Small helper to make nice questions
def render_question(key: str) -> str:
    friendly = {
        "fullName": "Great! What’s your full name?",
        "dateOfBirth": "What’s your date of birth? (any clear format is fine)",
        "phone": "What’s your phone number?",
        "address": "Enter your full address.",
        "occupation": "What’s your occupation?",
        "emergencyContactName": "Emergency contact’s name?",
        "emergencyContactRelationship": "Your emergency contact’s relationship to you?",
        "emergencyContactPhone": "Emergency contact’s phone?",
        "language": "Preferred language?",
        "timezone": "Your time zone?",
        "dark": "Do you prefer dark mode? (yes/no)",
        "profileImage": "If you have a base64 profile image string, paste it here (or say skip).",
        "email": "I have your email as read-only, but tell me if it looks wrong."
    }
    if key in friendly:
        return friendly[key]
    # For fields we don't natively support, ask using the exact form label
    return f"The form includes “{key}”. What should its value be?"


# submit and review


PDF_BASELINE_NUDGE = 1  # pixels


def _detect_boxes_and_fill_image(
    input_bytes: bytes,
    texts: List[str]
) -> Tuple[Image.Image, List[Dict[str, Any]]]:
    """
    Detect field boxes, draw text with PIL, and capture exact placements & font metrics
    so we can replicate positions in the PDF text layer precisely.
    Returns:
      - filled PIL image
      - placements: list of dicts {tx, ty, tw, th, ascent, fontsize, text}
    """
    # --- OpenCV: bytes -> image ---
    np_arr = np.frombuffer(input_bytes, np.uint8)
    img = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("Could not decode input image.")

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    thresh = cv2.adaptiveThreshold(
        gray, 255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV,
        11, 2
    )
    contours, _ = cv2.findContours(thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    boxes: List[Tuple[int, int, int, int]] = []
    for cnt in contours:
        approx = cv2.approxPolyDP(cnt, 0.02 * cv2.arcLength(cnt, True), closed=True)
        if len(approx) == 4:
            x, y, w, h = cv2.boundingRect(cnt)
            if w > 20 and h > 10 and w / h < 20:
                boxes.append((x, y, w, h))

    # top-to-bottom, left-to-right (row buckets)
    boxes.sort(key=lambda b: (b[1] // 50, b[0]))

    # --- PIL: draw text and record placements ---
    pil_img = Image.open(io.BytesIO(input_bytes)).convert("RGB")
    draw = ImageDraw.Draw(pil_img)

    try:
        pil_font = ImageFont.truetype("arial.ttf", 16)
        pil_font_size = 16
    except IOError:
        pil_font = ImageFont.load_default()
        # approximate "size" from bbox of a sample string
        bbox = draw.textbbox((0, 0), "Ag", font=pil_font)
        pil_font_size = bbox[3] - bbox[1] if bbox else 12

    # font metrics (ascent = distance from top to baseline)
    try:
        ascent, descent = pil_font.getmetrics()
    except Exception:
        # Fallback approximation if metrics unavailable
        sample_bbox = draw.textbbox((0, 0), "Ag", font=pil_font)
        th = (sample_bbox[3] - sample_bbox[1]) if sample_bbox else pil_font_size
        ascent = int(th * 0.78)
        descent = th - ascent

    placements: List[Dict[str, Any]] = []

    for i, (x, y, w, h) in enumerate(boxes):
        if i >= len(texts):
            break
        text = str(texts[i])

        # Measure text
        left, top, right, bottom = draw.textbbox((0, 0), text, font=pil_font)
        tw, th = (right - left), (bottom - top)

        # Center inside the detected box
        tx = x + (w - tw) // 2
        ty = y + (h - th) // 2

        # Draw visible text on the image
        draw.text((tx, ty), text, fill="black", font=pil_font)

        # Record exact placement and metrics for PDF overlay
        placements.append({
            "text": text,
            "tx": tx,
            "ty": ty,
            "tw": tw,
            "th": th,
            "ascent": ascent,
            "fontsize": pil_font_size,
        })

    return pil_img, placements


def _build_searchable_pdf_from_placements(
    image_bytes: bytes,
    placements: List[Dict[str, Any]],
    image_size: Tuple[int, int],
) -> bytes:
    """
    Create a 1-page PDF with the filled image and an invisible text layer positioned
    exactly using the recorded placements. Uses baseline = ty + ascent (+ nudge).
    """
    w, h = image_size  # px -> we treat as points to keep the same coordinate system
    doc = fitz.open()
    page = doc.new_page(width=w, height=h)

    # Place the filled image
    page.insert_image(fitz.Rect(0, 0, w, h), stream=image_bytes)

    # Add invisible text overlay using precise baseline positioning
    for p in placements:
        text = p["text"]
        tx = float(p["tx"])
        ty = float(p["ty"])
        ascent = float(p["ascent"])
        fontsize = float(p["fontsize"])

        # PyMuPDF's insert_text expects the *baseline* point (x, y)
        baseline_y = ty + ascent + PDF_BASELINE_NUDGE

        page.insert_text(
            point=fitz.Point(tx, baseline_y),
            text=text,
            fontsize=fontsize,
            fontname="helv",       # built-in Helvetica; vertical placement is what matters here
            render_mode=3,         # invisible but selectable / searchable
            overlay=True,
        )

    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


class ConfirmSessionView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, session_id):
        """
        Body: {
          "schema": { ... },     # JSON object; values used in order
          "documentId": "uuid"   # UserDocument.public_id as the input image
        }
        Returns: { ok, sessionId, pdfUrl, outputDocumentId, name }
        """
        schema = request.data.get("schema")
        document_id = request.data.get("documentId") or request.data.get("document_id")

        if not isinstance(schema, dict):
            return Response({"detail": "schema must be a JSON object."},
                            status=status.HTTP_400_BAD_REQUEST)
        if not document_id:
            return Response({"detail": "documentId is required."},
                            status=status.HTTP_400_BAD_REQUEST)

        # find source document
        try:
            doc_uuid = uuid.UUID(str(document_id))
        except Exception:
            return Response({"detail": "documentId must be a valid UUID."},
                            status=status.HTTP_400_BAD_REQUEST)

        src_doc = get_object_or_404(UserDocument, public_id=doc_uuid, user=request.user)
        if not src_doc.file:
            return Response({"detail": "Source document has no file."},
                            status=status.HTTP_400_BAD_REQUEST)

        # read bytes
        src_doc.file.open("rb")
        try:
            input_bytes = src_doc.file.read()
        finally:
            src_doc.file.close()

        texts = [str(v) for v in schema.values()]

        # 1) draw and capture placements
        try:
            filled_img, placements = _detect_boxes_and_fill_image(input_bytes, texts)
        except Exception as e:
            return Response({"detail": f"Image processing failed: {e}"},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        # 2) image -> PNG bytes
        img_buf = io.BytesIO()
        filled_img.save(img_buf, format="PNG")
        img_bytes = img_buf.getvalue()

        # 3) make searchable PDF using baseline alignment
        try:
            pdf_bytes = _build_searchable_pdf_from_placements(
                img_bytes, placements, filled_img.size
            )
        except Exception as e:
            return Response({"detail": f"PDF creation failed: {e}"},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        # 4) save as new UserDocument: "<originalfilename>-submitted.pdf"
        original_name = src_doc.name or os.path.basename(src_doc.file.name)
        root, _ext = os.path.splitext(original_name)
        final_name = f"{root}-submitted.pdf"

        submitted = UserDocument.objects.create(
            user=request.user,
            name=final_name,
            tag="submitted",
        )
        submitted.file.save(final_name, ContentFile(pdf_bytes), save=True)

        pdf_url = request.build_absolute_uri(submitted.file.url)

        return Response({
            "ok": True,
            "sessionId": str(session_id),
            "pdfUrl": pdf_url,
            "outputDocumentId": str(submitted.public_id),
            "name": final_name,
        }, status=status.HTTP_200_OK)

# submit-link


class UserDocumentFromLinkView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, *args, **kwargs):
        url = (request.data.get("url") or "").strip()
        if not url:
            return Response({"detail": "url is required"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            png = screenshot_url_to_bytes(url)
            filename = build_pretty_filename(url)   # e.g. docsgooglecom-forms.png

            # create instance first so upload_to is applied on save()
            doc = UserDocument(user=request.user, name=filename)  # set name exactly as requested
            doc.file.save(filename, ContentFile(png))
            doc.save()

            description = get_gemini_form_description(doc.file.path)

            data = UserDocumentSerializer(doc).data
            data["description"] = description
            data["documentId"] = str(getattr(doc, "public_id", data.get("id")))
            return Response(data, status=status.HTTP_201_CREATED)

        except Exception as e:
            return Response({"detail": f"Failed to capture screenshot: {e}"}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)





# Telegram


BOT_USERNAME = os.getenv("TELEGRAM_BOT_USERNAME")  # e.g. "MyAwesomeBot"


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_telegram_link(request):
    # create a short (url-safe) code
    length = getattr(settings, "TELEGRAM_LINK_CODE_LENGTH", 8)
    code = secrets.token_urlsafe(length)[:length]

    link = TelegramLink.objects.create(user=request.user, code=code)

    if not BOT_USERNAME:
        return HttpResponseBadRequest("Bot username not configured")

    deep_link = f"https://t.me/{BOT_USERNAME}?start={code}"
    return JsonResponse({"deep_link": deep_link, "code": code})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def telegram_connection_status(request):
    linked = TelegramLink.objects.filter(
        user=request.user, is_verified=True
    ).exists()
    return Response({"connected": linked})



@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def telegram_disconnect(request):
    """
    Marks any verified Telegram links for this user as disconnected.
    You can .delete() instead if you prefer removing the rows.
    """
    qs = TelegramLink.objects.filter(user=request.user, is_verified=True)
    # If you want to delete: qs.delete()
    updated = qs.update(is_verified=False, telegram_user_id=None)
    return Response({"disconnected": True, "updated": updated})


# tts


# Configure AssemblyAI once
aai.settings.api_key = settings.ASSEMBLYAI_API_KEY

# Map UI language codes -> AssemblyAI language codes.
# If a dialect isn't supported by your AssemblyAI plan, we’ll fall back to "en".
LANG_MAP = {
    "en": "en",
    "en_us": "en_us",
    "en_uk": "en_uk",
    "en_au": "en_au",
    "es": "es",
    "fr": "fr",
    "de": "de",
    "it": "it",
    "pt": "pt",
    "nl": "nl",
    "hi": "hi",
    "ja": "ja",
    "zh": "zh",
    "fi": "fi",
    "ko": "ko",
    "pl": "pl",
    "ru": "ru",
    "tr": "tr",
    "uk": "uk",
    "vi": "vi",
    "af": "af",
    "sq": "sq",
    "am": "am",
    "ar": "ar",
    "hy": "hy",
    "as": "as",
    "az": "az",
    "ba": "ba",
    "eu": "eu",
    "be": "be",
    "bn": "bn",
    "bs": "bs",
    "br": "br",
    "bg": "bg",
    "my": "my",
    "ca": "ca",
    "hr": "hr",
    "cs": "cs",
    "da": "da",
    "et": "et",
    "fo": "fo",
    "gl": "gl",
    "ka": "ka",
    "el": "el",
    "gu": "gu",
    "ht": "ht",
    "ha": "ha",
    "haw": "haw",
    "he": "he",
    "hu": "hu",
    "is": "is",
    "id": "id",
    "jw": "jw",
    "kn": "kn",
    "kk": "kk",
    "km": "km",
    "lo": "lo",
    "la": "la",
    "lv": "lv",
    "ln": "ln",
    "lt": "lt",
    "lb": "lb",
    "mk": "mk",
    "mg": "mg",
    "ms": "ms",
    "ml": "ml",
    "mt": "mt",
    "mi": "mi",
    "mr": "mr",
    "mn": "mn",
    "ne": "ne",
    "no": "no",
    "nn": "nn",
    "oc": "oc",
    "pa": "pa",
    "ps": "ps",
    "fa": "fa",
    "ro": "ro",
    "sa": "sa",
    "sr": "sr",
    "sn": "sn",
    "sd": "sd",
    "si": "si",
    "sk": "sk",
    "sl": "sl",
    "so": "so",
    "su": "su",
    "sw": "sw",
    "sv": "sv",
    "tl": "tl",
    "tg": "tg",
    "ta": "ta",
    "tt": "tt",
    "te": "te",
    "th": "th",
    "bo": "bo",
    "tk": "tk",
    "ur": "ur",
    "uz": "uz",
    "cy": "cy",
    "yi": "yi",
    "yo": "yo",
}

def map_language(code: Optional[str]) -> str:
    if not code:
        return "en"
    return LANG_MAP.get(code.lower(), "en")

class VoiceTranscribeView(APIView):
    """
    POST multipart/form-data with:
      - audio: the WebM/OGG/WAV/MP3 blob recorded in the UI
      - language: language code from the UI (e.g., 'en', 'en_uk', 'es', ...)
    Returns: { "text": "transcribed text" }
    """

    def post(self, request):
        if not settings.ASSEMBLYAI_API_KEY:
            return Response(
                {"detail": "AssemblyAI API key is not configured."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        audio_file = request.FILES.get("audio")
        lang_code = map_language(request.POST.get("language", "en"))

        if not audio_file:
            return Response({"detail": "Missing 'audio' file."}, status=status.HTTP_400_BAD_REQUEST)

        # Some browsers label mic blobs as "video/webm"
        suffix = ".webm"
        ctype = audio_file.content_type or ""
        if "ogg" in ctype:
            suffix = ".ogg"
        elif "wav" in ctype:
            suffix = ".wav"
        elif "mpeg" in ctype or "mp3" in ctype:
            suffix = ".mp3"

        tmp_path = None
        try:
            with NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                for chunk in audio_file.chunks():
                    tmp.write(chunk)
                tmp_path = tmp.name

            # Build transcription config.

            config = aai.TranscriptionConfig(
                speech_model=aai.SpeechModel.best,
                language_code=lang_code,            # <- pass the code from the UI
                # language_detection=True,
            )

            transcript = aai.Transcriber(config=config).transcribe(tmp_path)

            if transcript.status == "error":
                return Response(
                    {"detail": f"Transcription failed: {transcript.error}"},
                    status=status.HTTP_502_BAD_GATEWAY,
                )

            return Response({"text": transcript.text or ""}, status=status.HTTP_200_OK)

        except Exception as e:
            return Response({"detail": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass