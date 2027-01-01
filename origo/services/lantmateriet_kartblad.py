"""Lantmäteriet's historical map sheets as map tiles: Häradsekonomiska kartan
(1859-1934), Ekonomiska kartan (1935-1978) and Generalstabskartan (1:100 000,
the open sheets from 1860-1890s).

All are open data on Lantmäteriet's anonymous FTP server
(download-opendata.lantmateriet.se); there is no view service or API for
them. A sheet is a large scanned GeoTIFF. A background task
(``prepare_sheet``) fetches it once and keeps a small copy on the geodata
volume, then cuts the copy into map tiles (WebP, the series' ``MIN_ZOOM``
to its ``MAX_ZOOM``) that are stored beside it. A tile request only reads
those files; nothing is fetched or reprojected while the map is looked at.

The sheets are preloaded around every house (``preload_around``, a daily
task and one when a house is saved). Anywhere else a sheet is fetched on
demand: the view's status queues the editions it shows that are not stored
yet, at most ``MAX_ON_DEMAND`` at a time, so a view zoomed far out queues
nothing until it is zoomed in.

Editions (verified live, December 2026): on the FTP server Ekonomiska
kartan has 2-4 editions of 334 of its 11 573 sheets, one file each;
Häradsekonomiska kartan and Generalstabskartan have one scan a sheet.
Lantmäteriet's archive Historiska kartor has the later editions too
(Borgholm, J243-22: 1874, 1933, 1953; Torslunda, 4G5i: 1942 twice, 1977):
its editions of the FTP server's sheets are added to the index, fetched
from it one request at a time, and placed by the map's frame in the scan
(``_archive_frame``) on the FTP sheet's corners. An edition is the unit
that is stored; a view picks, per sheet, the newest edition not after the
chosen year (else the sheet's oldest).
Ekonomiska kartan's folder Norrlands_inland (double sheets, no world file)
is not read.

How the sheets are placed (verified live):

- Ekonomiska kartan: each scan carries its own georeference (EPSG:3021,
  RT90 2.5 gon V, 1 m a pixel, from its .tfw). For the index, a sheet's place
  follows from its name: ``133_7f1c50_0_b2.tif`` is sheet 1c in the 50 km
  block 7f, mapped in 1950; its south-west corner is
  E 1 200 000 + 50 000·(block letter) + 5 000·(sheet letter),
  N 6 050 000 + 50 000·(block number) + 5 000·(sheet digit), letters counted
  from a = 0. Checked against the .tfw of nine sheets in nine blocks.
- Häradsekonomiska kartan: the scans have no georeference at all. The
  series' sheet index (a shapefile in SWEREF 99 TM, one rotated rectangle per
  sheet) gives the sheet's four corners, and the scan is the sheet edge to
  edge: for sheet J112-61-20 the index rectangle is 11 895 × 8 922 m and the
  scan 5940 × 4455 px, the same 4:3, and the image has no margin. The scan is
  placed by its corners.
- Generalstabskartan: an index like Häradsekonomiska kartan's, and scans
  without georeference, but with the paper's margin around a frame; the
  scan is placed by the frame's corners (see ``_frame_corners``).

The index of every series is built by a background task
(``origo.tasks.refresh_historical_sheet_index``) and kept as a JSON file.
"""

import contextlib
import ftplib
import json
import math
import os
import re
import shutil
import struct
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterator

from django.conf import settings
from django.core.cache import caches

from origo.services.errors import (
    ExternalServiceConfigurationError,
    ExternalServiceError,
)

HARAD = "haradsekonomiska"
EKONOMISKA = "ekonomiska"
GENERALSTAB = "generalstabskartan"
SERIES = (HARAD, EKONOMISKA, GENERALSTAB)

HARAD_ROOT = "/Haradsekonomiska_kartan"
HARAD_PARTS = ("Häradsekonomiska_Kartan_Norra", "Häradsekonomiska_Kartan_Södra")
GENERALSTAB_ROOT = "/Generalstabskartan"
GENERALSTAB_PARTS = ("Generalstabskartan_Norra", "Generalstabskartan_Södra")
EKONOMISKA_ROOT = "/Ekonomiska_kartan"
# 133_<block><sheet><yy>[-n]_0_b2.tif, e.g. 133_7f1c50_0_b2.tif. Scans named
# otherwise (.tiff) have no world file and are left out.
EKONOMISKA_NAME = re.compile(r"^133_(\d+)([a-z])(\d)([a-j])(\d\d)(-\d+)?_0_b2\.tif$")

TILE_SIZE = 512
# The lowest zoom whose tiles are stored; the map shows nothing further out.
# Generalstabskartan, 1:100 000 and 40-50 km a sheet, is looked at further
# out than the others.
MIN_ZOOM = {HARAD: 11, EKONOMISKA: 11, GENERALSTAB: 9}
# The highest zoom whose tiles are stored: past it a tile would only
# enlarge the scan, which the map does itself. A 512 px tile at zoom 15 is
# 1.2 m a pixel on the ground at 60° N: Ekonomiska kartan is scanned at 1 m
# a pixel, Häradsekonomiska kartan at about 2 m (5940 px over 11.9 km);
# Generalstabskartan is 1:100 000, its zoom 13 tile 4.8 m a pixel.
MAX_ZOOM = {HARAD: 15, EKONOMISKA: 15, GENERALSTAB: 13}
HALF_WORLD = 20037508.342789244
WEBP_QUALITY = 82
# The index's layout; an index of another layout is read again. 3: the
# editions from Historiska kartor, Generalstabskartan grouped by sheet.
INDEX_VERSION = 3
# A queued edition is shown as being prepared for at most this long, also
# if the worker never runs the task (it died mid-sheet); then it is queued
# again.
QUEUED_SECONDS = 3 * 60 * 60
# A view's edition is prepared only while a view has shown it this recently:
# the status is asked at most every two minutes while sheets are prepared,
# and a sheet panned past is not fetched.
WANTED_SECONDS = 6 * 60
# After a failed fetch (or another error that may pass: a full disk, too
# little memory) the edition is not queued again for this long.
RETRY_SECONDS = 30 * 60
# A scan that could not be read is tried again after this long: the reading
# may have been improved since.
FAILED_SECONDS = 30 * 24 * 60 * 60
INDEX_QUEUED_SECONDS = 60 * 60
INDEX_BUILDING_KEY = "kartblad:index-building"
# A view queues the editions it shows only when at most this many of them
# are not stored yet: a phone at zoom 12-13 or a desktop at zoom 13 over
# Ekonomiska kartan's 5 km sheets.
MAX_ON_DEMAND = 40
INDEX_MEMORY: dict[str, Any] = {}
_INDEX_LOCK = threading.Lock()


class SheetConfigurationError(ExternalServiceConfigurationError):
    """Raised when the historical sheets have no FTP host or storage."""


class SheetError(ExternalServiceError):
    """Raised when a sheet cannot be fetched or read."""


class SheetIndexNotReadyError(SheetError):
    """Raised when the sheet index has not been built yet."""


class SheetFetchError(SheetError):
    """Raised when Lantmäteriet's FTP server cannot be reached or does not
    send a file: worth trying again later, unlike a scan that cannot be read."""


def _config() -> dict[str, Any]:
    config = getattr(settings, "LANTMATERIET_HISTORICAL_SHEETS", {}) or {}
    if not config.get("FTP_HOST") or not config.get("ROOT"):
        raise SheetConfigurationError("Historical map sheets are not configured.")
    return config


def _root() -> Path:
    return Path(_config()["ROOT"])


def _index_path() -> Path:
    return _root() / "index.json"


def sheet_path(series: str, edition_id: str) -> Path:
    """The edition's tiled copy of the scan."""
    return _root() / series / f"{edition_id}.tif"


def _failed_path(series: str, edition_id: str) -> Path:
    return _root() / series / f"{edition_id}.failed"


def _tiles_dir(series: str, edition_id: str) -> Path:
    return _root() / series / "tiles" / edition_id


def _done_path(series: str, edition_id: str) -> Path:
    """Written last, when every tile of the edition is stored: how many, and
    from which zoom ("120 9"); written before the lowest zoom was kept, only
    how many, from zoom 11."""
    return _tiles_dir(series, edition_id) / "done"


