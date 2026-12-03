"""Incremental crawl logic.

For each watched account we walk ``getAuthorFeed`` (newest-first) and stop
as soon as a page consists only of posts already seen in SQLite. Every new
post's embedded images are downloaded into ``<download_root>/<handle>/``.
A post is only marked as processed once all of its images are on disk, so
interrupted runs resume cleanly on the next cron tick.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .bluesky import BlueskyClient, BlueskyError, extract_images
from .config import Config
from .db import Database, normalize_handle

log = logging.getLogger(__name__)

_SAFE_DIR_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


def account_dirname(handle: str, did: str | None) -> str:
    """Filesystem-safe folder name for an account (its handle)."""
    handle = normalize_handle(handle)
    if _SAFE_DIR_RE.match(handle) and ".." not in handle:
        return handle
    fallback = re.sub(r"[^a-zA-Z0-9._-]+", "_", did or "").lower().strip("._-")
    return fallback or "unknown-account"


def _post_stamp(created_at: str | None, indexed_at: str | None) -> str:
    """'20260102-030405' from the post's createdAt (UTC), best effort."""
    for raw in (created_at, indexed_at):
        if not raw:
            continue
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt.strftime("%Y%m%d-%H%M%S")
        except ValueError:
            continue
    return "unknown-time"


@dataclass
class AccountResult:
    handle: str
    new_posts: int = 0
    new_images: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def crawl_account(
    db: Database,
    client: BlueskyClient,
    handle: str,
    cfg: Config,
    *,
    include_replies: bool | None = None,
    include_reposts: bool | None = None,
    max_pages: int | None = None,
) -> AccountResult:
    handle = normalize_handle(handle)
    account = db.get_account(handle)
    if account is None:
        raise KeyError(f"account not registered: {handle}")

    include_replies = cfg.include_replies if include_replies is None else include_replies
    include_reposts = cfg.include_reposts if include_reposts is None else include_reposts
    max_pages = cfg.max_pages if max_pages is None else max_pages

    result = AccountResult(handle=handle)
    account_dir = cfg.download_root / account_dirname(handle, account["did"])
    cursor: str | None = None
    first_item_uri: str | None = None
    first_item_indexed: str | None = None

    for _page_no in range(max_pages):
        try:
            data = client.get_author_feed_page(
                handle,
                filter_="posts_with_media",
                limit=cfg.page_limit,
                cursor=cursor,
            )
        except BlueskyError as exc:
            result.errors.append(f"feed fetch failed: {exc}")
            break
        items = data.get("feed") or []
        cursor = data.get("cursor")

        page_had_unseen = False
        for item in items:
            post = item.get("post") or {}
            uri = post.get("uri")
            if not uri:
                continue
            if db.is_post_processed(uri):
                if first_item_uri is None:
                    first_item_uri = uri
                    first_item_indexed = (
                        post.get("indexedAt")
                        or item.get("indexedAt")
                        or (post.get("record") or {}).get("createdAt")
                    )
                continue
            page_had_unseen = True

            author = (post.get("author") or {}).get("did")
            # Real feedViewPost shape: createdAt lives in post.record,
            # indexedAt in the post view; be lenient about older shapes.
            record = post.get("record") or {}
            created_at = post.get("createdAt") or record.get("createdAt")
            indexed_at = post.get("indexedAt") or item.get("indexedAt") or created_at
            text = post.get("text") or record.get("text")
            if first_item_uri is None:
                first_item_uri = uri
                first_item_indexed = indexed_at
            base = dict(
                uri=uri,
                account=handle,
                author_did=author,
                cid=post.get("cid"),
                created_at=created_at,
                indexed_at=indexed_at,
                text=text,
            )

            is_repost = bool(item.get("repost"))
            # feedViewPost marks replies via `reply` (isReply is a legacy alias)
            is_reply = bool(item.get("reply") or item.get("isReply"))
            if (is_repost and not include_reposts) or (is_reply and not include_replies):
                # Seen, but intentionally not downloaded; recorded so the
                # walk stops here on later runs instead of rescanning.
                db.mark_post_processed(**base)
                result.skipped += 1
                continue

            images = extract_images(post)
            if not images:
                db.mark_post_processed(**base)
                continue

            failure: str | None = None
            for idx, img in enumerate(images):
                if _media_already_have(db, uri, idx):
                    continue
                url = img["url"]
                stamp = _post_stamp(created_at, indexed_at)
                # rkey (post TID) is unique per post; CIDs all start "bafyre"
                # and would collide.
                ident = uri.rsplit("/", 1)[-1][:13]
                dest_base = account_dir / f"{stamp}_{ident}_{idx + 1:02d}"
                try:
                    final, size, sha, _ctype = client.download(url, dest_base)
                except BlueskyError as exc:
                    failure = f"{uri} image {idx + 1}/{len(images)}: {exc}"
                    break
                db.record_media(
                    post_uri=uri,
                    account=handle,
                    idx=idx,
                    url=url,
                    alt=img.get("alt"),
                    width=img.get("width"),
                    height=img.get("height"),
                    path=str(final),
                    size=size,
                    sha256=sha,
                )
                result.new_images += 1

            if failure:
                # Leave the post unprocessed; the next run resumes it.
                result.errors.append(failure)
                continue
            db.mark_post_processed(**base)
            result.new_posts += 1
            log.info(
                "%s: downloaded %d image(s) for %s", handle, len(images), uri.rsplit("/", 1)[-1]
            )

        if not items or not cursor:
            break
        if not page_had_unseen:
            break  # fully caught up with this page

    if first_item_uri and db.is_post_processed(first_item_uri):
        db.set_checkpoint(handle, first_item_uri, first_item_indexed)
    db.set_last_run(handle)
    return result


def _media_already_have(db: Database, post_uri: str, idx: int) -> bool:
    row = db.conn.execute(
        "SELECT path FROM media WHERE post_uri = ? AND idx = ?", (post_uri, idx)
    ).fetchone()
    return row is not None and Path(row["path"]).is_file()


def crawl_all(
    db: Database,
    client: BlueskyClient,
    cfg: Config,
    handles: list[str] | None = None,
    **overrides: Any,
) -> list[AccountResult]:
    if handles:
        targets = [normalize_handle(h) for h in handles]
        known = {row["handle"] for row in db.list_accounts()}
        unknown = [h for h in targets if h not in known]
        if unknown:
            raise KeyError(
                "not registered; add them first: " + ", ".join(unknown)
            )
    else:
        targets = [row["handle"] for row in db.list_accounts()]

    results: list[AccountResult] = []
    for handle in targets:
        log.info("crawling @%s", handle)
        res = crawl_account(db, client, handle, cfg, **overrides)
        for err in res.errors:
            log.error("%s: %s", handle, err)
        results.append(res)
    return results
