"""In-memory provider for demo mode and tests. Talks to nobody."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from ..i18n import tr
from .base import (AuthRequired, AuthStatus, LoginFailed, PhotoVersion, ProviderError, RemoteFile, RemotePhoto,
                   StaleLinks)

DEMO_CODE = "123456"
DEMO_PASSWORD = "demo"


class FakeProvider:
    def __init__(self, apple_id: str = "demo@example.com", photos: int = 24, authenticated: bool = False):
        self.apple_id = apple_id
        self.authenticated = authenticated
        self.awaiting_2fa = False
        self.loaded = False  # like the real thing: a new process must load its stored session before use
        self.trust_valid = False  # device trust still valid: password login needs no 2FA
        self.fail_downloads = False
        self.unreachable = False
        self.listings = 0  # how often the photo library was listed
        self.stale_until_listing = 0  # downloads answer "410 Gone" until the library was listed more often than this
        self.stale_ids: set[str] | None = None  # ... for these assets only (None: all)
        base = datetime(2026, 1, 5, 9, 30, tzinfo=timezone.utc)
        self.photos: list[RemotePhoto] = []
        for i in range(photos):
            video = i % 7 == 6
            live = i % 5 == 0 and not video
            self.photos.append(
                RemotePhoto(
                    id=f"asset-{i:04d}",
                    filename=f"IMG_{1000 + i}.{'MOV' if video else 'HEIC'}",
                    created=base + timedelta(days=i * 13),
                    size=2048 + i,
                    is_video=video,
                    live_video_size=4096 + i if live else None,
                    etag=f"v1-{i}",
                )
            )
        # one edited photo (same file type) and one RAW+JPEG pair, like a real library has
        if photos > 3:
            self.photos[2].extra["adjusted"] = PhotoVersion("IMG_1002.HEIC", 1500, "adj-2")
            self.photos[3].extra["alternative"] = PhotoVersion("IMG_1003.DNG", 9000, "alt-3")
        self.albums: dict[str, list[str]] = {"Urlaub": [p.id for p in self.photos[:6]]}
        self.files: dict[str, bytes] = {
            "Dokumente/Vertrag.pdf": b"%PDF-demo-contract",
            "Dokumente/Steuer/2025.pdf": b"%PDF-demo-tax-2025",
            "Notizen.txt": b"Einkaufsliste\n",
            "Projekte/plan.md": b"# Plan\n",
            ".DS_Store": b"\x00",
        }
        self.file_times: dict[str, datetime] = {}

    # --- auth -------------------------------------------------------------
    def _status(self) -> AuthStatus:
        if self.authenticated:
            return AuthStatus(True, True, False, "demo session")
        if self.awaiting_2fa:
            return AuthStatus(True, False, True, "waiting for 2FA code")
        return AuthStatus(False, False, False, "no session")

    def probe(self) -> AuthStatus:
        if self.unreachable:
            raise ProviderError("iCloud not reachable (simulated)")
        self.loaded = True
        return self._status()

    def login(self, password: str | None, fresh: bool = False) -> AuthStatus:
        if self.unreachable:
            raise ProviderError("iCloud not reachable (simulated)")
        if not password:
            raise LoginFailed("password required")
        if password != DEMO_PASSWORD:
            raise LoginFailed("wrong password")
        self.loaded = True
        if self.trust_valid and not fresh:
            self.authenticated, self.awaiting_2fa = True, False
        else:
            self.authenticated, self.awaiting_2fa, self.trust_valid = False, True, False
        return self._status()

    def submit_2fa(self, code: str) -> AuthStatus:
        if not self.awaiting_2fa:
            raise LoginFailed("no 2FA challenge pending - sign in first")
        if code != DEMO_CODE:
            raise LoginFailed("wrong verification code")
        self.authenticated, self.awaiting_2fa = True, False
        return self._status()

    def expire(self) -> None:
        """Simulate Apple invalidating the trusted session."""
        self.authenticated = self.awaiting_2fa = False

    def _need_auth(self) -> None:
        if self.unreachable:
            raise ProviderError("iCloud not reachable (simulated)")
        if not self.authenticated:
            raise AuthRequired("session expired")
        if not self.loaded:
            raise ProviderError("PyiCloudServiceNotActivatedException: Webservice not available: ckdatabasews")

    # --- photos -----------------------------------------------------------
    def iter_photos(self, library: str | None, album: str | None, newest_first: bool = False) -> Iterator[RemotePhoto]:
        self._need_auth()
        self.listings += 1
        ids = set(self.albums[album]) if album else None
        if album and album not in self.albums:
            raise ProviderError(f"album not found: {album}")
        for p in sorted(self.photos, key=lambda p: p.created, reverse=newest_first):  # like iCloud: oldest first
            if ids is None or p.id in ids:
                yield p

    def count_photos(self, library: str | None, album: str | None) -> int | None:
        self._need_auth()
        return len(self.albums.get(album, [])) if album else len(self.photos)

    def download_photo(self, photo: RemotePhoto, dest: Path, live_video: bool = False,
                       version: str = "original") -> None:
        self._need_auth()
        if self.fail_downloads:
            raise ProviderError("download failed (simulated)")
        if self.listings <= self.stale_until_listing and (self.stale_ids is None or photo.id in self.stale_ids):
            raise StaleLinks(tr("Download-Adresse nicht mehr gültig (HTTP 410): {name}", name=photo.filename))
        size = photo.live_video_size if live_video else photo.size
        if version != "original":
            size = photo.extra[version + "_live" if live_video else version].size
        dest.write_bytes((photo.id.encode() * (size // len(photo.id) + 1))[:size])

    # --- drive ------------------------------------------------------------
    def iter_drive_files(self, remote_path: str, skip=lambda folder: False) -> Iterator[RemoteFile]:
        self._need_auth()
        prefix = remote_path.strip("/")
        prefix = prefix + "/" if prefix else ""
        for path, data in sorted(self.files.items()):
            if not path.startswith(prefix):
                continue
            folders = path[len(prefix):].split("/")[:-1]
            if any(skip("/".join(folders[:i + 1])) for i in range(len(folders))):
                continue
            mod = self.file_times.get(path, datetime(2026, 6, 1, tzinfo=timezone.utc))
            yield RemoteFile(path[len(prefix):], len(data), mod, f"{len(data)}-{mod.timestamp():.0f}", handle=path)

    def download_drive_file(self, file: RemoteFile, dest: Path) -> None:
        self._need_auth()
        if self.fail_downloads:
            raise ProviderError("download failed (simulated)")
        dest.write_bytes(self.files[file.handle])
