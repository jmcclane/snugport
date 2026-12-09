"""Real iCloud access through pyicloud (timlaing/pyicloud).

Written against pyicloud 2026.11; tests/test_pyicloud_adapter.py checks the calls
against the library's real classes.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from ..i18n import tr
from .base import (AuthRequired, AuthStatus, LoginFailed, PhotoVersion, ProviderError, RemoteFile, RemotePhoto,
                   StaleLinks, Throttled, short_error)

CHUNK = 1024 * 1024
TIMEOUT = (30, 300)  # connect, read: a stalled transfer must not hang a job forever
RETRY_WAITS = (5, 30, 120)        # seconds between attempts when a transfer makes no progress
THROTTLE_WAITS = (60, 300, 900)   # seconds to back off when Apple throttles


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class PyiCloudProvider:
    def __init__(self, apple_id: str, cookie_dir: Path, china_mainland: bool = False):
        self.apple_id = apple_id
        self.cookie_dir = Path(cookie_dir)
        self.cookie_dir.mkdir(parents=True, exist_ok=True)
        self.china_mainland = china_mainland
        self._api: Any = None
        self._challenge_pending = False  # a login is waiting for its 2FA code
        self._sleep = time.sleep

    def _new_api(self, password: str | None) -> Any:
        from pyicloud import PyiCloudService

        return PyiCloudService(
            self.apple_id,
            password,
            cookie_directory=str(self.cookie_dir),
            china_mainland=self.china_mainland or None,
            with_family=False,
            authenticate=False,
        )

    @property
    def api(self) -> Any:
        if self._api is None:
            self._api = self._new_api(None)
        return self._api

    def _wrap(self, exc: Exception) -> ProviderError:
        from pyicloud import exceptions as e

        if isinstance(exc, (e.PyiCloudFailedLoginException, e.PyiCloudPasswordException)):
            return LoginFailed(short_error(str(exc)) or "login failed")
        if isinstance(exc, e.PyiCloudServiceNotActivatedException) and "indexing" in str(exc):
            # Apple keeps an index of its own for web access. An account whose
            # photos were never opened on icloud.com has none; signing in again does not help.
            return ProviderError(tr("Apple hat die Fotomediathek für den Webzugriff noch nicht vorbereitet. Einmal mit dieser Apple-ID auf icloud.com „Fotos“ öffnen und den Lauf danach wiederholen."))
        if isinstance(
            exc,
            (
                e.PyiCloud2FARequiredException,
                e.PyiCloud2SARequiredException,
                e.PyiCloudAuthRequiredException,
                e.PyiCloudNoStoredPasswordAvailableException,
                # a service asked for before the session was (re)loaded, or one Apple withdrew
                e.PyiCloudServiceNotActivatedException,
            ),
        ):
            return AuthRequired(short_error(str(exc)) or "authentication required")
        return ProviderError(short_error(f"{type(exc).__name__}: {exc}"))

    @staticmethod
    def _gone(exc: Exception) -> bool:
        """HTTP 410 on a download: the address handed out with the listing has lapsed."""
        from pyicloud import exceptions as e

        codes = (getattr(exc, "code", None), getattr(getattr(exc, "response", None), "status_code", None))
        return isinstance(exc, e.PyiCloudEndpointGoneException) or any(str(c) == "410" for c in codes)

    # --- auth -------------------------------------------------------------
    def probe(self) -> AuthStatus:
        from pyicloud import exceptions as e

        def view(api: Any) -> dict[str, Any]:
            return {"authenticated": True, "trusted_session": api.is_trusted_session,
                    "requires_2fa": api.requires_2fa, "requires_2sa": api.requires_2sa}

        def usable(st: dict[str, Any]) -> bool:
            return bool(st.get("authenticated") and st.get("trusted_session")
                        and not (st.get("requires_2fa") or st.get("requires_2sa")))

        api, detail = self.api, ""
        try:
            st = api.get_auth_status()
            if not usable(st):
                # Apple's quick "is this token valid" answer is not the whole truth:
                # it can come back without the device-trust flag, and the short-lived
                # web cookie can be gone while the stored session token is still good.
                # pyicloud itself then logs in again with that token. Done on an object
                # that has no password, so this can never start a new code challenge.
                if self._challenge_pending:
                    detail = tr("Code-Eingabe steht aus.")
                elif not api.session.data.get("session_token"):
                    detail = tr("Kein gespeichertes Sitzungstoken.")
                else:
                    again = self._new_api(None)
                    try:
                        again.authenticate()
                        st, self._api = view(again), again
                        if not usable(st):
                            detail = tr("Apple bestätigt das Gerät nicht mehr als vertrauenswürdig.")
                    except (e.PyiCloudFailedLoginException, e.PyiCloud2FARequiredException,
                            e.PyiCloudAuthRequiredException, e.PyiCloudNoStoredPasswordAvailableException) as exc:
                        detail = tr("Gespeichertes Sitzungstoken abgelehnt ({error}).", error=f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # network errors etc.
            raise self._wrap(exc) from exc
        return AuthStatus(
            authenticated=bool(st.get("authenticated")),
            trusted=bool(st.get("trusted_session")),
            requires_2fa=bool(st.get("requires_2fa") or st.get("requires_2sa")),
            detail=detail,
        )

    def login(self, password: str | None, fresh: bool = False) -> AuthStatus:
        try:
            if fresh:
                try:
                    self.api.logout(keep_trusted=False, clear_local_session=True)
                except Exception:
                    self.api.session.clear_persistence(remove_files=True)
            self._api = self._new_api(password)
            self._api.authenticate(force_refresh=True)
            needs = bool(self._api.requires_2fa or self._api.requires_2sa)
            if needs:
                # Ask Apple to push a code to the trusted devices.
                try:
                    self._api.request_2fa_code()
                except Exception:
                    pass  # the code prompt usually appears on devices anyway
            self._challenge_pending = needs
            return AuthStatus(True, bool(self._api.is_trusted_session), needs)
        except Exception as exc:
            raise self._wrap(exc) from exc

    def submit_2fa(self, code: str) -> AuthStatus:
        try:
            if not self.api.validate_2fa_code(code):
                raise LoginFailed("wrong verification code")
            if not self.api.is_trusted_session:
                self.api.trust_session()
            self._challenge_pending = False
            return AuthStatus(True, bool(self.api.is_trusted_session), bool(self.api.requires_2fa))
        except ProviderError:
            raise
        except Exception as exc:
            raise self._wrap(exc) from exc

    # --- photos -----------------------------------------------------------
    def iter_photos(self, library: str | None, album: str | None, newest_first: bool = False) -> Iterator[RemotePhoto]:
        try:
            photos = self.api.photos
            if newest_first and not album:
                # "All Photos" is listed oldest first (seen on a real library);
                # only the recently-added index is newest first.
                source = photos.libraries[library or "root"].recently_added()
            else:
                lib = photos.libraries[library] if library else photos
                source = lib.albums[album] if album else lib.all
            self._patient_pages(source)
            for a in source.photos:
                res = a.resources
                original = res.get("original")
                if original is None or not original.url:
                    continue  # nothing downloadable (e.g. asset still uploading)
                live = res.get("original_video") if a.item_type == "image" else None
                yield RemotePhoto(
                    id=a.id,
                    # The resource's name carries the extension of the real file type
                    # (.JPG, .PNG, .HEIC ...), as icloudpd writes it; the asset's raw
                    # name can say ".png" or ".jpeg".
                    filename=original.filename or a.filename,
                    created=_utc(a.created) or datetime.now(timezone.utc),
                    size=int(original.size or 0),
                    is_video=a.item_type == "movie",
                    live_video_size=int(live.size or 0) if live and live.url else None,
                    etag=str(original.checksum or original.size or 0),
                    extra=self._extra_versions(a, res),
                    handle=a,
                )
        except KeyError as exc:
            raise ProviderError(f"library or album not found: {exc}") from exc
        except ProviderError:
            raise
        except Exception as exc:
            raise self._wrap(exc) from exc

    def _patient_pages(self, album: Any) -> None:
        """Make the listing of ``album`` wait while Apple throttles. pyicloud reads one
        page per call of ``_get_photos_at``; an error there ends the whole listing, so
        the same page is asked for again here. Without that method nothing changes."""
        fetch = getattr(album, "_get_photos_at", None)
        if fetch is None or getattr(fetch, "patient", False):
            return

        def page(*args, **kwargs):
            return iter(self._patiently(lambda: list(fetch(*args, **kwargs))))

        page.patient = True
        album._get_photos_at = page

    def count_photos(self, library: str | None, album: str | None) -> int | None:
        try:
            photos = self.api.photos
            lib = photos.libraries[library] if library else photos
            return len(lib.albums[album] if album else lib.all)
        except Exception:  # progress display only: never worth failing a run for
            return None

    @staticmethod
    def _adjusted(a: Any, live_video: bool = False) -> dict[str, Any] | None:
        """The edited rendition. iCloud keeps it on the asset record (pyicloud
        only maps the master record's resources): resJPEGFull* for photos,
        resVidFull* for videos, resVidCompl* for the Live video of an edited photo."""
        from pyicloud.services.photos.mappers import record_field_value

        prefix = "resVidCompl" if live_video else "resVidFull" if a.item_type == "movie" else "resJPEGFull"
        token = record_field_value(a.asset_record, f"{prefix}Res")
        get = token.get if isinstance(token, dict) else lambda k: getattr(token, k, None)
        if token is None or not get("downloadURL"):
            return None
        kind = record_field_value(a.asset_record, f"{prefix}FileType")
        ext = a.FILE_TYPE_EXTENSIONS.get(kind) or Path(a.filename).suffix
        return {"url": get("downloadURL"), "size": int(get("size") or 0), "ext": ext,
                "etag": str(record_field_value(a.asset_record, f"{prefix}Fingerprint") or get("size") or 0)}

    def _extra_versions(self, a: Any, res: dict[str, Any]) -> dict[str, PhotoVersion]:
        extra: dict[str, PhotoVersion] = {}
        adjusted = self._adjusted(a)
        if adjusted:
            extra["adjusted"] = PhotoVersion(Path(a.filename).stem + adjusted["ext"], adjusted["size"], adjusted["etag"])
            video = self._adjusted(a, live_video=True) if a.item_type == "image" else None
            if video:
                extra["adjusted_live"] = PhotoVersion(Path(a.filename).stem + ".MOV", video["size"], video["etag"])
        alt = res.get("alternative")
        if alt is not None and alt.url:
            extra["alternative"] = PhotoVersion(alt.filename, int(alt.size or 0), str(alt.checksum or alt.size or 0))
        return extra

    def _transfer(self, get, dest: Path) -> None:
        """Write one download to ``dest``; ``get(headers)`` performs the request.

        Built for long runs over a home connection and Apple's limits:
        - a transfer that breaks off is continued from the bytes already there
          (HTTP Range) instead of starting a multi-GB video again;
        - when Apple throttles (503 / 429 / ACCESS_DENIED) it waits and tries
          again a few times, then gives up with ``Throttled`` so that the run
          ends instead of hammering the service.
        """
        from pyicloud import exceptions as e
        from requests.exceptions import ChunkedEncodingError, ConnectionError as NetError, Timeout

        dest.unlink(missing_ok=True)
        stalls = throttles = 0
        while True:
            have = dest.stat().st_size if dest.exists() else 0
            try:
                resp = get({"Range": f"bytes={have}-"} if have else {})
                status = getattr(resp, "status_code", 200) or 200
                if status in (429, 503):
                    raise Throttled(f"HTTP {status}")
                resp.raise_for_status()
                resumed = bool(have) and status == 206
                with dest.open("ab" if resumed else "wb") as fh:  # server ignored the range -> start over
                    for chunk in resp.iter_content(CHUNK):
                        fh.write(chunk)
                return
            except (ChunkedEncodingError, NetError, Timeout, e.PyiCloudConnectionException) as exc:
                now = dest.stat().st_size if dest.exists() else 0
                if now <= have:  # no progress at all: count it, wait, try again
                    stalls += 1
                    if stalls > len(RETRY_WAITS):
                        raise ProviderError(tr("Verbindung mehrfach abgebrochen: {error}", error=exc)) from exc
                    self._sleep(RETRY_WAITS[stalls - 1])
            except (Throttled, e.PyiCloudAPIResponseException) as exc:
                code = str(getattr(exc, "code", "") or "")
                if not (isinstance(exc, Throttled) or code in ("429", "503") or "ACCESS_DENIED" in f"{code} {exc}"):
                    raise
                throttles += 1
                if throttles > len(THROTTLE_WAITS):
                    raise Throttled(tr("Apple drosselt gerade die Zugriffe. Der Lauf endet hier und wird beim "
                                       "nächsten Mal fortgesetzt.")) from exc
                self._sleep(THROTTLE_WAITS[throttles - 1])

    def _stream(self, url: str, dest: Path) -> None:
        self._transfer(lambda headers: self.api.session.get(url, stream=True, timeout=TIMEOUT, headers=headers), dest)

    def download_photo(self, photo: RemotePhoto, dest: Path, live_video: bool = False,
                       version: str = "original") -> None:
        try:
            if version == "adjusted":
                url = (self._adjusted(photo.handle, live_video) or {}).get("url")
            else:
                url = photo.handle.download_url("original_video" if live_video else version)
            if not url:
                raise ProviderError(f"no download URL for {photo.filename}")
            self._stream(url, dest)
        except ProviderError:
            raise
        except Exception as exc:
            if self._gone(exc):
                raise StaleLinks(tr("Download-Adresse nicht mehr gültig (HTTP 410): {name}", name=photo.filename)) from exc
            raise self._wrap(exc) from exc

    # --- drive ------------------------------------------------------------
    def iter_drive_files(self, remote_path: str, skip=lambda folder: False) -> Iterator[RemoteFile]:
        try:
            # pyicloud keeps the folder tree it has read. Without a fresh root every run
            # after the first would see the listing of the first one.
            self._patiently(self.api.drive.refresh_root)
            node = self.api.drive.root
            for part in [p for p in remote_path.split("/") if p]:
                node = node[part]
            yield from self._walk(node, "", skip)
        except KeyError as exc:
            raise ProviderError(f"iCloud Drive folder not found: {exc}") from exc
        except ProviderError:
            raise
        except Exception as exc:
            raise self._wrap(exc) from exc

    def _patiently(self, call):
        """One request of a listing: wait and ask again while Apple throttles, as downloads do."""
        from pyicloud import exceptions as e

        throttles = 0
        while True:
            try:
                return call()
            except e.PyiCloudException as exc:
                # the photo service reports the status as ``status``, the others as ``code``
                code = str(getattr(exc, "status", None) or getattr(exc, "code", "") or "")
                asked = getattr(exc, "retry_after", None)  # only the photo service's 429 has it
                if not (hasattr(exc, "retry_after") or code in ("429", "503") or "ACCESS_DENIED" in f"{code} {exc}"):
                    raise
                throttles += 1
                if throttles > len(THROTTLE_WAITS):
                    raise Throttled(tr("Apple drosselt gerade die Zugriffe. Der Lauf endet hier und wird beim "
                                       "nächsten Mal fortgesetzt.")) from exc
                payload = getattr(exc, "payload", None)
                if asked is None and isinstance(payload, dict):
                    asked = payload.get("retryAfter")
                # Apple's own figure where it names one, but never longer than the longest wait
                named = isinstance(asked, (int, float)) and asked > 0
                self._sleep(min(asked, THROTTLE_WAITS[-1]) if named else THROTTLE_WAITS[throttles - 1])

    def _walk(self, node: Any, prefix: str, skip) -> Iterator[RemoteFile]:
        for child in self._patiently(node.get_children):
            path = f"{prefix}{child.name}"
            if child.type.startswith("file"):
                mod = _utc(child.date_modified)
                size = int(child.size or 0)
                etag = f"{size}-{mod.timestamp():.0f}" if mod else str(size)
                if child.data.get("etag"):
                    # Apple's own change tag: changes on every modification, even
                    # one that keeps size and timestamp.
                    etag += f"|{child.data['etag']}"
                yield RemoteFile(path, size, mod, etag, handle=child)
            elif child.type != "trash" and not skip(path):
                # folders and app libraries (Pages, Numbers, ...) alike
                yield from self._walk(child, path + "/", skip)

    def download_drive_file(self, file: RemoteFile, dest: Path) -> None:
        try:
            if file.size == 0:  # pyicloud returns a stub response for empty files
                dest.write_bytes(b"")
                return
            self._transfer(lambda headers: file.handle.open(stream=True, timeout=TIMEOUT, headers=headers), dest)
        except ProviderError:
            raise
        except Exception as exc:
            raise self._wrap(exc) from exc
