"""Client for Runor, Riksantikvarieämbetet's service for Samnordisk
runtextdatabas (Uppsala universitet): the runic inscriptions of a remain.

Runor's web app reads an open JSON API (no key) under
``https://app.raa.se/open/runor/api/``. Verified live:

- ``snrd/editions`` names the database editions; 2020 is the latest.
- ``snrd/map?edition_id=&bbox=w,s,e,n`` lists the inscriptions in a box with
  signum and position (``current`` and ``oldest_known``). Five lie within
  200 m of Alunda kyrka (U 1126-1129, U 1128 twice), so a remain is not
  matched by place.
- ``snrd/inscriptions/{id}?edition_id=`` is one inscription. Its ``uri`` is
  the inscription's id in K-samsök (uu/srdb/<uuid>), where the map finds the
  inscriptions and their remains (see ``ksamsok``); an inscription is found
  here by that uri among those around its point.
- ``runor/relations/images?uri=`` gives RAÄ's pictures of an inscription:
  ``thumbnail_url`` (a PNG of about 50 kB), ``src_url`` (RAÄ's viewer) and
  ``url`` (the original, 9.5 MB for one). No size between exists.
"""

import math
import re
from typing import Any

from django.conf import settings

from origo.services.caching import cache_singleflight
from origo.services.errors import (
    ExternalServiceConfigurationError,
    ExternalServiceError,
    ExternalServiceRateLimitedError,
    raise_for_status,
)

# Half the box searched around a remain, in degrees: about 220 m east-west
# and north-south at 60° N. An inscription's position is its own, a few
# metres from the remain's point.
SEARCH_LON = 0.004
SEARCH_LAT = 0.002
MAX_CANDIDATES = 20
IMAGE_PAGE = 12
INSCRIPTION_ID = re.compile(r"^[0-9a-f-]{36}$")


class RunorConfigurationError(ExternalServiceConfigurationError):
    """Raised when Runor is not configured."""


class RunorAPIError(ExternalServiceError):
    """Raised when Runor cannot answer."""


class RunorRateLimitedError(RunorAPIError, ExternalServiceRateLimitedError):
    """Raised when Runor throttles requests (HTTP 429)."""


def _config() -> dict[str, Any]:
    config = getattr(settings, "RUNOR", {}) or {}
    if not config.get("URL") or not config.get("EDITION"):
        raise RunorConfigurationError("Runor is not configured.")
    return config


def _get(path: str, params: dict[str, Any], config: dict[str, Any]) -> Any:
    import requests

    try:
        response = requests.get(
            f"{config['URL'].rstrip('/')}/{path}",
            params=params,
            headers={"User-Agent": config.get("USER_AGENT", "origo")},
            timeout=float(config.get("TIMEOUT", 20)),
        )
    except requests.RequestException as exc:
        raise RunorAPIError("Could not reach Runor.") from exc
    raise_for_status(response, "Runor", error=RunorAPIError, rate_limited_error=RunorRateLimitedError)
    try:
        return response.json()
    except ValueError as exc:
        raise RunorAPIError("Runor returned an unreadable answer.") from exc


def _seconds(config: dict[str, Any]) -> int:
    return int(config.get("CACHE_SECONDS", 60 * 60 * 24 * 7))


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _signum(record: dict[str, Any]) -> str | None:
    return " ".join(part for part in (_text(record.get("signum1")), _text(record.get("signum2"))) if part) or None


def _language(entry: dict[str, Any]) -> str | None:
    return _text(((entry or {}).get("language") or {}).get("sv"))


def _texts(record: dict[str, Any]) -> list[dict[str, Any]]:
    texts = []
    for runic in record.get("runic_texts") or []:
        texts.append({
            "reading": _text(runic.get("reading")),
            "interpretations": [
                {"language": _language(entry), "text": _text(entry.get("text"))}
                for entry in runic.get("interpretations") or []
                if _text(entry.get("text"))
            ],
            "translations": [
                {"language": _language(entry), "text": _text(entry.get("translation"))}
                for entry in runic.get("translations") or []
                if _text(entry.get("translation"))
            ],
        })
    return [text for text in texts if text["reading"] or text["interpretations"] or text["translations"]]


def _fetch_images(uri: str, config: dict[str, Any]) -> list[dict[str, Any]]:
    images = []
    for image in _get("runor/relations/images", {"uri": uri}, config) or []:
        thumbnail, original = _text(image.get("thumbnail_url")), _text(image.get("url"))
        if not thumbnail or not original:
            continue
        images.append({
            "thumbnail": thumbnail,
            # RAÄ has only the thumbnail and the original (no size between);
            # the original is loaded only when the picture is opened.
            "image": original,
            "url": _text(image.get("src_url")),
            "description": _text(image.get("description")),
            "byline": _text(image.get("byline")),
            "license": _text(image.get("media_license_url")),
        })
    return images


