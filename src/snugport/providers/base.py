"""Provider interface: everything the rest of Snugport needs from iCloud.

All methods are blocking; the service calls them in worker threads.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Protocol


def short_error(text: str, limit: int = 300) -> str:
    """Make an error text fit for a person: Apple sometimes answers with a whole
    HTML page, which says nothing and buries the status code in front of it."""
    if re.search(r"<(!doctype|html|head|body)\b", text, re.I):
        text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
        text = html.unescape(re.sub(r"(?s)<[^>]*>", " ", text))
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


class ProviderError(Exception):
    """A request to iCloud failed (network, API change, server error)."""


class AuthRequired(ProviderError):
    """The session is not (or no longer) authenticated."""


class LoginFailed(ProviderError):
    """Apple rejected the credentials or the verification code."""


class Throttled(ProviderError):
    """Apple is refusing or slowing requests for now (HTTP 503/429, ACCESS_DENIED)."""


class StaleLinks(ProviderError):
    """A download address from the listing is no longer valid (HTTP 410). A fresh listing has new ones."""


class AccountBusy(ProviderError):
    """A sync job is using this account right now."""


@dataclass
class AuthStatus:
    authenticated: bool = False
    trusted: bool = False
    requires_2fa: bool = False
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.authenticated and self.trusted and not self.requires_2fa


@dataclass
class PhotoVersion:
    """Another rendition of an asset, e.g. the edited ("adjusted") image."""

    filename: str
    size: int
    etag: str


@dataclass
class RemotePhoto:
    id: str
    filename: str
    created: datetime
    size: int
    is_video: bool = False
    live_video_size: int | None = None  # set when the asset is a Live Photo
    etag: str = ""
    # "adjusted": the photo with edits applied; "alternative": the second file of a RAW+JPEG pair
    # "adjusted_live": the Live video that belongs to the edit (carries the edit's content identifier)
    extra: dict[str, PhotoVersion] = field(default_factory=dict)
    handle: Any = field(default=None, repr=False, compare=False)


@dataclass
class RemoteFile:
    path: str  # POSIX path relative to the job's remote_path
    size: int
    modified: datetime | None
    etag: str
    handle: Any = field(default=None, repr=False, compare=False)


class Provider(Protocol):
    def probe(self) -> AuthStatus:
        """Check the stored session without attempting a login."""

    def login(self, password: str | None, fresh: bool = False) -> AuthStatus:
        """Sign in. May leave the session waiting for a 2FA code.

        ``fresh`` drops the stored session first, which forces a new 2FA
        challenge and thereby starts a new trust period.
        """

    def submit_2fa(self, code: str) -> AuthStatus:
        """Validate a 2FA code and trust the session."""

    def iter_photos(self, library: str | None, album: str | None, newest_first: bool = False) -> Iterator[RemotePhoto]:
        """Yield assets. The default order is whatever iCloud lists (in practice
        oldest first); ``newest_first`` yields the most recently added first."""

    def count_photos(self, library: str | None, album: str | None) -> int | None:
        """How many assets ``iter_photos`` is about to list, if iCloud says so cheaply.
        Only used to show progress, so an estimate or None is fine."""

    def download_photo(self, photo: RemotePhoto, dest: Path, live_video: bool = False,
                       version: str = "original") -> None: ...

    def iter_drive_files(self, remote_path: str, skip=lambda folder: False) -> Iterator[RemoteFile]:
        """All files below ``remote_path``. Folders for which ``skip(path)`` is true are not read."""

    def download_drive_file(self, file: RemoteFile, dest: Path) -> None: ...
