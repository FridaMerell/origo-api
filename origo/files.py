"""Uppladdade filer från alla appar, lagrade på serverns volym under
ORIGO_STORAGE_ROOT med samma nyckel som i R2 (``verso/…``, ``tempus/<user>/…``).

Webbläsaren hämtar filerna direkt här. En fil som inte finns på volymen (den
laddades upp till R2 innan volymen fanns, eller när volymen inte svarade)
skickas vidare med en redirect till frontendens /api/files, som läser R2.
Vilka mappar och filtyper som får laddas upp avgörs i frontendens
upload-route; här kontrolleras bara att nyckeln stannar inom volymen."""

import mimetypes
import os
import re
from pathlib import Path
from urllib.parse import quote, urlsplit

from django.conf import settings
from django.http import FileResponse, HttpResponse, HttpResponseRedirect, StreamingHttpResponse
from rest_framework import permissions, status
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

# Apsis inlägg och Sigishunds startsida är publika; deras filer kan läsas utan
# inloggning (samma prefix som frontendens /api/files).
PUBLIC_PREFIXES = ("apsis/", "sigishund/")

_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")
_CHUNK = 64 * 1024


class _NotConfigured(Exception):
    pass


def _path_for(key: str) -> Path | None:
    """Filens sökväg på volymen, eller None om nyckeln pekar utanför den."""
    if not settings.ORIGO_STORAGE_ROOT:
        raise _NotConfigured
    root = Path(settings.ORIGO_STORAGE_ROOT).resolve()
    path = (root / key).resolve()
    if path == root or not path.is_relative_to(root):
        return None
    return path


def _byte_range(header: str, size: int) -> tuple[int, int] | None:
    """(första, sista) byte för ett ``Range: bytes=…``-huvud; ValueError om det
    inte går att uppfylla, None om huvudet saknas eller har annan form."""
    match = _RANGE.match(header)
    if not match:
        return None
    first, last = match.groups()
    if first == "":
        if last == "" or int(last) == 0:
            raise ValueError
        return max(size - int(last), 0), size - 1
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    if start >= size or start > end:
        raise ValueError
    return start, end


def _read(handle, length: int):
    with handle:
        while length > 0:
            chunk = handle.read(min(_CHUNK, length))
            if not chunk:
                return
            length -= len(chunk)
            yield chunk


def _r2_fallback(request, key: str):
    """Redirect till /api/files hos frontenden som sidan kom från, som läser
    filen ur R2; 404 när förfrågan inte kommer från en känd frontend."""
    referer = urlsplit(request.headers.get("Referer", ""))
    origin = f"{referer.scheme}://{referer.netloc}"
    if origin not in settings.CORS_ALLOWED_ORIGINS:
        return Response({"detail": "Filen finns inte."}, status=status.HTTP_404_NOT_FOUND)
    response = HttpResponseRedirect(f"{origin}/api/files?key={quote(key, safe='')}")
    # Filen kan hamna på volymen senare; redirecten får inte sparas.
    response["Cache-Control"] = "no-store"
    return response


def _owns_folder(user, key: str) -> bool:
    """Bara mappar som är en användares egna, ``<app>/<user id>/…``, kan
    tömmas av den användaren; övriga appars filer tas aldrig bort härifrån."""
    parts = key.split("/")
    return len(parts) > 2 and parts[1] == str(user.pk)


class StoredFileView(APIView):
    """GET skickar filen (206 för ett byte-intervall), PUT sparar en ny fil från
    multipart-fältet ``file`` och DELETE tar bort en fil i användarens egen mapp."""

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    parser_classes = [MultiPartParser]

    def get_permissions(self):
        if self.request.method == "GET" and self.kwargs["key"].startswith(PUBLIC_PREFIXES):
            return [permissions.AllowAny()]
        return [permissions.IsAuthenticated()]

    def handle_exception(self, exc):
        if isinstance(exc, _NotConfigured):
            return Response({"detail": "Filvolymen är inte konfigurerad."}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return super().handle_exception(exc)

    def get(self, request, key: str):
        try:
            path = _path_for(key)
        except _NotConfigured:
            return _r2_fallback(request, key)
        if path is None:
            return Response({"detail": "Filen finns inte."}, status=status.HTTP_404_NOT_FOUND)
        if not path.is_file():
            return _r2_fallback(request, key)
        size = path.stat().st_size
        try:
            byte_range = _byte_range(request.headers.get("Range", ""), size)
        except ValueError:
            response = HttpResponse(status=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE)
            response["Content-Range"] = f"bytes */{size}"
            return response

        if byte_range is None:
            response = FileResponse(path.open("rb"))
        else:
            start, end = byte_range
            handle = path.open("rb")
            handle.seek(start)
            response = StreamingHttpResponse(
                _read(handle, end - start + 1),
                status=status.HTTP_206_PARTIAL_CONTENT,
                content_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            )
            response["Content-Length"] = str(end - start + 1)
            response["Content-Range"] = f"bytes {start}-{end}/{size}"
        response["Accept-Ranges"] = "bytes"
        # Verso visar PDF:er i en iframe på frontendens sidor; bara de får rama in filen.
        response.xframe_options_exempt = True
        response["Content-Security-Policy"] = "frame-ancestors " + " ".join(settings.CORS_ALLOWED_ORIGINS)
        return response

    def put(self, request, key: str):
        upload = request.FILES.get("file")
        if upload is None:
            return Response({"detail": "Ingen fil skickades."}, status=status.HTTP_400_BAD_REQUEST)
        path = _path_for(key)
        if path is None:
            return Response({"detail": "Ogiltig nyckel."}, status=status.HTTP_400_BAD_REQUEST)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            # Nycklarna är unika; en befintlig fil skrivs aldrig över.
            handle = path.open("xb")
        except FileExistsError:
            return Response({"detail": "Filen finns redan."}, status=status.HTTP_409_CONFLICT)
        try:
            with handle:
                for chunk in upload.chunks():
                    handle.write(chunk)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return Response({"key": key}, status=status.HTTP_201_CREATED)

    def delete(self, request, key: str):
        if not _owns_folder(request.user, key):
            return Response({"detail": "Filen ligger inte i din mapp."}, status=status.HTTP_403_FORBIDDEN)
        path = _path_for(key)
        if path is None or not path.is_file():
            return Response({"detail": "Filen finns inte."}, status=status.HTTP_404_NOT_FOUND)
        os.remove(path)
        return Response(status=status.HTTP_204_NO_CONTENT)
