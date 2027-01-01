"""Uppladdade filer från alla appar, lagrade på serverns volym under
ORIGO_STORAGE_ROOT med samma nyckel som i R2 (``verso/…``, ``tempus/<user>/…``).

Webbläsaren hämtar och laddar upp filerna direkt här, utan omväg via
frontenden; en fil som inte finns på volymen ger 404. Bara mapparna i
UPLOAD_PREFIXES tar emot uppladdningar."""

import logging
import os
import re
from pathlib import Path

import requests
from django.conf import settings
from urllib.parse import quote

from django.http import FileResponse, HttpResponse, StreamingHttpResponse
from rest_framework import permissions, status
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.exceptions import NotFound
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

# Apsis inlägg och Sigishunds startsida är publika; deras filer kan läsas utan
# inloggning (samma prefix som frontendens /api/files).
PUBLIC_PREFIXES = ("apsis/", "sigishund/")
# Mappar som laddas upp till volymen, en fil direkt i mappen: <mapp>/<namn>.
UPLOAD_PREFIXES = ("sigishund/",)

logger = logging.getLogger(__name__)

_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")
_CHUNK = 64 * 1024


class _NotConfigured(Exception):
    pass



# Bilder som tas emot: ändelse -> (Content-Type, kontroll av filens första bytes).
# Filen måste vara det format ändelsen säger, annars sparas den inte.
def _is_heif(head: bytes) -> bool:
    return head[4:8] == b"ftyp" and head[8:12] in {b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"heim", b"heis"}


IMAGE_TYPES = {
    ".jpg": ("image/jpeg", lambda head: head[:3] == b"\xff\xd8\xff"),
    ".jpeg": ("image/jpeg", lambda head: head[:3] == b"\xff\xd8\xff"),
    ".png": ("image/png", lambda head: head[:8] == b"\x89PNG\r\n\x1a\n"),
    ".webp": ("image/webp", lambda head: head[:4] == b"RIFF" and head[8:12] == b"WEBP"),
    ".gif": ("image/gif", lambda head: head[:6] in {b"GIF87a", b"GIF89a"}),
    ".heic": ("image/heic", _is_heif),
    ".heif": ("image/heif", _is_heif),
}


def _image_type(name: str, head: bytes) -> str | None:
    """Bildens Content-Type när filens innehåll är det format ändelsen säger."""
    kind = IMAGE_TYPES.get(Path(name).suffix.lower())
    return kind[0] if kind and kind[1](head) else None


def _valid_key(key: str) -> bool:
    """En nyckel är snedstrecksseparerade namn: inga tomma segment, inga ``.``
    eller ``..``, inga bakåtsnedstreck eller nollbytes. Prövas innan
    behörigheten, som avgörs av nyckelns första segment."""
    if "\\" in key or "\x00" in key:
        return False
    return all(part not in {"", ".", ".."} for part in key.split("/"))


def _path_for(key: str) -> Path | None:
    """Filens sökväg på volymen, eller None om nyckeln inte pekar på exakt den
    filen inom volymen (till exempel via en symbolisk länk)."""
    if not settings.ORIGO_STORAGE_ROOT:
        raise _NotConfigured
    if not _valid_key(key):
        return None
    root = Path(settings.ORIGO_STORAGE_ROOT).resolve()
    path = (root / key).resolve()
    if not path.is_relative_to(root) or path.relative_to(root).as_posix() != key:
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


def _write_failed(path: Path, exc: OSError) -> Response:
    """Svar när filen inte gick att skriva: operativsystemets orsak i svaret,
    sökvägen bara i serverns logg."""
    logger.error("Kunde inte skriva %s på filvolymen: %s", path, exc)
    return Response(
        {"detail": f"Filen kunde inte sparas på filvolymen: {exc.strerror or type(exc).__name__}."},
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )


def _file_headers(response, known) -> None:
    """Huvudena varje fil från volymen skickas med, lokal eller hämtad."""
    response["Content-Disposition"] = "inline" if known else "attachment"
    response["Accept-Ranges"] = "bytes"
    response["X-Content-Type-Options"] = "nosniff"
    # Filen får aldrig köra något eller hämta något, och bara frontendens
    # sidor får rama in den.
    response["Content-Security-Policy"] = "default-src 'none'; frame-ancestors " + " ".join(settings.CORS_ALLOWED_ORIGINS)
    response.xframe_options_exempt = True


def _stream_upstream(upstream):
    with upstream:
        yield from upstream.iter_content(_CHUNK)