def _all_images(record: dict[str, Any], config: dict[str, Any]) -> list[dict[str, Any]]:
    """Every picture of the inscription, read once and cached. Runor gives
    them all in one answer without paging (verified live: 214 for Sö 101,
    Sigurdsristningen, 150 kB; page/size, offset/limit are ignored), so
    they are paged here (IMAGE_PAGE)."""
    uri = _text(record.get("uri"))
    if not uri:
        return []
    return cache_singleflight(
        f"runor:images:v1:{record.get('inscription_id')}",
        _seconds(config),
        lambda: _fetch_images(uri, config),
    )


def _image_page(images: list[dict[str, Any]], page: int) -> dict[str, Any]:
    pages = max(1, math.ceil(len(images) / IMAGE_PAGE))
    page = min(max(1, page), pages)
    return {
        "images": images[(page - 1) * IMAGE_PAGE : page * IMAGE_PAGE],
        "page": page,
        "pages": pages,
        "count": len(images),
    }


def images_page(inscription_id: str, page: int) -> dict[str, Any] | None:
    """One page of an inscription's pictures, or None for an unknown id."""
    if not INSCRIPTION_ID.match(inscription_id or ""):
        return None
    config = _config()
    record = _fetch_record(inscription_id, config)
    if not isinstance(record, dict) or record.get("inscription_id") != inscription_id:
        return None
    return _image_page(_all_images(record, config), page)


def _inscription(record: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    original = (record.get("original_location") or {}).get("original")
    material = record.get("material") or {}
    return {
        "id": record.get("inscription_id"),
        "signum": _signum(record),
        "artefact": _text(record.get("artefact")),
        "period": _text((record.get("period") or {}).get("sv")),
        "material": _text(material.get("material_free_text")),
        "style": ", ".join(s for s in (_text(p.get("style")) for p in record.get("profile_style") or []) if s) or None,
        "carvers": [name for name in (_text(c.get("name")) for c in record.get("carver") or []) if name],
        "extant": record.get("extant") if isinstance(record.get("extant"), bool) else None,
        "original_place": original if isinstance(original, bool) else None,
        "placement": _text(record.get("placement")),
        "notes": [note for note in (_text(n) for n in record.get("notes") or []) if note],
        "texts": _texts(record),
        # The first page; the rest through images_page.
        "images": _image_page(_all_images(record, config), 1),
    }


def _fetch_record(inscription_id: str, config: dict[str, Any]) -> dict[str, Any]:
    return cache_singleflight(
        f"runor:inscription:v1:{inscription_id}",
        _seconds(config),
        lambda: _get(f"snrd/inscriptions/{inscription_id}", {"edition_id": config["EDITION"]}, config),
    )


def _nearby(lon: float, lat: float, config: dict[str, Any]) -> list[dict[str, Any]]:
    """Runor's inscriptions around a point: inscription_id and uri."""
    bbox = ",".join(f"{v:.6f}" for v in (lon - SEARCH_LON, lat - SEARCH_LAT, lon + SEARCH_LON, lat + SEARCH_LAT))
    return cache_singleflight(
        f"runor:near:v1:{lon:.4f}:{lat:.4f}",
        _seconds(config),
        lambda: _get("snrd/map", {"edition_id": config["EDITION"], "bbox": bbox}, config) or [],
    )


def inscriptions(uris: list[str], lon: float, lat: float) -> list[dict[str, Any]]:
    """The inscriptions with these K-samsök uris (http://kulturarvsdata.se/uu/srdb/<uuid>,
    Runor's ``uri``) found around the point, with texts, facts and RAÄ's
    pictures; [] when Runor has none of them there."""
    if not uris:
        return []
    config = _config()
    wanted = set(uris)
    ids = list(dict.fromkeys(
        item["inscription_id"] for item in _nearby(lon, lat, config)
        if item.get("uri") in wanted and item.get("inscription_id")
    ))
    found = []
    for inscription_id in ids[:MAX_CANDIDATES]:
        record = _fetch_record(inscription_id, config)
        if isinstance(record, dict) and record.get("uri") in wanted:
            found.append(cache_singleflight(
                f"runor:shown:v2:{inscription_id}",
                _seconds(config),
                lambda record=record: _inscription(record, config),
            ))
    return sorted(found, key=lambda i: i["signum"] or "")
