"""Uppladdade filer från alla appar, lagrade på serverns volym under
ORIGO_STORAGE_ROOT med samma nyckel som i R2 (``verso/…``, ``tempus/<user>/…``).

Webbläsaren hämtar filerna direkt här; en fil som inte finns på volymen ger
404. Vilka mappar och filtyper som får laddas upp avgörs i frontendens
upload-route; här kontrolleras bara att nyckeln stannar inom volymen."""

import mimetypes
import os
import re
from pathlib import Path

from django.conf import settings
from django.http import FileResponse, HttpResponse, StreamingHttpResponse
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
        path = _path_for(key)
        if path is None:
            return Response({"detail": "Filen finns inte."}, status=status.HTTP_404_NOT_FOUND)
        # stat i stället för is_file: is_file svarar False även när filen finns
        # men inte får läsas, och då ska felet synas som det är.
        try:
            info = path.stat()
            handle = path.open("rb")
        except FileNotFoundError:
            return Response({"detail": "Filen finns inte."}, status=status.HTTP_404_NOT_FOUND)
        except PermissionError:
            return Response(
                {"detail": f"Django får inte läsa {path} på filvolymen."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        except IsADirectoryError:
            return Response({"detail": "Filen finns inte."}, status=status.HTTP_404_NOT_FOUND)
        size = info.st_size
        try:
            byte_range = _byte_range(request.headers.get("Range", ""), size)
        except ValueError:
            handle.close()
            response = HttpResponse(status=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE)
            response["Content-Range"] = f"bytes */{size}"
            return response

        if byte_range is None:
            response = FileResponse(handle)
        else:
            start, end = byte_range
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
        # Roten är volymens monteringspunkt och skapas aldrig här: saknas den är
        # volymen inte monterad, och en fil som skrevs ändå hamnade på
        # containerns egen disk, som töms vid omstart.
        root = Path(settings.ORIGO_STORAGE_ROOT)
        if not root.is_dir():
            return Response(
                {"detail": f"Filvolymen är inte monterad på {root}."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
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
