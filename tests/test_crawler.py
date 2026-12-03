from __future__ import annotations

from pathlib import Path

import pytest

from bskcrawl.bluesky import BlueskyError, extract_images, image_extension
from bskcrawl.config import Config
from bskcrawl.crawler import account_dirname, crawl_account
from bskcrawl.db import Database


class FakeClient:
    """Stands in for BlueskyClient: pages of canned feed items + fake bytes."""

    def __init__(self, pages: list[list[dict]]) -> None:
        self.pages = pages
        self.page_calls = 0
        self.downloads: list[tuple[str, str]] = []
        self.fail_urls: set[str] = set()

    def get_author_feed_page(self, actor, *, filter_, limit, cursor):
        self.page_calls += 1
        idx = int(cursor) if cursor else 0
        if idx >= len(self.pages):
            return {"feed": [], "cursor": None}
        next_cursor = str(idx + 1) if idx + 1 < len(self.pages) else None
        return {"feed": self.pages[idx], "cursor": next_cursor}

    def download(self, url, dest_base: Path):
        if url in self.fail_urls:
            raise BlueskyError(f"simulated failure for {url}")
        dest_base.parent.mkdir(parents=True, exist_ok=True)
        final = dest_base.with_name(dest_base.name + ".jpg")
        final.write_bytes(b"fake-image-bytes!")
        self.downloads.append((url, str(final)))
        return (final, len(b"fake-image-bytes!"), "0" * 64, "image/jpeg")

    def close(self):  # cli closes the client in a finally block
        pass


def item(uri, *, created="2026-01-01T00:00:00.000Z", images=1, repost=False,
         is_reply=False, cid=None, embed_type="view"):
    embed = None
    if images:
        embed = {
            "$type": f"app.bsky.embed.images#{embed_type}",
            "images": [
                {
                    "thumb": f"https://cdn.test/t{uri}-{i}",
                    "fullsize": f"https://cdn.test/f{uri}-{i}",
                    "alt": f"alt {i}",
                    "aspectRatio": {"width": 100, "height": 200},
                }
                for i in range(images)
            ],
        }
        if embed_type == "recordWithMedia":
            embed = {
                "$type": "app.bsky.embed.recordWithMedia#view",
                "record": {"embed": {"$type": "app.bsky.embed.external#view"}},
                "media": embed,
            }
    data = {
        "post": {
            "uri": uri,
            "cid": cid or f"bafyreib{uri.rsplit('/', 1)[-1]}",
            "author": {"did": "did:plc:testdid"},
            "indexedAt": created,
            "text": "hello world",
            "record": {
                "$type": "app.bsky.feed.post",
                "createdAt": created,
                "text": "hello world",
            },
            "embed": embed,
        },
    }
    if repost:
        data["repost"] = {"createdAt": created}
    if is_reply:
        data["reply"] = {"parent": {"uri": "at://x/1"}, "root": {"uri": "at://x/1"}}
    return data


@pytest.fixture
def env(tmp_path):
    db = Database(tmp_path / "state" / "test.db")
    db.add_account("alice.test", "did:plc:testdid")
    cfg = Config(db_path=tmp_path / "state" / "test.db",
                 download_root=tmp_path / "downloads")
    yield db, cfg
    db.close()


def filenames(db, handle):
    rows = db.conn.execute(
        "SELECT path FROM media WHERE account = ? ORDER BY path", (handle,)
    ).fetchall()
    return [Path(r["path"]) for r in rows]


def test_first_run_downloads_all(env):
    db, cfg = env
    client = FakeClient([[item("at://did/post1", images=2), item("at://did/post2", images=1)]])
    res = crawl_account(db, client, "alice.test", cfg)
    assert res.ok
    assert (res.new_posts, res.new_images) == (2, 3)
    files = filenames(db, "alice.test")
    assert len(files) == 3
    # per-account folder named after the handle
    assert all(p.parent == cfg.download_root / "alice.test" for p in files)
    assert all(p.is_file() for p in files)
    # filenames embed post time + cid + index
    assert all(p.name.startswith("20260101-000000_") for p in files)
    # DB bookkeeping
    posts, images = db.counts("alice.test")
    assert (posts, images) == (2, 3)
    acct = db.get_account("alice.test")
    assert acct["last_post_uri"] == "at://did/post1"


def test_second_run_downloads_nothing(env):
    db, cfg = env
    pages = [[item("at://did/post1", images=2), item("at://did/post2", images=1)]]
    c1 = FakeClient(pages)
    crawl_account(db, c1, "alice.test", cfg)
    c2 = FakeClient(pages)
    res = crawl_account(db, c2, "alice.test", cfg)
    assert res.new_posts == 0 and res.new_images == 0
    assert len(c2.downloads) == 0
    assert c2.page_calls == 1  # stopped on the fully-known first page


def test_incremental_only_new(env):
    db, cfg = env
    old = [item("at://did/post2"), item("at://did/post3")]
    crawl_account(db, FakeClient([old]), "alice.test", cfg)
    new_post = item("at://did/post1", created="2026-01-02T10:00:00.000Z", images=2)
    client = FakeClient([[new_post] + old])
    res = crawl_account(db, client, "alice.test", cfg)
    assert (res.new_posts, res.new_images) == (1, 2)
    assert all("post1" in url for url, _ in client.downloads)


def test_pagination_stops_at_fully_known_page(env):
    db, cfg = env
    page2 = [item(f"at://did/old{i}") for i in range(3)]
    crawl_account(db, FakeClient([page2]), "alice.test", cfg)
    page1 = [item("at://did/new1"), item("at://did/new2")]
    client = FakeClient([page1, page2, [item("at://did/never")]])
    res = crawl_account(db, client, "alice.test", cfg)
    assert res.new_posts == 2
    assert client.page_calls == 2  # stopped as soon as page2 came back fully known
    assert all("new" in url for url, _ in client.downloads)


