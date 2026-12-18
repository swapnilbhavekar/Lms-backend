"""Emergent managed object storage — the single file store for the LMS (images, videos, PDFs, …).
Only metadata lives in MongoDB (`files` collection); bytes live in object storage. The storage has no
delete or presigned-URL API, so deletes are soft and every download goes through our access checks."""
import logging
import os
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

STORAGE_BASE = (os.environ.get("INTEGRATION_PROXY_URL") or "").strip() or "https://integrations.emergentagent.com"
STORAGE_URL = STORAGE_BASE.rstrip("/") + "/objstore/api/v1/storage"
APP_PREFIX = "creativewebo-lms"
MAX_UPLOAD_BYTES = 200 * 1024 * 1024  # agreed per-file cap (200 MB); files are stored unmodified
CACHE_DIR = Path(os.environ.get("FILE_CACHE_DIR", "/tmp/lms-file-cache"))  # local read cache for range/seek requests

_storage_key: str | None = None


class StorageError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


async def _init(force: bool = False) -> str:
    global _storage_key
    if _storage_key and not force:
        return _storage_key
    key = os.environ.get("EMERGENT_LLM_KEY")
    if not key:
        raise StorageError(503, "File storage is not configured.")
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(f"{STORAGE_URL}/init", json={"emergent_key": key})
    if resp.status_code != 200:
        logger.error("storage init failed: %s %s", resp.status_code, resp.text[:200])
        raise StorageError(503, "File storage is unavailable right now. Please try again later.")
    _storage_key = resp.json()["storage_key"]
    return _storage_key


def _raise_for(resp: httpx.Response):
    if resp.status_code < 300:
        return
    logger.error("storage error: %s %s", resp.status_code, resp.text[:200])
    if resp.status_code == 439:
        raise StorageError(507, "The storage quota has been reached. Ask an administrator to free up space or raise the quota.")
    if resp.status_code in (402, 403):
        raise StorageError(503, "File storage access is suspended for this account.")
    raise StorageError(502, "File storage request failed. Please try again.")


async def _chunks(file_path: str):
    # AsyncClient needs an async byte stream — a plain file handle raises
    # "Attempted to send an sync request with an AsyncClient instance".
    with open(file_path, "rb") as fh:
        while chunk := fh.read(1024 * 1024):
            yield chunk


async def put_file(path: str, file_path: str, content_type: str) -> dict:
    """Uploads a local file byte-for-byte (streamed, never fully in memory). Retries once with a fresh key on 404."""
    size = os.path.getsize(file_path)
    for attempt in (0, 1):
        key = await _init(force=attempt == 1)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=30)) as client:
                resp = await client.put(f"{STORAGE_URL}/objects/{path}", content=_chunks(file_path),
                                        headers={"X-Storage-Key": key, "Content-Type": content_type, "Content-Length": str(size)})
        except httpx.TimeoutException:
            raise StorageError(504, "The upload to file storage timed out. Please try again.")
        except httpx.HTTPError as exc:
            logger.error("storage upload transport error: %r", exc)
            raise StorageError(502, "Couldn't reach file storage. Please try again.")
        if resp.status_code == 404 and attempt == 0:
            continue
        _raise_for(resp)
        return resp.json()
    raise StorageError(502, "File storage request failed.")


async def cached_copy(file_id: str, path: str) -> Path:
    """Local copy of a stored object (downloaded once) so video seeking can use HTTP Range."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    target = CACHE_DIR / file_id
    if target.exists():
        return target
    tmp = CACHE_DIR / f"{file_id}.part"
    for attempt in (0, 1):
        key = await _init(force=attempt == 1)
        async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=30)) as client:
            async with client.stream("GET", f"{STORAGE_URL}/objects/{path}", headers={"X-Storage-Key": key}) as resp:
                if resp.status_code == 404 and attempt == 0:
                    continue
                if resp.status_code >= 300:
                    await resp.aread()
                    _raise_for(resp)
                with open(tmp, "wb") as out:
                    async for chunk in resp.aiter_bytes(1024 * 1024):
                        out.write(chunk)
        tmp.replace(target)
        return target
    raise StorageError(404, "File not found in storage.")
