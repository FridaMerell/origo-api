"""Lantmäteriet's historical map sheets as map tiles: Häradsekonomiska kartan
(1859-1934), Ekonomiska kartan (1935-1978) and Generalstabskartan (1:100 000,
the open sheets from 1860-1890s).

All are open data on Lantmäteriet's anonymous FTP server
(download-opendata.lantmateriet.se); there is no view service or API for
them. A sheet is a large scanned GeoTIFF, so it is fetched once, the first
time a view needs it, by a background task (``prepare_sheet``) that stores a
small copy on the geodata volume: JPEG-compressed, tiled, with overviews.
Tiles are then cut from those copies on request.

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

import ftplib
import json
import os
import re
import struct
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any, Iterator

from django.conf import settings
from django.core.cache import caches

from origo.services.errors import (
    ExternalServiceConfigurationError,
    ExternalServiceError,
    ExternalServiceTooLargeError,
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
# Same tile zooms as the orthophotos: tile zoom 11 shows at map zoom 12.
MIN_ZOOM = 11
MAX_ZOOM = 17
HALF_WORLD = 20037508.342789244
# How many sheets one view may set to be prepared. A Häradsekonomisk sheet
# is about 12 × 9 km and its scan 80-190 MB; an Ekonomisk sheet 5 × 5 km and
# about 70 MB. More than this in view means: zoom in.
MAX_SHEETS_IN_VIEW = 12
QUEUED_SECONDS = 60 * 60
INDEX_MEMORY: dict[str, Any] = {}
_INDEX_LOCK = threading.Lock()


class SheetConfigurationError(ExternalServiceConfigurationError):
    """Raised when the historical sheets have no FTP host or storage."""


class SheetError(ExternalServiceError):
    """Raised when a sheet cannot be fetched or read."""


class SheetIndexNotReadyError(SheetError):
    """Raised when the sheet index has not been built yet."""


def _config() -> dict[str, Any]:
    config = getattr(settings, "LANTMATERIET_HISTORICAL_SHEETS", {}) or {}
    if not config.get("FTP_HOST") or not config.get("ROOT"):
        raise SheetConfigurationError("Historical map sheets are not configured.")
    return config


def _root() -> Path:
    return Path(_config()["ROOT"])


def _index_path() -> Path:
    return _root() / "index.json"


def sheet_path(series: str, sheet_id: str) -> Path:
    return _root() / series / f"{sheet_id}.tif"


def _failed_path(series: str, sheet_id: str) -> Path:
    return _root() / series / f"{sheet_id}.failed"


# --- FTP ---------------------------------------------------------------------


def _ftp() -> ftplib.FTP:
    config = _config()
    try:
        ftp = ftplib.FTP(config["FTP_HOST"], timeout=float(config.get("TIMEOUT", 60)), encoding="utf-8")
        ftp.login()
    except (OSError, ftplib.Error) as exc:
        raise SheetError("Could not reach Lantmäteriet's FTP server.") from exc
    return ftp


def _names(ftp: ftplib.FTP, directory: str) -> list[str]:
    """The entries of a directory, as bare names."""
    try:
        return [entry.rsplit("/", 1)[-1] for entry in ftp.nlst(directory)]
    except ftplib.Error as exc:
        raise SheetError(f"Lantmäteriet's FTP server could not list {directory}.") from exc


def _download(ftp: ftplib.FTP, remote: str, local: Path) -> None:
    try:
        with open(local, "wb") as file:
            ftp.retrbinary(f"RETR {remote}", file.write)
    except ftplib.Error as exc:
        raise SheetError(f"Lantmäteriet's FTP server could not send {remote}.") from exc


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
            sheets.append(
                {
                    "id": number,
                    "years": years,
                    "path": f"{directory}/{number}/{match[1]}_{match[2]}_0.tif",
                    "corners": [[round(x, 3), round(y, 3)] for x, y in corners],
                    "bbox": _wgs84_bbox("EPSG:3006", [x for x, _ in corners], [y for _, y in corners]),
                }
            )
    return sheets


def _ekonomiska_sheets(ftp: ftplib.FTP) -> list[dict[str, Any]]:
    """One sheet per 5 km cell: its oldest edition, the most historical one."""
    oldest: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}
    for block in _names(ftp, EKONOMISKA_ROOT):
        for name in _names(ftp, f"{EKONOMISKA_ROOT}/{block}"):
            match = EKONOMISKA_NAME.match(name)
            if not match:
                continue
            number, block_letter, digit, sheet_letter, year, extra = match.groups()
            sheet_id = f"{number}{block_letter}{digit}{sheet_letter}"
            west = 1_200_000 + 50_000 * (ord(block_letter) - ord("a")) + 5_000 * (ord(sheet_letter) - ord("a"))
            south = 6_050_000 + 50_000 * int(number) + 5_000 * int(digit)
            order = (int(year), int(extra[1:]) if extra else 0)
            sheet = {
                "id": sheet_id,
                "years": f"19{year}",
                "path": f"{EKONOMISKA_ROOT}/{block}/{name}",
                "bbox": _wgs84_bbox("EPSG:3021", [west, west + 5_000], [south, south + 5_000]),
            }
            if sheet_id not in oldest or order < oldest[sheet_id][0]:
                oldest[sheet_id] = (order, sheet)
    return [sheet for _, sheet in oldest.values()]


def refresh_index() -> dict[str, int]:
    """Read every series' sheets from the FTP server and store the index."""
    ftp = _ftp()
    try:
        index = {
            HARAD: _indexed_sheets(ftp, HARAD_ROOT, HARAD_PARTS),
            EKONOMISKA: _ekonomiska_sheets(ftp),
            GENERALSTAB: _indexed_sheets(ftp, GENERALSTAB_ROOT, GENERALSTAB_PARTS),
        }
    finally:
        ftp.close()
    path = _index_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".index-{uuid.uuid4().hex}.json")
    temporary.write_text(json.dumps(index), "utf-8")
    os.replace(temporary, path)
    return {series: len(sheets) for series, sheets in index.items()}


