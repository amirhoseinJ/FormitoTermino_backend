# users/views_google_sync.py
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from users.sync_google import sync_google_to_local

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def google_sync_now(request):
    imp, upd, dele, token = sync_google_to_local(request.user, "primary")
    return Response({"imported": imp, "updated": upd, "deleted": dele, "syncTokenSet": bool(token)})
