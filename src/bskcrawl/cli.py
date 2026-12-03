"""Command line interface.

    bskcrawl add HANDLE...        register accounts to watch
    bskcrawl remove HANDLE...     stop watching accounts
    bskcrawl list                 show watched accounts and progress
    bskcrawl run [HANDLE...]      crawl (all registered or the given accounts)
    bskcrawl reset HANDLE         forget progress so everything re-downloads

Exit codes: 0 = success, 1 = one or more errors during the run, 2 = usage.
Designed for crontab; a lock file prevents overlapping runs.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import logging
import sys
from pathlib import Path

from . import __version__
from .bluesky import BlueskyClient
from .config import Config
from .crawler import crawl_all
from .db import Database, normalize_handle, utcnow_iso

log = logging.getLogger("bskcrawl")


class AlreadyLocked(Exception):
    pass


class RunLock:
    """Advisory lock so two cron runs never overlap."""

    def __init__(self, db_path: Path) -> None:
        self.path = db_path.with_name(db_path.name + ".lock")
        self._fh = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.path.open("a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise AlreadyLocked(str(self.path)) from exc
            raise
        self._fh = fh

    def release(self) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None


def _make_client(cfg: Config) -> BlueskyClient:
    return BlueskyClient(cfg.api_host, timeout=cfg.http_timeout, retries=cfg.http_retries)


def cmd_add(db: Database, client: BlueskyClient, handles: list[str]) -> int:
    rc = 0
    for raw in handles:
        handle = normalize_handle(raw)
        try:
            profile = client.get_profile(handle)
        except Exception as exc:  # noqa: BLE001 - report per account, keep going
            log.error("add @%s: %s", handle, exc)
            rc = 1
            continue
        did = profile.get("did")
        display = profile.get("handle", handle)
        db.add_account(display, did)
        log.info("added @%s (%s)", display, did)
    return rc


def cmd_remove(db: Database, handles: list[str]) -> int:
    rc = 0
    for raw in handles:
        handle = normalize_handle(raw)
        if db.remove_account(handle):
            log.info("removed @%s (downloaded history kept)", handle)
        else:
            log.error("remove @%s: not registered", handle)
            rc = 1
    return rc


def cmd_list(db: Database) -> int:
    rows = db.list_accounts()
    if not rows:
        print("no accounts registered — use `bskcrawl add HANDLE`")
        return 0
    header = ("HANDLE", "DID", "LAST RUN", "POSTS", "IMAGES")
    table = [header]
    for row in rows:
        posts, images = db.counts(row["handle"])
        table.append(
            (
                row["handle"],
                (row["did"] or "")[:15] + "…" if row["did"] else "-",
                row["last_run_at"] or "never",
                str(posts),
                str(images),
            )
        )
    widths = [max(len(r[i]) for r in table) for i in range(len(header))]
    for row in table:
        print("  ".join(cell.ljust(w) for cell, w in zip(row, widths)).rstrip())
    return 0


def cmd_reset(db: Database, handle: str) -> int:
    account = db.get_account(handle)
    if account is None:
        log.error("reset @%s: not registered", handle)
        return 1
    handle = account["handle"]
    with db.conn:
        db.conn.execute("DELETE FROM media WHERE account = ?", (handle,))
        db.conn.execute("DELETE FROM posts WHERE account = ?", (handle,))
        db.conn.execute(
            "UPDATE accounts SET last_post_uri = NULL, last_indexed_at = NULL WHERE handle = ?",
            (handle,),
        )
    log.info("reset @%s — next run will re-download everything", handle)
    return 0


def cmd_run(
    db: Database,
    cfg: Config,
    client: BlueskyClient,
    handles: list[str],
    *,
    include_reposts: bool | None,
    no_replies: bool,
    max_pages: int | None,
) -> int:
    overrides: dict = {}
    if include_reposts is not None:
        overrides["include_reposts"] = include_reposts
    if no_replies:
        overrides["include_replies"] = False
    if max_pages is not None:
        overrides["max_pages"] = max_pages

    lock = RunLock(cfg.db_path)
    try:
        lock.acquire()
    except AlreadyLocked:
        log.error("another bskcrawl run is in progress (lock: %s); exiting", lock.path)
        return 1

    try:
        results = crawl_all(db, client, cfg, handles or None, **overrides)
    except KeyError as exc:
        log.error("%s", exc.args[0] if exc.args else exc)
        return 2
    finally:
        lock.release()

    total_posts = sum(r.new_posts for r in results)
    total_images = sum(r.new_images for r in results)
    total_errors = sum(len(r.errors) for r in results)
    for res in results:
        log.info(
            "@%s: %d new post(s), %d new image(s), %d skipped%s",
            res.handle, res.new_posts, res.new_images, res.skipped,
            f", {len(res.errors)} error(s)" if res.errors else "",
        )
    log.info(
        "done: %d account(s), %d new post(s), %d new image(s), %d error(s)",
        len(results), total_posts, total_images, total_errors,
    )
    return 1 if total_errors else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bskcrawl",
        description="Download new images from watched Bluesky accounts (cron-friendly).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config", type=Path, help="path to config.toml")
    parser.add_argument("--db", type=Path, help="SQLite database path (overrides config)")
    parser.add_argument("--root", type=Path, help="download root directory (overrides config)")
    parser.add_argument("--host", help="AppView host (default: public.api.bsky.app)")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    parser.add_argument("-q", "--quiet", action="store_true", help="warnings and errors only")

    sub = parser.add_subparsers(dest="command")

    p_add = sub.add_parser("add", help="register accounts to watch")
    p_add.add_argument("handles", nargs="+", metavar="HANDLE")

    p_remove = sub.add_parser("remove", help="stop watching accounts")
    p_remove.add_argument("handles", nargs="+", metavar="HANDLE")

    sub.add_parser("list", help="show watched accounts and progress")

    p_reset = sub.add_parser("reset", help="forget progress so an account re-downloads")
    p_reset.add_argument("handle", metavar="HANDLE")

    p_run = sub.add_parser("run", help="crawl accounts and download new images")
    p_run.add_argument("handles", nargs="*", metavar="HANDLE",
                       help="specific accounts (default: all registered)")
    p_run.add_argument("--include-reposts", action="store_true", default=None,
                       help="also download images from reposts")
    p_run.add_argument("--no-replies", action="store_true",
                       help="skip the account's replies")
    p_run.add_argument("--max-pages", type=int, help="max API pages per account this run")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    level = logging.WARNING if args.quiet else logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=level,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # httpx logs every request at INFO; too noisy for cron output
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if not args.command:
        build_parser().print_help()
        return 2

    cfg = Config.load(args.config)
    if args.db is not None:
        cfg.db_path = args.db.expanduser()
    if args.root is not None:
        cfg.download_root = args.root.expanduser()
    if args.host:
        cfg.api_host = args.host.rstrip("/")

    db = Database(cfg.db_path)
    needs_client = args.command in ("add", "run")
    client = _make_client(cfg) if needs_client else None
    try:
        if args.command == "add":
            return cmd_add(db, client, args.handles)
        if args.command == "remove":
            return cmd_remove(db, args.handles)
        if args.command == "list":
            return cmd_list(db)
        if args.command == "reset":
            return cmd_reset(db, args.handle)
        if args.command == "run":
            return cmd_run(
                db, cfg, client, args.handles,
                include_reposts=args.include_reposts,
                no_replies=args.no_replies,
                max_pages=args.max_pages,
            )
        return 2
    finally:
        if client is not None:
            client.close()
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