def test_partial_failure_resumes_next_run(env):
    db, cfg = env
    post = item("at://did/post1", images=3)
    client = FakeClient([[post]])
    client.fail_urls = {"https://cdn.test/fat://did/post1-1"}
    res = crawl_account(db, client, "alice.test", cfg)
    assert not res.ok and len(res.errors) == 1
    # image 0 landed; the post is left unprocessed to retry next run
    assert res.new_posts == 0 and res.new_images == 1
    assert not db.is_post_processed("at://did/post1")

    client2 = FakeClient([[post]])
    res2 = crawl_account(db, client2, "alice.test", cfg)
    assert res2.ok
    assert res2.new_posts == 1 and res2.new_images == 2
    # only the missing images 1 and 2 are (re-)downloaded, no duplicates
    assert [url for url, _ in client2.downloads] == [
        "https://cdn.test/fat://did/post1-1",
        "https://cdn.test/fat://did/post1-2",
    ]
    assert len(filenames(db, "alice.test")) == 3


def test_extract_images_real_api_shapes():
    # plain images view, as returned by getAuthorFeed on public.api.bsky.app
    post = {"embed": item("at://did/x", images=2)["post"]["embed"]}
    imgs = extract_images(post)
    assert [i["url"] for i in imgs] == ["https://cdn.test/fat://did/x-0",
                                         "https://cdn.test/fat://did/x-1"]
    assert imgs[0]["alt"] == "alt 0"
    assert (imgs[0]["width"], imgs[0]["height"]) == (100, 200)

    # record-with-media variant: images nested under embed.media
    nested = {"embed": item("at://did/y", images=1, embed_type="recordWithMedia")["post"]["embed"]}
    imgs = extract_images(nested)
    assert len(imgs) == 1 and imgs[0]["url"] == "https://cdn.test/fat://did/y-0"

    # video / external embeds have no images; missing fullsize is skipped
    assert extract_images({"embed": {"$type": "app.bsky.embed.video#view"}}) == []
    assert extract_images({}) == []
    assert extract_images({"embed": {"images": [{"alt": "no url"}]}}) == []


def test_reposts_skipped_but_marked_seen(env):
    db, cfg = env
    pages = [[item("at://did/repost1", repost=True), item("at://did/post1")]]
    res = crawl_account(db, FakeClient(pages), "alice.test", cfg)
    assert (res.new_posts, res.new_images, res.skipped) == (1, 1, 1)
    # second run stops immediately: the repost counts as seen
    client2 = FakeClient(pages)
    res2 = crawl_account(db, client2, "alice.test", cfg)
    assert res2.new_posts == 0 and client2.page_calls == 1
    assert db.is_post_processed("at://did/repost1")


def test_include_reposts_downloads_them(env):
    db, cfg = env
    pages = [[item("at://did/repost1", repost=True)]]
    res = crawl_account(db, FakeClient(pages), "alice.test", cfg, include_reposts=True)
    assert (res.new_posts, res.new_images) == (1, 1)


def test_replies_included_by_default_and_skipped_with_flag(env):
    db, cfg = env
    pages = [[item("at://did/reply1", is_reply=True)]]
    res = crawl_account(db, FakeClient(pages), "alice.test", cfg)
    assert (res.new_posts, res.new_images) == (1, 1)

    db2 = Database(cfg.db_path.parent / "b.db")
    db2.add_account("alice.test")
    cfg2 = Config(db_path=cfg.db_path, download_root=cfg.download_root.parent / "d2")
    res2 = crawl_account(db2, FakeClient(pages), "alice.test", cfg2, include_replies=False)
    assert (res2.new_posts, res2.new_images, res2.skipped) == (0, 0, 1)
    db2.close()


def test_feed_error_is_reported(env):
    db, cfg = env

    class Boom(FakeClient):
        def get_author_feed_page(self, actor, **kw):
            raise BlueskyError("network down")

    res = crawl_account(db, Boom([]), "alice.test", cfg)
    assert not res.ok
    assert "feed fetch failed" in res.errors[0]


def test_unknown_account_raises(env):
    db, cfg = env
    with pytest.raises(KeyError):
        crawl_account(db, FakeClient([]), "nobody.test", cfg)


@pytest.mark.parametrize(
    ("url", "ctype", "expected"),
    [
        ("https://cdn.bsky.app/img/feed_full/plain/did/rkey@jpeg", None, ".jpg"),
        ("https://cdn.bsky.app/img/feed_full/plain/did/rkey@jpeg#100x100", None, ".jpg"),
        ("https://cdn.bsky.app/img/feed_full/plain/did/rkey@png", None, ".png"),
        ("https://cdn.bsky.app/img/feed_full/plain/did/rkey", "image/webp", ".webp"),
        ("https://cdn.bsky.app/img/feed_full/plain/did/rkey", "application/octet-stream", ".bin"),
        ("https://cdn.bsky.app/img/feed_full/plain/did/rkey@gif", "image/gif", ".gif"),
    ],
)
def test_image_extension(url, ctype, expected):
    assert image_extension(url, ctype) == expected


@pytest.mark.parametrize(
    ("handle", "did", "expected"),
    [
        ("Alice.bsky.social", None, "alice.bsky.social"),
        ("@alice.test", None, "alice.test"),
        ("../../etc/passwd", "did:plc:xyz123", "did_plc_xyz123"),
        ("", "did:plc:xyz123", "did_plc_xyz123"),
        ("weird handle!", "did:plc:abc-_1", "did_plc_abc-_1"),
    ],
)
def test_account_dirname(handle, did, expected):
    assert account_dirname(handle, did) == expected
