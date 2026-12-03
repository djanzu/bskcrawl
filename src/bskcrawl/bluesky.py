"""Minimal Bluesky AppView client (public endpoints, no login required).

Uses the unauthenticated ``public.api.bsky.app`` endpoints, which is enough
to read an account's feed and download its media. Retries transient
failures with exponential backoff and honours ``Retry-After`` on 429s.
"""

from __future__ import annotations

import hashlib
import logging
import random
import time
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

import httpx

log = logging.getLogger(__name__)

DEFAULT_HOST = "https://public.api.bsky.app"
USER_AGENT = "bskcrawl/0.1 (+https://github.com/)"


class BlueskyError(RuntimeError):
    """Fatal API failure for a request (after retries)."""


class _Retry(Exception):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def image_extension(url: str, content_type: str | None) -> str:
    """Guess a file extension from a cdn variant url or content type."""
    tail = urlparse(url).path.rsplit("/", 1)[-1]
    if "@" in tail:
        ext = tail.rsplit("@", 1)[-1]
        ext = ext.split("#", 1)[0].split("-", 1)[0].lower()
        if ext in {"jpeg", "jpg", "png", "gif", "webp", "avif", "heic"}:
            return ".jpg" if ext in {"jpeg", "jpg"} else f".{ext}"
    if content_type:
        subtype = content_type.split(";")[0].strip().rsplit("/", 1)[-1].lower()
        if subtype in {"jpeg", "jpg", "png", "gif", "webp", "avif", "heic"}:
            return ".jpg" if subtype in {"jpeg", "jpg"} else f".{subtype}"
    return ".bin"


def extract_images(post: dict[str, Any]) -> list[dict[str, Any]]:
    """Return normalized image views embedded in a post, if any.

    Handles ``app.bsky.embed.images#view`` and the record-with-media
    variant (images nested under ``embed.media``). Each entry is
    ``{url, alt, width, height}``. External embed thumbnails are
    deliberately ignored: they are arbitrary third-party URLs.
    """
    embed = post.get("embed") or {}
    if str(embed.get("$type", "")).endswith("recordWithMedia#view"):
        embed = embed.get("media") or {}
    images = embed.get("images")
    if not isinstance(images, list):
        return []
    result: list[dict[str, Any]] = []
    for img in images:
        if not isinstance(img, dict):
            continue
        # The feed view spells it "fullsize"; be lenient about "full".
        url = img.get("fullsize") or img.get("full")
        if not url:
            continue
        ratio = img.get("aspectRatio") or {}
        result.append(
            {
                "url": url,
                "alt": img.get("alt"),
                "width": ratio.get("width") or img.get("width"),
                "height": ratio.get("height") or img.get("height"),
            }
        )
    return result


class BlueskyClient:
    def __init__(
        self,
        host: str = DEFAULT_HOST,
        *,
        timeout: float = 30.0,
        retries: int = 3,
    ) -> None:
        self._http = httpx.Client(
            base_url=host,
            timeout=timeout,
            headers={"user-agent": USER_AGENT},
            follow_redirects=True,
        )
        self.retries = retries

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "BlueskyClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------------- core

    def _get_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        delay = 1.0
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                resp = self._http.get(path, params=params)
                if resp.status_code == 429 or resp.status_code >= 500:
                    retry_after = resp.headers.get("retry-after")
                    ra = float(retry_after) if retry_after and retry_after.isdigit() else None
                    raise _Retry(f"HTTP {resp.status_code} from {path}", ra)
                resp.raise_for_status()
                return resp.json()
            except (_Retry, httpx.TransportError) as exc:
                last_error = exc
                if attempt >= self.retries:
                    break
                wait = getattr(exc, "retry_after", None) or delay
                wait += random.uniform(0.0, 0.5)
                log.debug(
                    "retrying %s after %.1fs (attempt %d/%d): %s",
                    path, wait, attempt + 1, self.retries, exc,
                )
                time.sleep(wait)
                delay = min(delay * 2, 30.0)
        raise BlueskyError(f"request failed: GET {path}: {last_error}") from last_error

    # --------------------------------------------------------------- endpoints

    def get_profile(self, actor: str) -> dict[str, Any]:
        return self._get_json("/xrpc/app.bsky.actor.getProfile", {"actor": actor})

    def get_author_feed_page(
        self,
        actor: str,
        *,
        filter_: str = "posts_with_media",
        limit: int = 100,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """One page of ``getAuthorFeed`` (newest-first) as a raw dict."""
        params: dict[str, Any] = {
            "actor": actor,
            "limit": min(max(limit, 1), 100),
            "filter": filter_,
        }
        if cursor:
            params["cursor"] = cursor
        return self._get_json("/xrpc/app.bsky.feed.getAuthorFeed", params)

    def iter_author_feed(
        self,
        actor: str,
        *,
        filter_: str = "posts_with_media",
        limit: int = 100,
        max_pages: int = 10,
    ) -> Iterator[dict[str, Any]]:
        """Yield feed items newest-first. The caller may ``break`` early."""
        cursor: str | None = None
        for _page in range(max_pages):
            data = self.get_author_feed_page(
                actor, filter_=filter_, limit=limit, cursor=cursor
            )
            items = data.get("feed") or []
            yield from items
            cursor = data.get("cursor")
            if not cursor or not items:
                return

    # --------------------------------------------------------------- downloads

    def download(self, url: str, dest_base: Path) -> tuple[Path, int, str, str]:
        """Stream ``url`` next to ``dest_base`` atomically.

        ``dest_base`` is the extension-less final path; the extension is
        derived from the URL or, failing that, the response's content
        type (the bsky.app CDN URLs carry no extension).
        Returns ``(final_path, bytes_written, sha256_hex, content_type)``.
        """
        dest_base.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest_base.with_name(dest_base.name + ".part")
        delay = 1.0
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                with self._http.stream("GET", url) as resp:
                    if resp.status_code == 429 or resp.status_code >= 500:
                        retry_after = resp.headers.get("retry-after")
                        ra = float(retry_after) if retry_after and retry_after.isdigit() else None
                        raise _Retry(f"HTTP {resp.status_code} from media server", ra)
                    resp.raise_for_status()
                    content_type = resp.headers.get("content-type", "")
                    digest = hashlib.sha256()
                    size = 0
                    with tmp.open("wb") as fh:
                        for chunk in resp.iter_bytes():
                            fh.write(chunk)
                            digest.update(chunk)
                            size += len(chunk)
                final = dest_base.with_name(
                    dest_base.name + image_extension(url, content_type)
                )
                tmp.replace(final)
                return final, size, digest.hexdigest(), content_type
            except (_Retry, httpx.TransportError, OSError) as exc:
                last_error = exc
                tmp.unlink(missing_ok=True)
                if attempt >= self.retries:
                    break
                wait = (getattr(exc, "retry_after", None) or delay) + random.uniform(0.0, 0.5)
                log.debug("retrying media download %s after %.1fs: %s", url, wait, exc)
                time.sleep(wait)
                delay = min(delay * 2, 30.0)
        raise BlueskyError(f"download failed: {url}: {last_error}") from last_error
