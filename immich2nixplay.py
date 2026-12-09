#!/usr/bin/env python3
"""
immich2nixplay - watch Immich albums and email new photos to Nixplay frames.

Each frame in the config has one or more Immich albums and a @mynixplay.com
address. New images in those albums are resized and emailed to the frame.
What has been sent is recorded per frame in a JSON state file, so a photo that
is in two albums reaches both frames, and nothing is sent twice.

Usage:
  python immich2nixplay.py --config config.yaml              # run forever
  python immich2nixplay.py --config config.yaml --once       # one pass, then exit
  python immich2nixplay.py --config config.yaml --dry-run    # show what would be sent
  python immich2nixplay.py --config config.yaml --list-albums
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import re
import signal
import smtplib
import ssl
import sys
import threading
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

import requests
import yaml
from PIL import Image, ImageOps

try:  # Optional: lets us read HEIC originals when source: original
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:  # pragma: no cover
    pass

log = logging.getLogger("immich2nixplay")

STATE_VERSION = 1

FRAME_DEFAULTS = {
    "backfill": False,        # first run: send photos already in the album?
    "max_per_run": 20,        # cap on photos sent to one frame per pass
    "photos_per_email": 1,    # attachments per email
    "max_dimension": 1920,    # longest side in pixels
    "jpeg_quality": 85,
    "source": "preview",      # "preview" (Immich's resized JPEG) or "original"
    "send_delay_seconds": 5,  # pause between emails
    "enabled": True,
}

stop_event = threading.Event()


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_env(value):
    """Replace ${VAR} in strings with environment variables (recursively)."""
    if isinstance(value, str):
        def repl(m):
            name = m.group(1)
            if name not in os.environ:
                raise SystemExit(f"Config refers to ${{{name}}} but that environment variable is not set")
            return os.environ[name]
        return _ENV_RE.sub(repl, value)
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    return value


def load_dotenv(*candidates: Path):
    """Load KEY=VALUE lines from the first .env found. Real environment variables win."""
    for path in candidates:
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
            return


def load_config(path: Path) -> dict:
    with open(path, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    cfg = _expand_env(cfg)

    for section in ("immich", "smtp", "frames"):
        if section not in cfg:
            raise SystemExit(f"Config is missing the '{section}' section")
    for key in ("url", "api_key"):
        if not cfg["immich"].get(key):
            raise SystemExit(f"Config: immich.{key} is required")
    if not cfg["smtp"].get("host"):
        raise SystemExit("Config: smtp.host is required")
    if not cfg["smtp"].get("from") and not cfg["smtp"].get("user"):
        raise SystemExit("Config: set smtp.from (or smtp.user, which is used as the sender)")

    cfg.setdefault("interval_minutes", 10)
    defaults = {**FRAME_DEFAULTS, **(cfg.get("defaults") or {})}

    frames = []
    seen = set()
    for raw in cfg["frames"] or []:
        frame = {**defaults, **raw}
        name = frame.get("name")
        if not name:
            raise SystemExit("Config: every frame needs a name")
        if name in seen:
            raise SystemExit(f"Config: frame name '{name}' is used twice")
        seen.add(name)
        if not frame.get("email"):
            raise SystemExit(f"Config: frame '{name}' needs an email")
        albums = frame.get("album_ids") or ([frame["album_id"]] if frame.get("album_id") else [])
        if not albums:
            raise SystemExit(f"Config: frame '{name}' needs album_id or album_ids")
        frame["album_ids"] = list(albums)
        if frame["source"] not in ("preview", "original"):
            raise SystemExit(f"Config: frame '{name}' source must be 'preview' or 'original'")
        frames.append(frame)
    cfg["frames"] = frames
    return cfg


# --------------------------------------------------------------------------- #
# State (JSON, written atomically)
# --------------------------------------------------------------------------- #

class State:
    def __init__(self, path: Path):
        self.path = path
        if path.exists():
            with open(path, encoding="utf-8") as fh:
                self.data = json.load(fh)
        else:
            self.data = {"version": STATE_VERSION, "frames": {}}
        if self.data.get("version") != STATE_VERSION:
            raise SystemExit(f"State file {path} has unknown version {self.data.get('version')}")

    def frame(self, name: str) -> dict:
        return self.data["frames"].setdefault(name, {"albums": [], "sent": {}})

    def is_sent(self, frame: str, asset_id: str) -> bool:
        return asset_id in self.frame(frame)["sent"]

    def mark_sent(self, frame: str, asset_id: str, note: str | None = None):
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.frame(frame)["sent"][asset_id] = f"{stamp} {note}" if note else stamp

    def save(self):
        tmp = self.path.with_name(self.path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)  # atomic on Linux and Windows


# --------------------------------------------------------------------------- #
# Immich
# --------------------------------------------------------------------------- #

class Immich:
    def __init__(self, url: str, api_key: str, timeout: int = 60):
        self.base = url.rstrip("/")
        if not self.base.endswith("/api"):
            self.base += "/api"
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"x-api-key": api_key, "Accept": "application/json"})

    def _get(self, path, **kw):
        r = self.session.get(self.base + path, timeout=self.timeout, **kw)
        r.raise_for_status()
        return r

    def list_albums(self) -> list[dict]:
        own = self._get("/albums").json()
        shared = self._get("/albums", params={"shared": "true"}).json()
        by_id = {a["id"]: a for a in own + shared}
        return sorted(by_id.values(), key=lambda a: a.get("albumName", "").lower())

    def album_images(self, album_id: str) -> list[dict]:
        """All image assets in an album, oldest first."""
        try:
            assets = self._album_images_via_search(album_id)
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status in (401, 403):
                raise
            log.debug("search/metadata failed (%s), falling back to /albums/{id}", status)
            assets = self._get(f"/albums/{album_id}").json().get("assets", [])
        images = [
            a for a in assets
            if a.get("type") == "IMAGE" and not a.get("isTrashed") and not a.get("isOffline")
        ]
        images.sort(key=lambda a: a.get("fileCreatedAt") or a.get("localDateTime") or "")
        return images

    def _album_images_via_search(self, album_id: str) -> list[dict]:
        items, page = [], 1
        while page:
            r = self.session.post(
                self.base + "/search/metadata",
                json={"albumIds": [album_id], "type": "IMAGE", "page": page, "size": 250},
                timeout=self.timeout,
            )
            r.raise_for_status()
            block = r.json().get("assets", {})
            items.extend(block.get("items", []))
            nxt = block.get("nextPage")
            page = int(nxt) if nxt else None
        return items

    def download(self, asset_id: str, source: str) -> bytes:
        if source == "original":
            return self._get(f"/assets/{asset_id}/original").content
        return self._get(f"/assets/{asset_id}/thumbnail", params={"size": "preview"}).content


# --------------------------------------------------------------------------- #
# Images and email
# --------------------------------------------------------------------------- #

def prepare_jpeg(raw: bytes, max_dimension: int, quality: int) -> bytes:
    with Image.open(io.BytesIO(raw)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            img = img.convert("RGB")
        img.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.save(out, "JPEG", quality=quality, optimize=True, progressive=True)
        return out.getvalue()


def safe_filename(asset: dict) -> str:
    stem = Path(asset.get("originalFileName") or asset["id"]).stem
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("_") or asset["id"]
    return f"{stem}.jpg"


class Mailer:
    def __init__(self, cfg: dict):
        self.host = cfg["host"]
        self.security = (cfg.get("security") or "starttls").lower()  # starttls | ssl | none
        self.port = int(cfg.get("port") or {"ssl": 465, "starttls": 587}.get(self.security, 25))
        self.user = cfg.get("user")
        self.password = cfg.get("password")
        self.sender = cfg.get("from") or self.user
        self.subject = cfg.get("subject", "Photo from Immich")
        if self.security not in ("starttls", "ssl", "none"):
            raise SystemExit("Config: smtp.security must be starttls, ssl or none")

    def send(self, to: str, attachments: list[tuple[str, bytes]]):
        msg = EmailMessage()
        msg["From"] = self.sender
        msg["To"] = to
        msg["Subject"] = self.subject
        msg.set_content(f"{len(attachments)} photo(s) from immich2nixplay.")
        for name, data in attachments:
            msg.add_attachment(data, maintype="image", subtype="jpeg", filename=name)

        ctx = ssl.create_default_context()
        if self.security == "ssl":
            smtp = smtplib.SMTP_SSL(self.host, self.port, context=ctx, timeout=60)
        else:
            smtp = smtplib.SMTP(self.host, self.port, timeout=60)
        with smtp:
            if self.security == "starttls":
                smtp.starttls(context=ctx)
            if self.user and self.password:
                smtp.login(self.user, self.password)
            smtp.send_message(msg)


# --------------------------------------------------------------------------- #
# Main pass
# --------------------------------------------------------------------------- #

def run_once(cfg: dict, immich: Immich, mailer: Mailer, state: State, dry_run: bool) -> int:
    """One pass over all frames. Returns the number of photos sent."""
    album_cache: dict[str, list[dict]] = {}
    image_cache: dict[tuple, bytes] = {}
    total_sent = 0

    for frame in cfg["frames"]:
        if stop_event.is_set():
            break
        name = frame["name"]
        if not frame["enabled"]:
            continue

        # Gather images from all of this frame's albums, de-duplicated.
        assets: dict[str, dict] = {}
        try:
            for album_id in frame["album_ids"]:
                if album_id not in album_cache:
                    album_cache[album_id] = immich.album_images(album_id)
                for a in album_cache[album_id]:
                    assets.setdefault(a["id"], a)
        except requests.RequestException as exc:
            log.error("[%s] could not read albums from Immich: %s", name, exc)
            continue

        fstate = state.frame(name)
        known_albums = fstate["albums"]

        # An album this frame hasn't seen before: with backfill off, its existing
        # photos are recorded as sent without emailing them. Tracked per album, so
        # adding an album to a frame later doesn't flood the frame either.
        skipped = set()
        for album_id in frame["album_ids"]:
            if album_id in known_albums:
                continue
            existing = [a["id"] for a in album_cache[album_id] if not state.is_sent(name, a["id"])]
            if frame["backfill"]:
                log.info("[%s] new album %s: backfill on, %d existing photo(s) will be sent",
                         name, album_id, len(existing))
            elif dry_run:
                skipped.update(existing)
                log.info("[%s] new album %s: backfill off, would mark %d existing photo(s) as sent "
                         "without emailing", name, album_id, len(existing))
            else:
                for asset_id in existing:
                    state.mark_sent(name, asset_id, "skipped-existing")
                log.info("[%s] new album %s: backfill off, marked %d existing photo(s) as sent",
                         name, album_id, len(existing))
            if not dry_run:
                known_albums.append(album_id)
                state.save()

        pending = [a for a in assets.values()
                   if not state.is_sent(name, a["id"]) and a["id"] not in skipped]
        if not pending:
            log.debug("[%s] nothing new", name)
            continue

        batch_limit = frame["max_per_run"]
        todo = pending[:batch_limit]
        log.info("[%s] %d new photo(s); sending %d this pass%s", name, len(pending), len(todo),
                 " (dry run)" if dry_run else "")

        per_email = max(1, int(frame["photos_per_email"]))
        for i in range(0, len(todo), per_email):
            if stop_event.is_set():
                break
            group = todo[i:i + per_email]
            attachments, ok_assets = [], []
            for a in group:
                key = (a["id"], frame["source"], frame["max_dimension"], frame["jpeg_quality"])
                try:
                    if key not in image_cache:
                        raw = immich.download(a["id"], frame["source"])
                        image_cache[key] = prepare_jpeg(raw, frame["max_dimension"], frame["jpeg_quality"])
                    attachments.append((safe_filename(a), image_cache[key]))
                    ok_assets.append(a)
                except Exception as exc:  # bad download or unreadable image: skip this one, retry next pass
                    log.warning("[%s] skipping %s (%s): %s", name, a["id"], a.get("originalFileName"), exc)

            if not attachments:
                continue

            desc = ", ".join(f"{fn} ({len(data) // 1024} KB)" for fn, data in attachments)
            if dry_run:
                log.info("[%s] would email %s -> %s", name, desc, frame["email"])
                continue

            try:
                mailer.send(frame["email"], attachments)
            except Exception as exc:
                log.error("[%s] email failed, will retry next pass: %s", name, exc)
                break  # stop this frame for now; don't hammer a broken SMTP server

            for a in ok_assets:
                state.mark_sent(name, a["id"])
            state.save()  # save after every email so a crash never causes resends
            total_sent += len(ok_assets)
            log.info("[%s] sent %s -> %s", name, desc, frame["email"])

            if frame["send_delay_seconds"] and i + per_email < len(todo):
                stop_event.wait(frame["send_delay_seconds"])

    return total_sent


def list_albums(immich: Immich):
    albums = immich.list_albums()
    if not albums:
        print("No albums found for this API key.")
        return
    width = max(len(a.get("albumName", "")) for a in albums)
    print(f"{'ALBUM'.ljust(width)}  {'ASSETS':>6}  ID")
    for a in albums:
        print(f"{a.get('albumName', '').ljust(width)}  {a.get('assetCount', '?'):>6}  {a['id']}")


def main(argv=None):
    p = argparse.ArgumentParser(description="Email new photos from Immich albums to Nixplay frames.")
    p.add_argument("--config", default=os.environ.get("CONFIG", "config.yaml"), help="path to config.yaml")
    p.add_argument("--state", default=os.environ.get("STATE"),
                   help="path to state.json (default: next to the config file)")
    p.add_argument("--once", action="store_true", help="run one pass and exit")
    p.add_argument("--dry-run", action="store_true", help="show what would be sent; send nothing, change nothing")
    p.add_argument("--list-albums", action="store_true", help="list Immich albums and their IDs, then exit")
    p.add_argument("--verbose", "-v", action="store_true", help="debug logging")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    config_path = Path(args.config)
    if not config_path.exists():
        raise SystemExit(f"Config file not found: {config_path}")
    load_dotenv(Path.cwd() / ".env", config_path.parent / ".env", config_path.parent.parent / ".env")
    cfg = load_config(config_path)
    immich = Immich(cfg["immich"]["url"], cfg["immich"]["api_key"])

    if args.list_albums:
        list_albums(immich)
        return 0

    state_path = Path(args.state) if args.state else config_path.with_name("state.json")
    state = State(state_path)
    mailer = Mailer(cfg["smtp"])

    def on_signal(signum, _frame):
        log.info("received signal %s, finishing current step and exiting", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, on_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, on_signal)

    log.info("immich2nixplay starting: %d frame(s), state at %s%s", len(cfg["frames"]), state_path,
             " [DRY RUN]" if args.dry_run else "")
    interval = float(cfg["interval_minutes"]) * 60

    while not stop_event.is_set():
        try:
            run_once(cfg, immich, mailer, state, args.dry_run)
        except Exception:
            log.exception("unexpected error during pass; will try again next interval")
        if args.once or args.dry_run:
            break
        stop_event.wait(interval)

    log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