def is_ready(series: str, edition_id: str) -> bool:
    """Stored with at least one tile and from the series' lowest zoom. Tiles
    stored without any (the sheet placed wrong) or from a higher zoom are cut
    again."""
    try:
        written = _done_path(series, edition_id).read_text("utf-8").split()
    except FileNotFoundError:
        return False
    try:
        count, lowest = int(written[0]), int(written[1]) if len(written) > 1 else 11
    except (IndexError, ValueError):
        return False
    return count > 0 and lowest <= MIN_ZOOM[series]


def _failed(series: str, edition_id: str) -> bool:
    """Marked unreadable within FAILED_SECONDS."""
    try:
        return _failed_path(series, edition_id).stat().st_mtime > time.time() - FAILED_SECONDS
    except FileNotFoundError:
        return False


def _queued_key(series: str, edition_id: str) -> str:
    """Set while the edition is queued: {"queued": when, "wanted": until when
    a view wants it, or None for a preload, which is prepared regardless}."""
    return f"kartblad:queued:{series}:{edition_id}"


def _retry_key(series: str, edition_id: str) -> str:
    return f"kartblad:retry:{series}:{edition_id}"


# --- FTP ---------------------------------------------------------------------


def _ftp() -> ftplib.FTP:
    config = _config()
    try:
        ftp = ftplib.FTP(config["FTP_HOST"], timeout=float(config.get("TIMEOUT", 60)), encoding="utf-8")
        ftp.login()
    except (OSError, ftplib.Error) as exc:
        raise SheetFetchError("Could not reach Lantmäteriet's FTP server.") from exc
    return ftp


def _names(ftp: ftplib.FTP, directory: str) -> list[str]:
    """The entries of a directory, as bare names."""
    try:
        return [entry.rsplit("/", 1)[-1] for entry in ftp.nlst(directory)]
    except (OSError, ftplib.Error) as exc:
        raise SheetFetchError(f"Lantmäteriet's FTP server could not list {directory}.") from exc


def _download(ftp: ftplib.FTP, remote: str, local: Path) -> None:
    try:
        with open(local, "wb") as file:
            ftp.retrbinary(f"RETR {remote}", file.write)
    except (OSError, ftplib.Error) as exc:
        # No empty or half file is left: GDAL would read an empty .TAB
        # beside a scan as its georeference.
        local.unlink(missing_ok=True)
        raise SheetFetchError(f"Lantmäteriet's FTP server could not send {remote}.") from exc


# --- Sheet index ---------------------------------------------------------------


def _dbf_records(data: bytes) -> list[dict[str, str]]:
    """The text fields of a dBASE table (the shapefile's attributes)."""
    count, header_length, record_length = struct.unpack("<IHH", data[4:12])
    fields = []
    for offset in range(32, header_length - 1, 32):
        name = data[offset : offset + 11].split(b"\0")[0].decode("latin-1")
        fields.append((name, data[offset + 16]))
    records = []
    for index in range(count):
        start = header_length + index * record_length + 1  # skip the deletion flag
        record, position = {}, start
        for name, length in fields:
            record[name] = data[position : position + length].decode("utf-8", "replace").strip()
            position += length
        records.append(record)
    return records


def _shp_rings(data: bytes) -> list[list[tuple[float, float]]]:
    """The first ring of every polygon in a shapefile, in file order."""
    rings, offset = [], 100
    while offset + 8 <= len(data):
        content_length = struct.unpack(">i", data[offset + 4 : offset + 8])[0] * 2
        content = data[offset + 8 : offset + 8 + content_length]
        offset += 8 + content_length
        if struct.unpack("<i", content[:4])[0] != 5:  # not a polygon
            rings.append([])
            continue
        parts, points = struct.unpack("<2i", content[36:44])
        ends = list(struct.unpack(f"<{parts}i", content[44 : 44 + 4 * parts])[1:]) + [points]
        base = 44 + 4 * parts
        rings.append([struct.unpack("<2d", content[base + 16 * k : base + 16 * k + 16]) for k in range(ends[0])])
    return rings


def _corners(ring: list[tuple[float, float]]) -> list[tuple[float, float]] | None:
    """North-west, north-east, south-east and south-west corner of a sheet's
    (slightly rotated) rectangle."""
    points = ring[:-1] if len(ring) == 5 and ring[0] == ring[-1] else ring
    if len(points) != 4:
        return None
    nw = min(points, key=lambda p: p[0] - p[1])
    ne = max(points, key=lambda p: p[0] + p[1])
    se = max(points, key=lambda p: p[0] - p[1])
    sw = min(points, key=lambda p: p[0] + p[1])
    return [nw, ne, se, sw] if len({nw, ne, se, sw}) == 4 else None


def _wgs84_bbox(crs: str, xs: list[float], ys: list[float]) -> list[float]:
    from rasterio.warp import transform_bounds

    return [round(value, 6) for value in transform_bounds(crs, "EPSG:4326", min(xs), min(ys), max(xs), max(ys))]


def _indexed_sheets(ftp: ftplib.FTP, root: str, parts: tuple[str, ...]) -> list[dict[str, Any]]:
    """The sheets of a series that comes with a shapefile index per part
    (Häradsekonomiska kartan and Generalstabskartan, verified live: the same
    layout and the same fields, Bladnummer and År)."""
    sheets = []
    for part in parts:
        directory = f"{root}/{part}"
        names = _names(ftp, directory)
        stem = next((name[:-4] for name in names if name.lower().endswith(".shp")), None)
        if stem is None or f"{stem}.dbf" not in names:
            raise SheetError(f"The sheet index of {part} is missing.")
        with tempfile.TemporaryDirectory() as temporary:
            _download(ftp, f"{directory}/{stem}.shp", Path(temporary) / "index.shp")
            _download(ftp, f"{directory}/{stem}.dbf", Path(temporary) / "index.dbf")
            rings = _shp_rings((Path(temporary) / "index.shp").read_bytes())
            records = _dbf_records((Path(temporary) / "index.dbf").read_bytes())
        for record, ring in zip(records, rings):
            number = record.get("Bladnummer", "")
            corners = _corners(ring)
            # J112-61-20 lies in the folder J112-61-20 as 112_61-20_0.tif,
            # J243-92-1 in J243-92-1 as 243_92-1_0.tif.
            match = re.fullmatch(r"J(\d+)-(.+)", number)
            if not corners or not match:
                continue
            years = next((value for key, value in record.items() if re.fullmatch(r"\d{4}(-\d{4})?", value)), "")
            # One scan a sheet on the FTP server (verified live). Häradsekonomiska
            # kartan's number is the sheet's; Generalstabskartan's ends in its
            # print (J243-22-1, the sheet J243-22), whose later prints come
            # from Historiska kartor.
            sheets.append(
                {
                    "id": number,
                    "sheet": number.rsplit("-", 1)[0] if root == GENERALSTAB_ROOT else number,
                    "years": years,
                    "order": [int(years[:4]) if years else 0, 0],
                    "path": f"{directory}/{number}/{match[1]}_{match[2]}_0.tif",
                    "corners": [[round(x, 3), round(y, 3)] for x, y in corners],
                    "bbox": _wgs84_bbox("EPSG:3006", [x for x, _ in corners], [y for _, y in corners]),
                }
            )
    return sheets


def _ekonomiska_sheets(ftp: ftplib.FTP) -> list[dict[str, Any]]:
    """Every edition of every 5 km sheet. An edition's id is the sheet's and
    its year, e.g. 7f1c-1944, or 7f1c-1944-2 for a second print that year."""
    editions = []
    for block in _names(ftp, EKONOMISKA_ROOT):
        for name in _names(ftp, f"{EKONOMISKA_ROOT}/{block}"):
            match = EKONOMISKA_NAME.match(name)
            if not match:
                continue
            number, block_letter, digit, sheet_letter, year, extra = match.groups()
            sheet_id = f"{number}{block_letter}{digit}{sheet_letter}"
            west = 1_200_000 + 50_000 * (ord(block_letter) - ord("a")) + 5_000 * (ord(sheet_letter) - ord("a"))
            south = 6_050_000 + 50_000 * int(number) + 5_000 * int(digit)
            editions.append(
                {
                    "id": f"{sheet_id}-19{year}{extra or ''}",
                    "sheet": sheet_id,
                    "years": f"19{year}",
                    "order": [1900 + int(year), int(extra[1:]) if extra else 0],
                    "path": f"{EKONOMISKA_ROOT}/{block}/{name}",
                    "bbox": _wgs84_bbox("EPSG:3021", [west, west + 5_000], [south, south + 5_000]),
                }
            )
    return editions


