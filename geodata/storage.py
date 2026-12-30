"""Files on the geodata volume, one directory per map block.

    <ROOT>/blocks/<block id>/state.json          status and current version
    <ROOT>/blocks/<block id>/v<n>/<source>.json.gz  one source's features
    <ROOT>/blocks/<block id>/.lock              held while the block is fetched

A version directory is written complete under a temporary name and then
renamed into place, and state.json is replaced with ``os.replace``, so a
reader never sees half a block. Version directories are never changed after
that: their files can be cached by browsers indefinitely, and a reload writes
``v<n+1>`` beside them.
"""

import gzip
import json
import os
import shutil
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from django.conf import settings
from django.utils import timezone

PENDING = "pending"
RUNNING = "running"
READY = "ready"
FAILED = "failed"

# A lock this old belongs to a worker that died mid-fetch.
STALE_LOCK_SECONDS = 30 * 60


class BlockBusy(Exception):
    """Another worker is already fetching this block."""


def root() -> Path:
    return Path(settings.GEODATA["ROOT"])


def block_dir(block_id: str) -> Path:
    return root() / "blocks" / block_id


def data_file(block_id: str, version: int, source: str) -> Path:
    return block_dir(block_id) / f"v{version}" / f"{source}.json.gz"


def read_state(block_id: str) -> dict[str, Any] | None:
    try:
        return json.loads((block_dir(block_id) / "state.json").read_text("utf-8"))
    except FileNotFoundError:
        return None


def write_state(block_id: str, **changes: Any) -> dict[str, Any]:
    """Merge ``changes`` into the block's state and replace the file atomically."""
    directory = block_dir(block_id)
    directory.mkdir(parents=True, exist_ok=True)
    state = {
        "status": PENDING,
        "version": None,
        "fetched_at": None,
        "error": "",
        **(read_state(block_id) or {}),
        **changes,
        "updated_at": timezone.now().isoformat(),
    }
    temporary = directory / f".state-{uuid.uuid4().hex}.json"
    temporary.write_text(json.dumps(state), "utf-8")
    os.replace(temporary, directory / "state.json")
    return state


@contextmanager
def block_lock(block_id: str) -> Iterator[None]:
    """Hold the block's lock file; raise ``BlockBusy`` if another worker has it."""
    directory = block_dir(block_id)
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / ".lock"
    try:
        if time.time() - lock_path.stat().st_mtime > STALE_LOCK_SECONDS:
            lock_path.unlink(missing_ok=True)
    except FileNotFoundError:
        pass
    try:
        descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise BlockBusy(block_id) from exc
    os.close(descriptor)
    try:
        yield
    finally:
        lock_path.unlink(missing_ok=True)


def write_version(block_id: str, payloads: dict[str, Any]) -> int:
    """Write every source of a newly fetched block as the next version.

    Call while holding ``block_lock``. Returns the new version number; the
    caller records it in state.json once the directory is in place.
    """
    directory = block_dir(block_id)
    current = (read_state(block_id) or {}).get("version") or 0
    existing = [int(path.name[1:]) for path in directory.glob("v*") if path.name[1:].isdigit()]
    version = max([current, *existing]) + 1

    temporary = directory / f".v{version}-{uuid.uuid4().hex}"
    temporary.mkdir(parents=True)
    try:
        for source, payload in payloads.items():
            with gzip.open(temporary / f"{source}.json.gz", "wt", encoding="utf-8") as handle:
                json.dump(payload, handle, separators=(",", ":"))
        os.rename(temporary, directory / f"v{version}")
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return version


def remove_old_versions(block_id: str, current: int) -> None:
    """Keep the current and the previous version; delete everything older.

    The previous version stays until the next reload, so a map opened just
    before a reload can still finish loading the files it asked for.
    """
    directory = block_dir(block_id)
    for path in directory.glob("v*"):
        if path.name[1:].isdigit() and int(path.name[1:]) < current - 1:
            shutil.rmtree(path, ignore_errors=True)