def _index() -> dict[str, list[dict[str, Any]]]:
    path = _index_path()
    try:
        modified = path.stat().st_mtime
    except FileNotFoundError:
        raise SheetIndexNotReadyError("The sheet index has not been read yet; it is read by a background task.")
    with _INDEX_LOCK:
        if INDEX_MEMORY.get("modified") != modified:
            INDEX_MEMORY.update(modified=modified, index=json.loads(path.read_text("utf-8")))
        return INDEX_MEMORY["index"]


def _sheets_in(series: str, bbox: tuple[float, float, float, float]) -> list[dict[str, Any]]:
    west, south, east, north = bbox
    index = _index()
    if series not in index:
        # An index read before the series was added: read it again.
        raise SheetIndexNotReadyError(f"The sheet index has no {series} yet; it is read by a background task.")
    return [
        sheet
        for sheet in index[series]
        if sheet["bbox"][0] < east and sheet["bbox"][2] > west and sheet["bbox"][1] < north and sheet["bbox"][3] > south
    ]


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

    def corner(vertical: str, horizontal: str) -> tuple[float, float]:
        # vertical side: col = mv · row + cv; horizontal side: row = mh · col + ch
        mv, cv = sides[vertical]
        mh, ch = sides[horizontal]
        col = (mv * ch + cv) / (1 - mv * mh)
        return col, mh * col + ch

    return [corner("left", "top"), corner("right", "top"), corner("right", "bottom"), corner("left", "bottom")]


def _placement(source: Any, series: str, sheet: dict[str, Any]) -> tuple[Any, Any, Any, list | None]:
    """The CRS and transform the copy is written with, the window of the scan
    it holds, and the map frame within that window (None: all of it is map)."""
    from rasterio.control import GroundControlPoint
    from rasterio.crs import CRS
    from rasterio.transform import from_gcps
    from rasterio.windows import Window

    whole = Window(0, 0, source.width, source.height)
    if series in (HARAD, GENERALSTAB):
        if series == HARAD:
            # The scan is the sheet edge to edge.
            window, frame = whole, None
            pixels = [(0, 0), (source.width, 0), (source.width, source.height), (0, source.height)]
        else:
            # Only the map inside the frame is kept; the margin is cut away
            # and what is left of it outside the (slightly turned) frame masked.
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
        return CRS.from_epsg(3006), from_gcps(gcps), window, frame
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