# Historiska kartor (verified live, December 2026). Its search takes a
# document id with a wildcard: J133-4Gx* finds every edition in Ekonomiska
# kartan's block 4G (252; J133-4G* finds far more than the block), J133-4G5x*
# its row 5 (27), and J243-* every print of Generalstabskartan's southern
# sheets (281; J243-x* finds none). One answer holds at most ARCHIVE_PAGE
# documents.
ARCHIVE_SERIES = {EKONOMISKA: "Ekonomiska kartan", GENERALSTAB: "Generalstabskartan"}
ARCHIVE_PAGE = 1000
ARCHIVE_PAUSE = 1.0  # seconds between two requests to Historiska kartor
# J133-4G5i42-1: block 4G, sheet 5i, printed 1942, second print that year.
ARCHIVE_EKONOMISKA = re.compile(r"^J133-(\d+)([A-Z])(\d)([a-j])(\d\d)(-\d+)?$")
ARCHIVE_GENERALSTAB = re.compile(r"^(J\d+-\d+)-(\d+)$")


ARCHIVE_TURN_KEY = "kartblad:archive-turn"


@contextlib.contextmanager
def _archive_turn() -> Iterator[None]:
    """One request to Historiska kartor at a time from every worker, with
    ARCHIVE_PAUSE between them; a worker waits its turn."""
    cache = caches["geodata"]
    timeout = float(_config().get("ARCHIVE_TIMEOUT", 120))
    waited_until = time.monotonic() + 2 * timeout + 60
    token = uuid.uuid4().hex
    while not cache.add(ARCHIVE_TURN_KEY, token, timeout=int(timeout) + 30):
        if time.monotonic() > waited_until:
            raise SheetFetchError("Historiska kartor is busy with other requests from here.")
        time.sleep(2)
    try:
        yield
        time.sleep(ARCHIVE_PAUSE)
    finally:
        if cache.get(ARCHIVE_TURN_KEY) == token:
            cache.delete(ARCHIVE_TURN_KEY)


def _archive() -> Any:
    import requests

    session = requests.Session()
    session.headers["User-Agent"] = _config().get("ARCHIVE_USER_AGENT", "origo")
    return session


def _archive_url(path: str) -> str:
    return _config().get("ARCHIVE_URL", "https://historiskakartor.lantmateriet.se").rstrip("/") + path


def _archive_search(session: Any, series: str, pattern: str) -> list[dict[str, str]] | None:
    """The documents whose id matches the pattern, each as its fields (RAKI,
    TRAR, ...); None when they are more than one answer holds."""
    import requests

    body = {"documentgroups": [{"name": ARCHIVE_SERIES[series], "documents": [{"id": pattern}]}], "scanned": True}
    try:
        with _archive_turn():
            response = session.post(
                _archive_url("/data/search-service/RAK/metadata/searchbody"),
                params={"firstMatch": 1, "pageSize": ARCHIVE_PAGE},
                json=body,
                timeout=_config().get("ARCHIVE_TIMEOUT", 120),
            )
        response.raise_for_status()
        answer = response.json()
    except (requests.RequestException, ValueError) as error:
        raise SheetFetchError(f"Historiska kartor did not answer the search {pattern}: {error}") from error
    if answer.get("totalMatches", 0) > len(answer.get("documents") or []):
        return None
    return [
        {field["name"]: field.get("text", "") for field in document.get("paragraphs", [])}
        for document in answer.get("documents") or []
    ]


def _archive_documents(session: Any, series: str, prefix: str, depth: int = 0) -> list[dict[str, str]]:
    """Every document whose id begins with the prefix; a prefix with more
    than one answer holds is asked a digit further in (a block's rows)."""
    found = _archive_search(session, series, f"{prefix}x*")
    if found is not None:
        return found
    if depth >= 2:
        raise SheetError(f"Historiska kartor has more than {ARCHIVE_PAGE} documents {prefix}*.")
    documents = []
    for digit in "0123456789":
        documents.extend(_archive_documents(session, series, prefix + digit, depth + 1))
    return documents


def _archive_year(fields: dict[str, str]) -> int | None:
    """The year printed; some prints have only the map's date (J243-101-1)."""
    for name in ("TRAR", "DAAR", "BFAR"):
        match = re.match(r"\d{4}", fields.get(name, ""))
        if match:
            return int(match[0])
    return None


def _archive_editions(index: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """The editions Historiska kartor has and the FTP server has not, of the
    sheets the FTP server has: their place is the FTP sheet's."""
    session = _archive()
    found: dict[str, list[dict[str, Any]]] = {EKONOMISKA: [], GENERALSTAB: []}
    known = {series: {edition["id"] for edition in index[series]} for series in found}

    blocks = sorted({re.match(r"\d+[a-z]", edition["sheet"])[0].upper() for edition in index[EKONOMISKA]})
    for block in blocks:
        for fields in _archive_documents(session, EKONOMISKA, f"J133-{block}"):
            match = ARCHIVE_EKONOMISKA.match(fields.get("RAKI", ""))
            if not match:
                continue
            number, block_letter, digit, sheet_letter, yy, extra = match.groups()
            sheet_id = f"{number}{block_letter.lower()}{digit}{sheet_letter}"
            edition_id = f"{sheet_id}-19{yy}{extra or ''}"
            if edition_id in known[EKONOMISKA]:
                continue
            known[EKONOMISKA].add(edition_id)
            west = 1_200_000 + 50_000 * (ord(block_letter.lower()) - ord("a")) + 5_000 * (ord(sheet_letter) - ord("a"))
            south = 6_050_000 + 50_000 * int(number) + 5_000 * int(digit)
            found[EKONOMISKA].append(
                {
                    "id": edition_id,
                    "sheet": sheet_id,
                    "years": f"19{yy}",
                    "order": [1900 + int(yy), int(extra[1:]) if extra else 0],
                    "source": "archive",
                    "document": fields["RAKI"],
                    "crs": 3021,
                    "corners": [[west, south + 5_000], [west + 5_000, south + 5_000], [west + 5_000, south], [west, south]],
                    "bbox": _wgs84_bbox("EPSG:3021", [west, west + 5_000], [south, south + 5_000]),
                }
            )

    sheets = {edition["sheet"]: edition for edition in index[GENERALSTAB]}
    for prefix in sorted({sheet.split("-")[0] for sheet in sheets}):
        documents = _archive_search(session, GENERALSTAB, f"{prefix}-*")
        if documents is None:
            raise SheetError(f"Historiska kartor has more than {ARCHIVE_PAGE} documents {prefix}-*.")
        for fields in documents:
            match = ARCHIVE_GENERALSTAB.match(fields.get("RAKI", ""))
            year = _archive_year(fields)
            if not match or match[1] not in sheets or year is None or match[0] in known[GENERALSTAB]:
                continue
            known[GENERALSTAB].add(match[0])
            sheet = sheets[match[1]]
            found[GENERALSTAB].append(
                {
                    "id": match[0],
                    "sheet": match[1],
                    "years": str(year),
                    "order": [year, int(match[2])],
                    "source": "archive",
                    "document": match[0],
                    "crs": 3006,
                    "corners": sheet["corners"],
                    "bbox": sheet["bbox"],
                }
            )
    return found


def refresh_index() -> dict[str, int] | None:
    """Read every series' editions from the FTP server and store the index.
    None, reading nothing, while another task reads it: it is read by one
    task at a time (the monthly chain, the map's build, a preload)."""
    cache = caches["geodata"]
    if not cache.add(INDEX_BUILDING_KEY, True, timeout=INDEX_QUEUED_SECONDS):
        return None
    try:
        return _read_index()
    finally:
        cache.delete(INDEX_BUILDING_KEY)


def _read_index() -> dict[str, int]:
    ftp = _ftp()
    try:
        index: dict[str, Any] = {
            HARAD: _indexed_sheets(ftp, HARAD_ROOT, HARAD_PARTS),
            EKONOMISKA: _ekonomiska_sheets(ftp),
            GENERALSTAB: _indexed_sheets(ftp, GENERALSTAB_ROOT, GENERALSTAB_PARTS),
        }
    finally:
        ftp.close()
    for series, editions in _archive_editions(index).items():
        index[series].extend(editions)
    for editions in index.values():
        editions.sort(key=lambda edition: (edition["sheet"], edition["order"]))
    index["version"] = INDEX_VERSION
    path = _index_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".index-{uuid.uuid4().hex}.json")
    temporary.write_text(json.dumps(index), "utf-8")
    os.replace(temporary, path)
    return {series: len(index[series]) for series in SERIES}