def _fallback(key: str, range_header: str) -> HttpResponse | StreamingHttpResponse | None:
    """En publik fil som inte finns på den egna volymen, hämtad från
    ORIGO_STORAGE_FALLBACK_URL och skickad vidare, eller None när den inte är
    satt eller filen inte är publik. Används i utvecklingsmiljön, där databasen
    är kopierad men filerna ligger kvar på produktionens volym.

    Filen skickas vidare i stället för att webbläsaren omdirigeras: sidor som
    läser filen med fetch (t.ex. EXIF) skulle annars stoppas av CORS på
    produktionens server. Ett byte-intervall skickas vidare som det är."""
    base = settings.ORIGO_STORAGE_FALLBACK_URL
    if not base or not key.startswith(PUBLIC_PREFIXES):
        return None
    url = base.rstrip("/") + "/" + "/".join(quote(part) for part in key.split("/"))
    try:
        upstream = requests.get(
            url,
            headers={"Range": range_header} if range_header else {},
            stream=True,
            timeout=(5, 30),
            allow_redirects=False,
        )
    except requests.RequestException as error:
        logger.error("Filen %s kunde inte hämtas från reservvolymen: %s", key, error)
        return Response(
            {"detail": "Filen kunde inte hämtas från reservvolymen."},
            status=status.HTTP_502_BAD_GATEWAY,
        )
    if upstream.status_code not in (200, 206, 416):
        upstream.close()
        if upstream.status_code == 404:
            return Response({"detail": "Filen finns inte."}, status=status.HTTP_404_NOT_FOUND)
        logger.error("Reservvolymen svarade %s för %s.", upstream.status_code, key)
        return Response(
            {"detail": f"Reservvolymen svarade {upstream.status_code}."},
            status=status.HTTP_502_BAD_GATEWAY,
        )

    # Typen bestäms av den egna ändelsen, som för en lokal fil, aldrig av svaret.
    known = IMAGE_TYPES.get(Path(key).suffix.lower())
    content_type = known[0] if known else "application/octet-stream"
    if upstream.status_code == 416:
        upstream.close()
        response = HttpResponse(status=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE)
    else:
        response = StreamingHttpResponse(
            _stream_upstream(upstream), status=upstream.status_code, content_type=content_type
        )
        if "Content-Length" in upstream.headers:
            response["Content-Length"] = upstream.headers["Content-Length"]
    if "Content-Range" in upstream.headers:
        response["Content-Range"] = upstream.headers["Content-Range"]
    _file_headers(response, known)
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

    def initial(self, request, *args, **kwargs):
        # Före inloggning och behörighet: de avgörs av nyckelns första segment,
        # och ett ``..`` får aldrig ta sig förbi dem.
        if not _valid_key(kwargs["key"]):
            raise NotFound("Filen finns inte.")
        super().initial(request, *args, **kwargs)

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
            fetched = _fallback(key, request.headers.get("Range", ""))
            if fetched is None:
                raise
            return fetched
        if path is None:
            return Response({"detail": "Filen finns inte."}, status=status.HTTP_404_NOT_FOUND)
        # stat i stället för is_file: is_file svarar False även när filen finns
        # men inte får läsas, och då ska felet synas som det är.
        try:
            info = path.stat()
            handle = path.open("rb")
        except FileNotFoundError:
            return _fallback(key, request.headers.get("Range", "")) or Response({"detail": "Filen finns inte."}, status=status.HTTP_404_NOT_FOUND)
        except PermissionError:
            # Sökvägen loggas på servern, aldrig i svaret.
            logger.error("Django får inte läsa %s på filvolymen.", path)
            return Response(
                {"detail": "Filen kunde inte läsas från filvolymen."},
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

        # Typen bestäms av den kontrollerade ändelsen, aldrig gissas; allt som
        # inte är en känd bild laddas ner i stället för att visas.
        known = IMAGE_TYPES.get(path.suffix.lower())
        content_type = known[0] if known else "application/octet-stream"
        if byte_range is None:
            response = FileResponse(handle, content_type=content_type)
        else:
            start, end = byte_range
            handle.seek(start)
            response = StreamingHttpResponse(
                _read(handle, end - start + 1),
                status=status.HTTP_206_PARTIAL_CONTENT,
                content_type=content_type,
            )
            response["Content-Length"] = str(end - start + 1)
            response["Content-Range"] = f"bytes {start}-{end}/{size}"
        _file_headers(response, known)
        return response

    def put(self, request, key: str):
        folder, _, name = key.rpartition("/")
        if f"{folder}/" not in UPLOAD_PREFIXES or not name:
            return Response({"detail": "Den mappen tar inte emot uppladdningar."}, status=status.HTTP_403_FORBIDDEN)
        upload = request.FILES.get("file")
        if upload is None:
            return Response({"detail": "Ingen fil skickades."}, status=status.HTTP_400_BAD_REQUEST)
        upload.seek(0)
        head = upload.read(32)
        upload.seek(0)
        if _image_type(name, head) is None:
            return Response(
                {"detail": "Bara bilder kan laddas upp (JPEG, PNG, WebP, GIF eller HEIC)."},
                status=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            )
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
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Nycklarna är unika; en befintlig fil skrivs aldrig över.
            handle = path.open("xb")
        except FileExistsError:
            return Response({"detail": "Filen finns redan."}, status=status.HTTP_409_CONFLICT)
        except OSError as exc:
            return _write_failed(path, exc)
        try:
            with handle:
                for chunk in upload.chunks():
                    handle.write(chunk)
        except OSError as exc:
            path.unlink(missing_ok=True)
            return _write_failed(path, exc)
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