def prepare_sheet(series: str, sheet_id: str) -> bool:
    """Fetch one sheet and store its tiled copy. False when it was already there."""
    target = sheet_path(series, sheet_id)
    if target.exists():
        return False
    sheet = next((s for s in _index().get(series, []) if s["id"] == sheet_id), None)
    if sheet is None:
        raise SheetError(f"No sheet {sheet_id} in {series}.")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
        folder = Path(temporary)
        remote = sheet["path"]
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
        try:
            _write_copy(local, partial, series, sheet)
        except SheetError:
            _failed_path(series, sheet_id).write_text("", "utf-8")
            raise
        os.replace(partial, target)
    return True


# --- Views ---------------------------------------------------------------------


def view_status(series: str, bbox: tuple[float, float, float, float]) -> dict[str, Any]:
    """How many of the view's sheets are ready, and the missing ones queued
    for preparation (each sheet at most once an hour)."""
    from origo.tasks import build_historical_sheet_index, prepare_historical_sheet

    if series not in SERIES:
        raise SheetError(f"Unknown series {series}.")
    cache = caches["geodata"]
    try:
        sheets = _sheets_in(series, bbox)
    except SheetIndexNotReadyError:
        # A new volume has no index yet: read it now, once an hour at most,
        # rather than wait for the monthly refresh.
        if cache.add("kartblad:index-queued", True, timeout=QUEUED_SECONDS):
            build_historical_sheet_index.enqueue()
        raise
    ready = [s for s in sheets if sheet_path(series, s["id"]).exists()]
    failed = [s for s in sheets if _failed_path(series, s["id"]).exists()]
    missing = [s for s in sheets if s not in ready and s not in failed]
    if len(missing) > MAX_SHEETS_IN_VIEW:
        raise ExternalServiceTooLargeError(f"The view holds {len(missing)} sheets that are not ready.")
    for sheet in missing:
        if cache.add(f"kartblad:queued:{series}:{sheet['id']}", True, timeout=QUEUED_SECONDS):
            prepare_historical_sheet.enqueue(series, sheet["id"])
    years = sorted({s["years"] for s in sheets if s["years"]})
    return {
        "total": len(sheets),
        "ready": len(ready),
        "failed": len(failed),
        "preparing": len(missing),
        "years": years,
    }


def _tile_bounds(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    size = 2 * HALF_WORLD / 2**z
    west = -HALF_WORLD + x * size
    north = HALF_WORLD - y * size
    return west, north - size, west + size, north


def _tile_lonlat(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    import math

    n = 2**z

    def lat(row: int) -> float:
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * row / n))))

    return x / n * 360 - 180, lat(y + 1), (x + 1) / n * 360 - 180, lat(y)


def tile(series: str, z: int, x: int, y: int) -> tuple[bytes, bool] | None:
    """A transparent PNG with the series' prepared sheets in the tile, and
    whether every sheet the tile touches was ready (never while the index is
    not read). None for an unknown series or a zoom outside the range."""
    import numpy
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.io import MemoryFile
    from rasterio.transform import from_bounds
    from rasterio.vrt import WarpedVRT

    if series not in SERIES or not MIN_ZOOM <= z <= MAX_ZOOM or not (0 <= x < 2**z and 0 <= y < 2**z):
        return None
    # Until the background task has read the index nothing is known about the
    # tile: it is drawn empty and not cached, and the view's status says why.
    try:
        sheets = _sheets_in(series, _tile_lonlat(z, x, y))
        complete = True
    except SheetIndexNotReadyError:
        sheets = []
        complete = False
    canvas = numpy.zeros((4, TILE_SIZE, TILE_SIZE), dtype="uint8")
    transform = from_bounds(*_tile_bounds(z, x, y), TILE_SIZE, TILE_SIZE)
    for sheet in sheets:
        path = sheet_path(series, sheet["id"])
        if not path.exists():
            complete = complete and _failed_path(series, sheet["id"]).exists()
            continue
        with rasterio.open(path) as source, WarpedVRT(
            source,
            crs="EPSG:3857",
            transform=transform,
            width=TILE_SIZE,
            height=TILE_SIZE,
            resampling=Resampling.bilinear,
            add_alpha=True,
        ) as warped:
            pixels = warped.read()
        inside = pixels[3] > 0
        canvas[:, inside] = pixels[:, inside]
    with MemoryFile() as memory:
        with memory.open(driver="PNG", width=TILE_SIZE, height=TILE_SIZE, count=4, dtype="uint8") as png:
            png.write(canvas)
        return memory.read(), complete