def _index() -> dict[str, list[dict[str, Any]]]:
    path = _index_path()
    try:
        modified = path.stat().st_mtime
    except FileNotFoundError:
        raise SheetIndexNotReadyError("The sheet index has not been read yet; it is read by a background task.")
    with _INDEX_LOCK:
        if INDEX_MEMORY.get("modified") != modified:
            INDEX_MEMORY.update(modified=modified, index=json.loads(path.read_text("utf-8")))
        index = INDEX_MEMORY["index"]
    if index.get("version") != INDEX_VERSION or any(series not in index for series in SERIES):
        # An index of an older layout (one edition a sheet): read it again.
        raise SheetIndexNotReadyError("The sheet index has an old layout; it is read again by a background task.")
    return index


def _editions_in(series: str, bbox: tuple[float, float, float, float]) -> list[dict[str, Any]]:
    """Every edition of every sheet that overlaps the WGS 84 box."""
    west, south, east, north = bbox
    return [
        edition
        for edition in _index()[series]
        if edition["bbox"][0] < east and edition["bbox"][2] > west and edition["bbox"][1] < north and edition["bbox"][3] > south
    ]


def _chosen(editions: list[dict[str, Any]], year: int | None) -> list[dict[str, Any]]:
    """Per sheet the newest edition not after the year, else its oldest; the
    oldest without a year. The index keeps a sheet's editions oldest first."""
    by_sheet: dict[str, list[dict[str, Any]]] = {}
    for edition in editions:
        by_sheet.setdefault(edition["sheet"], []).append(edition)
    chosen = []
    for sheet_editions in by_sheet.values():
        earlier = [e for e in sheet_editions if year is not None and e["order"][0] <= year]
        chosen.append(earlier[-1] if earlier else sheet_editions[0])
    return chosen


def _edition(series: str, edition_id: str) -> dict[str, Any]:
    """An edition by its id; a bare sheet id, as tasks queued before the
    editions were kept carry it, means the sheet's oldest edition."""
    editions = _index().get(series, [])
    found = next((e for e in editions if e["id"] == edition_id), None)
    found = found or next((e for e in editions if e["sheet"] == edition_id), None)
    if found is None:
        raise SheetError(f"No sheet {edition_id} in {series}.")
    return found


# --- Preparing a sheet -------------------------------------------------------------


# Generalstabskartan's frame (verified live on sheet J243-92-1, Östhammar
# 1880): the scan holds the paper's margin, a thick outer frame, and inside
# it two thin lines with the degree scale between them; the map begins at the
# second thin line. That line is the sheet's index rectangle: placed by it,
# the churches of Films, Valö, Alunda and Öregrund fall 15-30 px (150-300 m,
# the map's own accuracy) from their symbols, the outer frame and the first
# thin line 40-80 px. The scan is 1.22 wide for 1 high and the rectangle
# 1.333, so the frame must be found in the scan; its sides are fitted
# straight from samples along each edge.
FRAME_SAMPLES = 10
# Rows averaged in one sample: few enough that a thin line in the slightly
# turned scan stays sharp (over 420 rows it fades to gray 160-165).
FRAME_SAMPLE_ROWS = 40
FRAME_SEARCH = 0.2  # how deep into the scan, from each edge, the frame is sought
FRAME_DARK = 100  # the thick frame, gray 50-60 in the scan
FRAME_EDGE = 6  # the thick frame's soft inner edge (gray 150) is skipped
# A thin line is this much darker than the paper around it (the light side
# of FRAME_LINE_SURROUNDING pixels on each side). A fixed gray does not do: the
# northern sheets' yellowed paper is itself gray 155-160 (sheet J242-46-1,
# Frostviken), the lines 128-150.
FRAME_LINE_STRONG = 42
FRAME_LINE_SURROUNDING = 15
FRAME_LINE_GAP = (11, 30)  # pixels between the two thin lines (13-18 seen)
FRAME_TOLERANCE = 3  # pixels a sample may stray from its side's fitted line


def _frame_side(profiles: Any) -> list[float | None]:
    """Where the second thin line lies in each sample, counted from the edge.
    profiles: one row per sample, gray from the scan's edge inward."""
    import numpy

    found: list[float | None] = []
    for profile in profiles:
        dark = numpy.flatnonzero(profile < FRAME_DARK)
        if not dark.size:
            found.append(None)
            continue
        # The thick frame's inner edge: the end of the first dark run.
        end = int(dark[0])
        while end + 1 < len(profile) and profile[end + 1] < FRAME_DARK:
            end += 1
        first = end + FRAME_EDGE
        span = profile[first : first + 150 + 2 * FRAME_LINE_SURROUNDING]
        if len(span) <= 2 * FRAME_LINE_SURROUNDING:
            found.append(None)
            continue
        # The paper is the light side of the surroundings: where dark map
        # (mountains) reaches the second line, a median would be dark too.
        paper = numpy.percentile(
            numpy.lib.stride_tricks.sliding_window_view(span, 2 * FRAME_LINE_SURROUNDING + 1), 80, axis=1
        )
        centre = span[FRAME_LINE_SURROUNDING : FRAME_LINE_SURROUNDING + len(paper)]
        contrast = paper - centre
        offset = first + FRAME_LINE_SURROUNDING
        # The first line is the first one this dark; the second the darkest
        # line at the gap after it. Faint specks of the yellowed paper lie
        # between them (sheet J242-46-1: contrast 20-40 against 45-80).
        strong = numpy.flatnonzero(contrast > FRAME_LINE_STRONG)
        if not strong.size:
            found.append(None)
            continue
        line_a = int(strong[0])
        low, high = line_a + FRAME_LINE_GAP[0], min(line_a + FRAME_LINE_GAP[1] + 1, len(contrast))
        if low >= high:
            found.append(None)
            continue
        line_b = low + int(numpy.argmax(contrast[low:high]))
        found.append(float(line_b + offset) if contrast[line_b] > FRAME_LINE_STRONG else None)
    return found


def _fit_side(along: list[float], position: list[float | None], sheet_id: str) -> tuple[float, float]:
    """position = slope · along + offset, fitted without stray samples."""
    import numpy

    points = [(a, p) for a, p in zip(along, position) if p is not None]
    if len(points) < FRAME_SAMPLES * 0.6:
        raise SheetError(f"The frame of sheet {sheet_id} was not found.")
    xs = numpy.array([a for a, _ in points])
    ys = numpy.array([p for _, p in points])
    slope, offset = numpy.polyfit(xs, ys, 1)
    keep = numpy.abs(ys - (slope * xs + offset)) <= FRAME_TOLERANCE
    if keep.sum() < FRAME_SAMPLES * 0.6:
        raise SheetError(f"The frame of sheet {sheet_id} is not straight.")
    slope, offset = numpy.polyfit(xs[keep], ys[keep], 1)
    return float(slope), float(offset)


def _frame_corners(source: Any, sheet_id: str) -> list[tuple[float, float]]:
    """The map frame's north-west, north-east, south-east and south-west
    corner in the scan, in pixels (column, row)."""
    import numpy
    from rasterio.windows import Window

    width, height = source.width, source.height

    def gray(window: Any) -> Any:
        return source.read([1, 2, 3], window=window).astype("uint16").sum(axis=0) / 3

    sides = {}
    for side in ("left", "right", "top", "bottom"):
        vertical = side in ("left", "right")
        length, depth = (height, width) if vertical else (width, height)
        reach = int(depth * FRAME_SEARCH)
        start = depth - reach if side in ("right", "bottom") else 0
        window = Window(start, 0, reach, height) if vertical else Window(0, start, width, reach)
        strip = gray(window)
        if not vertical:
            strip = strip.T  # rows along the edge, columns inward
        if side in ("right", "bottom"):
            strip = strip[:, ::-1]  # count from the scan's edge inward
        # The frame begins about 16 % in from the scan's corners (J242-46-1).
        along = [float(a) for a in numpy.linspace(length * 0.25, length * 0.75, FRAME_SAMPLES).astype(int)]
        half = FRAME_SAMPLE_ROWS // 2
        profiles = [strip[int(a) - half : int(a) + half].mean(axis=0) for a in along]
        found = _frame_side(profiles)
        if side in ("right", "bottom"):
            found = [None if p is None else depth - 1 - p for p in found]
        sides[side] = _fit_side(along, found, sheet_id)

    return _where_sides_meet(sides)


