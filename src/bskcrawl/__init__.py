"""bskcrawl — Bluesky image crawler.

Watches configured accounts and downloads images from posts newer than
the last processed checkpoint. State lives in SQLite; the CLI is designed
to be invoked periodically from crontab.
"""

__version__ = "0.1.0"
