"""Configuration handling.

Resolution order for every setting: CLI flag > config.toml > built-in default.

config.toml search order (first hit wins):
  1. ``--config`` path
  2. ``./config.toml``
  3. ``~/.config/bskcrawl/config.toml``

Relative paths inside a config file are resolved against the directory that
contains the config file, so cron jobs work regardless of the working
directory. Built-in defaults use the XDG data home
(``~/.local/share/bskcrawl``).
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


def _default_data_dir() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "bskcrawl"


@dataclass
class Config:
    db_path: Path = field(default_factory=lambda: _default_data_dir() / "bskcrawl.db")
    download_root: Path = field(default_factory=lambda: _default_data_dir() / "downloads")
    api_host: str = "https://public.api.bsky.app"
    http_timeout: float = 30.0
    http_retries: int = 3
    page_limit: int = 100          # items per API page (max 100)
    max_pages: int = 10            # safety cap of API pages per account per run
    include_replies: bool = True   # the account's replies still count as its posts
    include_reposts: bool = False  # reposts show someone else's images; off by default

    @classmethod
    def load(cls, config_path: Path | None = None) -> "Config":
        cfg = cls()
        path = cls.find_config(config_path)
        if path is None:
            return cfg
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
        base = path.parent

        def _path(key: str, current: Path) -> Path:
            value = raw.get(key)
            if value is None:
                return current
            p = Path(value).expanduser()
            return p if p.is_absolute() else (base / p).resolve()

        cfg.db_path = _path("db_path", cfg.db_path)
        cfg.download_root = _path("download_root", cfg.download_root)
        if isinstance(raw.get("api_host"), str):
            cfg.api_host = raw["api_host"].rstrip("/")
        for key, cast in (
            ("http_timeout", float),
            ("http_retries", int),
            ("page_limit", int),
            ("max_pages", int),
        ):
            if raw.get(key) is not None:
                setattr(cfg, key, cast(raw[key]))
        for key in ("include_replies", "include_reposts"):
            if isinstance(raw.get(key), bool):
                setattr(cfg, key, raw[key])
        return cfg

    @staticmethod
    def find_config(explicit: Path | None) -> Path | None:
        candidates: list[Path] = []
        if explicit is not None:
            candidates.append(explicit)
        env = os.environ.get("BSKCRAWL_CONFIG")
        if env:
            candidates.append(Path(env).expanduser())
        candidates.append(Path("config.toml"))
        candidates.append(Path.home() / ".config" / "bskcrawl" / "config.toml")
        for cand in candidates:
            if cand.is_file():
                return cand
        return None