def _where_sides_meet(sides: dict[str, tuple[float, float]]) -> list[tuple[float, float]]:
    """The north-west, north-east, south-east and south-west corner where a
    frame's four sides meet, in pixels (column, row). A vertical side is
    col = m · row + c, a horizontal one row = m · col + c."""

    def corner(vertical: str, horizontal: str) -> tuple[float, float]:
        mv, cv = sides[vertical]
        mh, ch = sides[horizontal]
        col = (mv * ch + cv) / (1 - mv * mh)
        return col, mh * col + ch

    return [corner("left", "top"), corner("right", "top"), corner("right", "bottom"), corner("left", "bottom")]


# Scans from Historiska kartor (verified on four, December 2026: Ekonomiska
# kartan 4G5i42-1 and 4G5i77, Generalstabskartan J243-22-1 and J243-22-6)
# show the whole paper: the map, a frame or two, coordinate bands, a legend
# beside the map on some editions, the margin. The map's side is where the
# drawing begins: a straight line with a sheet of map on its inner side and
# paper (a band, labels, the margin) on its outer one. It is a thin line on
# Ekonomiska kartan, the inner edge of a thick frame on Generalstabskartan,
# or the edge of the aerial photograph on the 1940s Ekonomiska kartan. Which
# of the straight lines found is the map is settled by the sheet's shape:
# later editions cover the same sheet (Borgholm 1874 and 1933: 59.4 by
# 44.5 km, 1.33 wide for 1 high, as the index rectangle), also where the map
# is printed beyond it (Öland's coast east of the sheet's right side).
ARCHIVE_SAMPLES = 16
# A side is sought from 10 to 90 % along the edge and taken through at least
# 40 % of the samples: where the map is printed beyond the sheet (Öland's
# north coast on Borgholm), its side is drawn only along part of the edge.
ARCHIVE_ALONG = (0.1, 0.9)
ARCHIVE_SUPPORT = 0.4
ARCHIVE_SAMPLE_ROWS = 48  # rows in one sample: few enough that a slightly turned line stays in a pixel
ARCHIVE_SEARCH = 0.25  # how deep into the scan, from each edge, the map's side is sought
ARCHIVE_INK = 28  # a pixel this far from the paper's colour in any channel is drawn on
ARCHIVE_LINE = 45  # a line is this much darker than the paper in every row of a sample
ARCHIVE_GAP = 4  # pixels skipped beside a line (its blurred edge) before its sides are weighed
ARCHIVE_BAND = 0.006  # the width over which the drawing's edge is smoothed, as a share of the scan's side
# The band weighed on each side of a line: narrower than the gap between a
# frame's two lines (17 px on Borgholm 1874), so that the inner line is not
# taken for map seen from the outer one.
ARCHIVE_WEIGH = 0.0015
ARCHIVE_TOLERANCE = 3  # pixels a sample may stray from a side's fitted line
# How far the frame's shape may be from the sheet's: the paper has shrunk
# a little, not evenly (Borgholm 1874: 1.4 %).
ARCHIVE_ASPECT = 0.025
# How far a side's own slope may be from the scan's turn (~0.35°): a side
# drawn along part of the edge is fitted less steadily (0.004 seen).
ARCHIVE_SKEW = 0.006
ARCHIVE_PARALLEL = 0.002  # two lines this close in slope run side by side
ARCHIVE_SIZE = 0.6  # the map is at least this share of the scan's width and height


