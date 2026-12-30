"""Background fetch of one map block from every source (django-tasks)."""

import logging
from datetime import timedelta

from django.utils import timezone
from django_tasks import task

from geodata import storage
from geodata.blocks import Block
from origo.services.caching import bypass_cache
from origo.services.errors import (
    ExternalServiceConfigurationError,
    ExternalServiceError,
    ExternalServiceRateLimitedError,
)

logger = logging.getLogger(__name__)

# Used when a rate-limited service sends no Retry-After header.
DEFAULT_RETRY_AFTER = timedelta(minutes=2)


@task()
def fetch_block(block_id: str) -> None:
    """Fetch every source for one block and store it as the block's next version.

    The block's previous version, if any, stays current until the new one is
    complete; a failed fetch leaves it in place and records the error.
    """
    try:
        with storage.block_lock(block_id):
            _fetch_locked(block_id)
    except storage.BlockBusy:
        logger.info("fetch_block(%s): another worker is fetching it", block_id)


def _fetch_locked(block_id: str) -> None:
    from shapely.geometry import box, mapping

    from tempus.services.locale_sources import SOURCES

    block = Block.from_id(block_id)
    storage.write_state(block_id, status=storage.RUNNING, error="")
    geometry = mapping(box(*block.bbox))
    try:
        with bypass_cache():
            payloads = {source.key: source.fetch(geometry, block.bbox) for source in SOURCES}
    except ExternalServiceRateLimitedError as exc:
        delay = timedelta(seconds=exc.retry_after) if exc.retry_after else DEFAULT_RETRY_AFTER
        storage.write_state(block_id, status=storage.PENDING, error="")
        fetch_block.using(run_after=timezone.now() + delay).enqueue(block_id)
        logger.warning("fetch_block(%s): rate limited, retrying in %s", block_id, delay)
        return
    except (ExternalServiceConfigurationError, ExternalServiceError) as exc:
        storage.write_state(block_id, status=storage.FAILED, error=str(exc))
        logger.warning("fetch_block(%s) failed: %s", block_id, exc)
        return
    except Exception as exc:
        storage.write_state(block_id, status=storage.FAILED, error=f"{type(exc).__name__}: {exc}")
        raise

    version = storage.write_version(block_id, payloads)
    storage.write_state(
        block_id,
        status=storage.READY,
        version=version,
        fetched_at=timezone.now().isoformat(),
        error="",
    )
    storage.remove_old_versions(block_id, version)
    logger.info("fetch_block(%s): stored version %s", block_id, version)