def _paper(source: Any) -> Any:
    """The paper's colour: the median of the margin, 1-8 % in from each edge,
    without the white the scanner shows around the paper (Borgholm 1874) and
    without what is drawn dark there."""
    import numpy
    from rasterio.windows import Window

    width, height = source.width, source.height
    inner, outer = int(min(width, height) * 0.01), int(min(width, height) * 0.08)
    windows = [
        Window(inner, height // 3, outer - inner, height // 3),
        Window(width - outer, height // 3, outer - inner, height // 3),
        Window(width // 3, inner, width // 3, outer - inner),
        Window(width // 3, height - outer, width // 3, outer - inner),
    ]
    pixels = numpy.concatenate([source.read([1, 2, 3], window=w).reshape(3, -1) for w in windows], axis=1)
    paper = pixels[:, (pixels.min(axis=0) <= 236) & (pixels.max(axis=0) >= 120)]
    return numpy.median(paper if paper.shape[1] >= pixels.shape[1] // 10 else pixels, axis=1)


def _side_candidates(block: Any, paper: Any, band: int) -> list[tuple[int, float]]:
    """Where a map may begin in one sample, counted from the scan's edge, with
    how much more is drawn on its inner side than on its outer one. block:
    (3, rows, depth), depth counted from the scan's edge inward."""
    import numpy

    pixels = block.astype("int16")
    ink = (numpy.abs(pixels - paper[:, None, None]).max(axis=0) > ARCHIVE_INK).mean(axis=0)
    dark = int(paper.max()) - pixels.max(axis=0)
    # A line turned a little in the scan moves a pixel within a sample.
    widened = numpy.maximum(dark, numpy.maximum(numpy.roll(dark, 1, axis=1), numpy.roll(dark, -1, axis=1)))
    line = widened.min(axis=0) > ARCHIVE_LINE
    depth = ink.size
    # (where the map would begin, where its outer side ends, whether it is a line)
    starts: list[tuple[int, int, bool]] = []
    runs = numpy.flatnonzero(numpy.diff(numpy.concatenate([[0], line.astype("int8"), [0]])))
    for begin, end in zip(runs[::2], runs[1::2]):
        # Dark all the way in is a dark map (the fields of Ekonomiska kartan
        # 1977), not a line: its beginning is found as the drawing's edge.
        if end - begin > band:
            continue
        # The widening added a pixel on either side of the line.
        starts.append((int(end) - 1, int(begin) + 1, True))
    # Where the drawing itself begins, without a line: the aerial photograph,
    # a dark map. Not where a line's inner side is: the line is the side.
    smooth = numpy.convolve(ink, numpy.ones(band) / band, mode="same")
    lines = [start for start, _, _ in starts]
    for edge in numpy.flatnonzero((smooth[:-1] < 0.5) & (smooth[1:] >= 0.5)) + 1:
        if not any(abs(edge - start) <= band for start in lines):
            starts.append((int(edge), int(edge), False))
    found = []
    weigh = max(int(band * ARCHIVE_WEIGH / ARCHIVE_BAND), 6)
    for start, outer, is_line in starts:
        inside = ink[start + ARCHIVE_GAP : start + ARCHIVE_GAP + weigh]
        outside = ink[max(outer - ARCHIVE_GAP - weigh, 0) : max(outer - ARCHIVE_GAP, 0)]
        # Paper must lie outside: not the scan's own edge.
        if inside.size < weigh or outside.size < weigh:
            continue
        score = float(inside.mean()) - float(outside.mean())
        # A line is kept also where the map inside it is pale (land on
        # Generalstabskartan, the sea): the sheet's shape settles it. An
        # edge of drawing without a line only where the drawing is dense.
        if is_line or score > 0.3:
            found.append((start, max(score, 0.0)))
    return found


def _side_lines(along: list[float], candidates: list[list[tuple[int, float]]]) -> list[tuple[float, float, float, list]]:
    """The straight lines through the samples' candidates: (slope, offset,
    mean score, the samples' points on it), each through at least
    ARCHIVE_SUPPORT of the samples."""
    import numpy

    needed = int(numpy.ceil(len(along) * ARCHIVE_SUPPORT))
    lines: list[tuple[float, float, float, list]] = []
    for i in range(len(along)):
        for j in range(i + len(along) // 3, len(along)):
            for p, _ in candidates[i]:
                for q, _ in candidates[j]:
                    slope = (q - p) / (along[j] - along[i])
                    if abs(slope) > 0.02:
                        continue
                    points, scores = [], []
                    for a, found in zip(along, candidates):
                        expected = p + slope * (a - along[i])
                        near = [(abs(c - expected), c, s) for c, s in found if abs(c - expected) <= ARCHIVE_TOLERANCE]
                        if near:
                            _, c, s = min(near)
                            points.append((a, c))
                            scores.append(s)
                    if len(points) < needed:
                        continue
                    fitted = numpy.polyfit([a for a, _ in points], [c for _, c in points], 1)
                    middle = fitted[0] * along[len(along) // 2] + fitted[1]
                    if any(abs(m * along[len(along) // 2] + c - middle) <= 2 * ARCHIVE_TOLERANCE for m, c, _, _ in lines):
                        continue
                    lines.append((float(fitted[0]), float(fitted[1]), float(numpy.mean(scores)), points))
    return lines


def _archive_frame(source: Any, aspect: float, sheet_id: str) -> list[tuple[float, float]]:
    """The map's north-west, north-east, south-east and south-west corner in
    a scan from Historiska kartor, in pixels (column, row). aspect: the
    sheet's width over its height on the ground."""
    import itertools
    import math

    import numpy
    from rasterio.windows import Window

    width, height = source.width, source.height
    paper = _paper(source)
    lines: dict[str, list[tuple[float, float, float, list]]] = {}
    for side in ("left", "right", "top", "bottom"):
        vertical = side in ("left", "right")
        length, depth = (height, width) if vertical else (width, height)
        reach = int(depth * ARCHIVE_SEARCH)
        start = depth - reach if side in ("right", "bottom") else 0
        window = Window(start, 0, reach, height) if vertical else Window(0, start, width, reach)
        strip = source.read([1, 2, 3], window=window)
        if not vertical:
            strip = strip.transpose(0, 2, 1)  # rows along the edge, columns inward
        if side in ("right", "bottom"):
            strip = strip[:, :, ::-1]  # count from the scan's edge inward
        band = max(int(depth * ARCHIVE_BAND), 8)
        along = [float(a) for a in numpy.linspace(length * ARCHIVE_ALONG[0], length * ARCHIVE_ALONG[1], ARCHIVE_SAMPLES).astype(int)]
        half = ARCHIVE_SAMPLE_ROWS // 2
        candidates = [_side_candidates(strip[:, int(a) - half : int(a) + half], paper, band) for a in along]
        found = _side_lines(along, candidates)
        # Of lines side by side (Generalstabskartan's two thin lines, 17 px
        # apart on Borgholm 1874 and 1933) the map begins at the inner one.
        middle = along[len(along) // 2]
        found = [
            line
            for line in found
            if not any(
                abs(other[0] - line[0]) <= ARCHIVE_PARALLEL
                and 0 < other[0] * middle + other[1] - (line[0] * middle + line[1]) <= band
                for other in found
            )
        ]
        if side in ("right", "bottom"):
            # Counted from the far edge: col = depth - 1 - (m · row + c).
            found = [(-m, depth - 1 - c, s, [(a, depth - 1 - p) for a, p in points]) for m, c, s, points in found]
        # The best of a side: the map's side is among them.
        lines[side] = sorted(found, key=lambda line: -line[2])[:8]
        if not lines[side]:
            raise SheetError(f"No side of the map of sheet {sheet_id} was found on its {side}.")

    best: tuple[float, list[tuple[float, float]]] | None = None
    for left, right, top, bottom in itertools.product(lines["left"], lines["right"], lines["top"], lines["bottom"]):
        # The scan is turned as a whole: a vertical side col = t · row + c, a
        # horizontal one row = -t · col + c. A side's own slope, fitted
        # through a few samples, is less sure than the four together: each
        # side takes the scan's turn, placed through its samples' points.
        turn = float(numpy.median([left[0], right[0], -top[0], -bottom[0]]))
        slopes = {"left": turn, "right": turn, "top": -turn, "bottom": -turn}
        chosen = dict(zip(("left", "right", "top", "bottom"), (left, right, top, bottom)))
        if any(abs(chosen[name][0] - slopes[name]) > ARCHIVE_SKEW for name in chosen):
            continue
        sides = {
            name: (slopes[name], float(numpy.median([p - slopes[name] * a for a, p in points])))
            for name, (_, _, _, points) in chosen.items()
        }
        nw, ne, se, sw = _where_sides_meet(sides)
        across = (math.dist(nw, ne) + math.dist(sw, se)) / 2
        down = (math.dist(nw, sw) + math.dist(ne, se)) / 2
        if across < width * ARCHIVE_SIZE or down < height * ARCHIVE_SIZE:
            continue
        if abs(across / down / aspect - 1) > ARCHIVE_ASPECT:
            continue
        score = left[2] + right[2] + top[2] + bottom[2]
        if best is None or score > best[0]:
            best = (score, [nw, ne, se, sw])
    if best is None:
        raise SheetError(f"No frame of the shape of sheet {sheet_id} was found.")
    return best[1]


def _placement(source: Any, series: str, sheet: dict[str, Any]) -> tuple[Any, Any, Any, list | None]:
    """The CRS and transform the copy is written with, the window of the scan
    it holds, and the map frame within that window (None: all of it is map)."""
    from rasterio.control import GroundControlPoint
    from rasterio.crs import CRS
    from rasterio.transform import from_gcps
    from rasterio.windows import Window

    whole = Window(0, 0, source.width, source.height)
    if series in (HARAD, GENERALSTAB) or sheet.get("source") == "archive":
        if series == HARAD:
            # The scan is the sheet edge to edge.
            window, frame = whole, None
            pixels = [(0, 0), (source.width, 0), (source.width, source.height), (0, source.height)]
        else:
            # Only the map inside the frame is kept; the margin is cut away
            # and what is left of it outside the (slightly turned) frame masked.
            if sheet.get("source") == "archive":
                nw, ne, se, sw = sheet["corners"]
                aspect = (math.dist(nw, ne) + math.dist(sw, se)) / (math.dist(nw, sw) + math.dist(ne, se))
                corners = _archive_frame(source, aspect, sheet["id"])
            else:
                corners = _frame_corners(source, sheet["id"])
            left = max(0, int(min(c for c, _ in corners)))
            top = max(0, int(min(r for _, r in corners)))
            right = min(source.width, int(max(c for c, _ in corners)) + 1)
            bottom = min(source.height, int(max(r for _, r in corners)) + 1)
            window = Window(left, top, right - left, bottom - top)
            pixels = frame = [(c - left, r - top) for c, r in corners]
        gcps = [
            GroundControlPoint(row=row, col=col, x=x, y=y)
            for (col, row), (x, y) in zip(pixels, sheet["corners"])
        ]
        return CRS.from_epsg(sheet.get("crs", 3006)), from_gcps(gcps), window, frame
    if source.transform.is_identity:
        raise SheetError(f"Sheet {sheet['id']} has no georeference.")
    # The world file gives the transform but no CRS: Ekonomiska kartan is RT90.
    return source.crs or CRS.from_epsg(3021), source.transform, whole, None


def _windows(width: int, height: int, rows: int = 512) -> Iterator[Any]:
    from rasterio.windows import Window

    for top in range(0, height, rows):
        yield Window(0, top, width, min(rows, height - top))


def _write_copy(source_path: Path, target: Path, series: str, sheet: dict[str, Any]) -> None:
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.features import rasterize
    from rasterio.windows import Window

    with rasterio.Env(
        COMPRESS_OVERVIEW="JPEG",
        PHOTOMETRIC_OVERVIEW="YCBCR",
        JPEG_QUALITY_OVERVIEW="85",
        GDAL_TIFF_INTERNAL_MASK=True,
    ):
        with rasterio.open(source_path) as source:
            if source.count < 3:
                raise SheetError(f"Sheet {sheet['id']} is not a colour scan.")
            crs, transform, area, frame = _placement(source, series, sheet)
            width, height = int(area.width), int(area.height)
            profile = {
                "driver": "GTiff",
                "width": width,
                "height": height,
                "count": 3,
                "dtype": "uint8",
                "crs": crs,
                "transform": transform,
                "tiled": True,
                "blockxsize": 512,
                "blockysize": 512,
                "compress": "JPEG",
                "photometric": "YCBCR",
                "jpeg_quality": 85,
            }
            with rasterio.open(target, "w", **profile) as copy:
                for window in _windows(width, height):
                    read = Window(area.col_off + window.col_off, area.row_off + window.row_off, window.width, window.height)
                    copy.write(source.read([1, 2, 3], window=read), window=window)
                if frame is not None:
                    # Outside the frame is margin: masked, so tiles leave it transparent.
                    polygon = {"type": "Polygon", "coordinates": [[*frame, frame[0]]]}
                    copy.write_mask(rasterize([(polygon, 255)], out_shape=(height, width), fill=0, dtype="uint8"))
                copy.build_overviews([2, 4, 8, 16, 32], Resampling.average)


# Historiska kartor sends a scan as a PDF holding one JPEG (verified live:
# 6450 × 6146 px for Ekonomiska kartan, 8026 × 6218 for Generalstabskartan);
# for a document it has no scan of, a PDF with its logo (825 × 128).
ARCHIVE_MIN_SIDE = 2000


def _archive_scan(edition: dict[str, Any], local: Path) -> None:
    """Fetch the edition's scan from Historiska kartor as a JPEG file."""
    import requests

    try:
        with _archive_turn():
            response = _archive().get(
                _archive_url("/data/image-service/document.pdf"),
                params={"archive": "rak2", "id": edition["document"]},
                timeout=_config().get("ARCHIVE_TIMEOUT", 120),
            )
        response.raise_for_status()
    except requests.HTTPError as error:
        if error.response is not None and error.response.status_code < 500:
            raise SheetError(f"Historiska kartor has no scan {edition['document']}: {error}") from error
        raise SheetFetchError(f"Historiska kartor did not send {edition['document']}: {error}") from error
    except requests.RequestException as error:
        raise SheetFetchError(f"Historiska kartor did not send {edition['document']}: {error}") from error
    pdf = response.content
    jpegs, at = [], 0
    while (start := pdf.find(b"\xff\xd8\xff", at)) >= 0:
        end = pdf.find(b"endstream", start)
        if end < 0:
            break
        jpegs.append(pdf[start:end].rstrip(b"\r\n"))
        at = end
    if not jpegs:
        raise SheetError(f"The PDF of {edition['document']} holds no image.")
    local.write_bytes(max(jpegs, key=len))

    import rasterio

    try:
        with rasterio.open(local) as source:
            smallest = min(source.width, source.height)
    except rasterio.errors.RasterioError as error:
        raise SheetError(f"The image of {edition['document']} cannot be read: {error}") from error
    if smallest < ARCHIVE_MIN_SIDE:
        raise SheetError(f"Historiska kartor has no scan of {edition['document']} ({smallest} px).")


def _fetch_copy(series: str, edition: dict[str, Any]) -> None:
    """Fetch the edition's scan (from the FTP server, or Historiska kartor)
    and store its tiled copy."""
    target = sheet_path(series, edition["id"])
    target.parent.mkdir(parents=True, exist_ok=True)
    if edition.get("source") == "archive":
        with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
            local = Path(temporary) / "scan.jpg"
            _archive_scan(edition, local)
            partial = Path(temporary) / "copy.tif"
            _write_copy(local, partial, series, edition)
            os.replace(partial, target)
        return
    with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
        folder = Path(temporary)
        remote = edition["path"]
        local = folder / remote.rsplit("/", 1)[1]
        ftp = _ftp()
        try:
            _download(ftp, remote, local)
            if series == EKONOMISKA:
                # The world file sits beside the scan; GDAL reads it from there.
                stem = remote[: -len(".tif")]
                for extension in (".tfw", ".TAB", ".tab"):
                    try:
                        _download(ftp, stem + extension, folder / (local.stem + extension))
                    except SheetError:
                        continue
        finally:
            ftp.close()
        partial = folder / "copy.tif"
        _write_copy(local, partial, series, edition)
        os.replace(partial, target)


def _tile_of(lon: float, lat: float, z: int) -> tuple[int, int]:
    """The tile (x, y) at zoom z that holds a WGS 84 point."""
    n = 2**z
    lat = max(min(lat, 85.0511), -85.0511)
    x = int((lon + 180) / 360 * n)
    y = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
    return min(max(x, 0), n - 1), min(max(y, 0), n - 1)


def _tile_bounds(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    size = 2 * HALF_WORLD / 2**z
    west = -HALF_WORLD + x * size
    north = HALF_WORLD - y * size
    return west, north - size, west + size, north


def _encode(pixels: Any) -> bytes:
    """RGBA pixels (4 × TILE_SIZE × TILE_SIZE) as a WebP image. GDAL writes
    WebP only as a copy of another dataset, so the pixels go through an
    in-memory GeoTIFF."""
    import warnings

    import rasterio.shutil
    from rasterio.errors import NotGeoreferencedWarning
    from rasterio.io import MemoryFile

    with warnings.catch_warnings():
        # A tile is a bare image: its place is its address.
        warnings.simplefilter("ignore", NotGeoreferencedWarning)
        with MemoryFile() as memory, MemoryFile(ext=".webp") as out:
            with memory.open(driver="GTiff", width=TILE_SIZE, height=TILE_SIZE, count=4, dtype="uint8") as dataset:
                dataset.write(pixels)
                rasterio.shutil.copy(dataset, out.name, driver="WEBP", QUALITY=WEBP_QUALITY)
            return out.read()


def _decode(data: bytes) -> Any:
    import warnings

    from rasterio.errors import NotGeoreferencedWarning
    from rasterio.io import MemoryFile

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", NotGeoreferencedWarning)
        with MemoryFile(data) as memory, memory.open() as dataset:
            return dataset.read()


def _write_tiles(series: str, edition: dict[str, Any]) -> int:
    """Cut the edition's copy into tiles and store them; returns how many.
    Tiles the sheet does not reach are not stored. The folder is written
    under another name and renamed when whole, with "done" in it."""
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.transform import from_bounds
    from rasterio.vrt import WarpedVRT

    folder = _tiles_dir(series, edition["id"])
    partial = folder.with_name(f".{folder.name}-{uuid.uuid4().hex}")
    west, south, east, north = edition["bbox"]
    count = 0
    try:
        with rasterio.open(sheet_path(series, edition["id"])) as source:
            for z in range(MIN_ZOOM[series], MAX_ZOOM[series] + 1):
                left, top = _tile_of(west, north, z)
                right, bottom = _tile_of(east, south, z)
                for x in range(left, right + 1):
                    for y in range(top, bottom + 1):
                        with WarpedVRT(
                            source,
                            crs="EPSG:3857",
                            transform=from_bounds(*_tile_bounds(z, x, y), TILE_SIZE, TILE_SIZE),
                            width=TILE_SIZE,
                            height=TILE_SIZE,
                            resampling=Resampling.bilinear,
                            add_alpha=True,
                        ) as warped:
                            pixels = warped.read()
                        if not pixels[3].any():
                            continue
                        path = partial / str(z) / str(x) / f"{y}.webp"
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(_encode(pixels))
                        count += 1
        if not count:
            # Every tile of the sheet's area came out transparent: the copy
            # is not where the index puts the sheet.
            raise SheetError(f"Sheet {edition['id']} gave no map in its area.")
        partial.mkdir(parents=True, exist_ok=True)
        (partial / "done").write_text(f"{count} {MIN_ZOOM[series]}", "utf-8")
        if folder.exists():
            shutil.rmtree(folder)
        os.replace(partial, folder)
    finally:
        shutil.rmtree(partial, ignore_errors=True)
    return count


def prepare_sheet(series: str, edition_id: str, on_demand: bool = False) -> bool:
    """Store one edition's copy and its tiles. False when they were already
    there, or when it was queued by a view (on_demand) that no view shows
    any longer. The scan is fetched only when no copy is stored: a copy kept
    before the editions were (named by the sheet alone, the oldest edition)
    is taken over. A scan that cannot be read is marked failed and tried
    again after FAILED_SECONDS; a failed fetch or another error that may
    pass is tried again after RETRY_SECONDS."""
    edition = _edition(series, edition_id)
    cache = caches["geodata"]
    key = _queued_key(series, edition["id"])
    try:
        if is_ready(series, edition["id"]):
            return False
        if on_demand:
            # Gone when queued too long ago; a preload's entry (wanted None)
            # is prepared regardless; a view's only while one still shows it.
            queued = cache.get(key)
            if not isinstance(queued, dict) or (queued.get("wanted") is not None and queued["wanted"] < time.time()):
                return False
        copy = sheet_path(series, edition["id"])
        legacy = sheet_path(series, edition["sheet"])
        oldest = _index()[series]
        oldest = next(e for e in oldest if e["sheet"] == edition["sheet"])
        if not copy.exists() and legacy != copy and legacy.exists() and oldest["id"] == edition["id"]:
            os.replace(legacy, copy)
        try:
            if not copy.exists():
                _fetch_copy(series, edition)
            _write_tiles(series, edition)
        except SheetError as exc:
            if isinstance(exc, SheetFetchError):
                cache.set(_retry_key(series, edition["id"]), str(exc), timeout=RETRY_SECONDS)
            else:
                # The scan itself: no frame, no georeference, no map.
                path = _failed_path(series, edition["id"])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"{type(exc).__name__}: {exc}", "utf-8")
            raise
        except Exception as exc:
            # A full disk, too little memory, a broken read: may pass.
            cache.set(_retry_key(series, edition["id"]), f"{type(exc).__name__}: {exc}", timeout=RETRY_SECONDS)
            raise
        _failed_path(series, edition["id"]).unlink(missing_ok=True)
        return True
    finally:
        cache.delete(key)


def remove_leftovers(older_than: float = 24 * 60 * 60) -> int:
    """Remove what a task that died mid-sheet left on the volume: a fetch's
    temporary folder beside the copies (tmp…), a tile folder under another
    name (tiles/.…) and an index being written (.index-…). Only what is
    older than a day, so no running task's work. Returns how many."""
    root = _root()
    limit = time.time() - older_than
    leftovers = [*root.glob(".index-*.json")]
    for series in SERIES:
        leftovers += [*(root / series).glob("tmp*"), *(root / series / "tiles").glob(".*")]
    removed = 0
    for path in leftovers:
        try:
            if path.stat().st_mtime > limit:
                continue
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            removed += 1
        except FileNotFoundError:
            continue
    return removed


def _area_around(lon: float, lat: float, metres: float) -> tuple[float, float, float, float]:
    dlat = metres / 111_320
    dlon = metres / (111_320 * max(math.cos(math.radians(lat)), 0.01))
    return lon - dlon, lat - dlat, lon + dlon, lat + dlat


def preload_around(lon: float, lat: float) -> dict[str, int]:
    """Queue every edition of every series around a point that is neither
    stored, failed, waiting to be tried again nor already queued. Returns how
    many were queued per series. Builds the index first when there is none;
    while another task builds it, raises SheetIndexNotReadyError (the task
    tries again later)."""
    from origo.tasks import prepare_historical_sheet

    cache = caches["geodata"]
    try:
        _index()
    except SheetIndexNotReadyError:
        if refresh_index() is None:
            raise
    radius = float(_config().get("PRELOAD_RADIUS_METRES", 10_000))
    area = _area_around(lon, lat, radius)
    queued = {}
    for series in SERIES:
        count = 0
        for edition in _editions_in(series, area):
            edition_id = edition["id"]
            if is_ready(series, edition_id) or _failed(series, edition_id) or cache.get(_retry_key(series, edition_id)):
                continue
            # A preload is prepared regardless of what a view shows.
            entry = {"queued": time.time(), "wanted": None}
            if cache.add(_queued_key(series, edition_id), entry, timeout=QUEUED_SECONDS):
                prepare_historical_sheet.enqueue(series, edition_id)
                count += 1
        queued[series] = count
    return queued


# --- Views ---------------------------------------------------------------------


def view_status(series: str, bbox: tuple[float, float, float, float], year: int | None) -> dict[str, Any]:
    """The state of the editions the view shows for the year: stored,
    failed, waiting to be tried again (retrying) or being prepared. Queues
    the ones not stored yet when they are at most ``MAX_ON_DEMAND``, and
    marks them wanted for ``WANTED_SECONDS``; with more, queues none and
    counts them as too_many, to be zoomed in on. Queues the index when there
    is none (once an hour at most). years: the years of every edition in the
    view, to choose from; stored: when the latest of the stored editions was
    stored, and now: the time here, so the map knows when to read its layer
    again."""
    from origo.tasks import build_historical_sheet_index, prepare_historical_sheet

    if series not in SERIES:
        raise SheetError(f"Unknown series {series}.")
    cache = caches["geodata"]
    try:
        editions = _editions_in(series, bbox)
    except SheetIndexNotReadyError:
        if cache.add("kartblad:index-queued", True, timeout=INDEX_QUEUED_SECONDS):
            build_historical_sheet_index.enqueue()
        raise
    shown = _chosen(editions, year)
    counts = {"ready": 0, "failed": 0, "retrying": 0, "preparing": 0, "too_many": 0}
    stored = 0.0
    unstored = []
    for edition in shown:
        if is_ready(series, edition["id"]):
            counts["ready"] += 1
            stored = max(stored, _done_path(series, edition["id"]).stat().st_mtime)
        elif _failed(series, edition["id"]):
            counts["failed"] += 1
        else:
            unstored.append(edition["id"])
    now = time.time()
    # One read for the whole view: what waits to be tried again, what is queued.
    keys = [_retry_key(series, edition_id) for edition_id in unstored]
    keys += [_queued_key(series, edition_id) for edition_id in unstored]
    found = cache.get_many(keys) if unstored else {}
    missing = [edition_id for edition_id in unstored if _retry_key(series, edition_id) not in found]
    counts["retrying"] = len(unstored) - len(missing)
    if len(missing) > MAX_ON_DEMAND:
        counts["too_many"] = len(missing)
    else:
        for edition_id in missing:
            key = _queued_key(series, edition_id)
            queued = found.get(key)
            if not isinstance(queued, dict) or now - queued.get("queued", 0) > QUEUED_SECONDS:
                # Not queued, or queued so long ago that its task died: queue it.
                if isinstance(queued, dict):
                    cache.delete(key)
                if cache.add(key, {"queued": now, "wanted": now + WANTED_SECONDS}, timeout=QUEUED_SECONDS):
                    prepare_historical_sheet.enqueue(series, edition_id, on_demand=True)
            elif queued.get("wanted") is not None and queued["wanted"] < now + WANTED_SECONDS / 2:
                # Still shown: wanted a while longer. Written only every few
                # minutes, not at every question.
                left = QUEUED_SECONDS - (now - queued["queued"])
                cache.set(key, {**queued, "wanted": now + WANTED_SECONDS}, timeout=max(int(left), 1))
        counts["preparing"] = len(missing)
    return {
        "total": len(shown),
        **counts,
        "years": sorted({e["order"][0] for e in editions if e["order"][0]}),
        "stored": stored,
        "now": now,
    }


def _tile_lonlat(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    n = 2**z

    def lat(row: int) -> float:
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * row / n))))

    return x / n * 360 - 180, lat(y + 1), (x + 1) / n * 360 - 180, lat(y)


_EMPTY: dict[str, bytes] = {}


def _empty() -> bytes:
    if "tile" not in _EMPTY:
        import numpy

        _EMPTY["tile"] = _encode(numpy.zeros((4, TILE_SIZE, TILE_SIZE), dtype="uint8"))
    return _EMPTY["tile"]


def tile(series: str, year: int | None, z: int, x: int, y: int) -> tuple[bytes, bool] | None:
    """A WebP tile of the series as it was in the year, read from the stored
    tiles of the editions it shows, and whether all of them were stored or
    failed (so the tile will not change). One edition's tile is sent as it is
    stored; where sheets meet, their tiles are laid over each other. None
    for an unknown series or a zoom outside the range."""
    if series not in SERIES or not MIN_ZOOM[series] <= z <= MAX_ZOOM[series] or not (0 <= x < 2**z and 0 <= y < 2**z):
        return None
    # Until the index is read nothing is known about the tile: it is sent
    # empty and not cached, and the view's status says why.
    try:
        shown = _chosen(_editions_in(series, _tile_lonlat(z, x, y)), year)
    except SheetIndexNotReadyError:
        return _empty(), False
    complete = True
    stored = []
    for edition in shown:
        if not is_ready(series, edition["id"]):
            complete = complete and _failed(series, edition["id"])
            continue
        path = _tiles_dir(series, edition["id"]) / str(z) / str(x) / f"{y}.webp"
        if path.exists():
            stored.append(path)
    if not stored:
        return _empty(), complete
    if len(stored) == 1:
        return stored[0].read_bytes(), complete
    canvas = _decode(stored[0].read_bytes())
    for path in stored[1:]:
        pixels = _decode(path.read_bytes())
        inside = pixels[3] > 0
        canvas[:, inside] = pixels[:, inside]
    return _encode(canvas), complete
