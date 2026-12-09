"""The pyicloud adapter, checked against the real library's classes.

No Apple account is involved: network access is blocked, and pyicloud objects
are either real instances fed with canned data or autospecced mocks, so a
call that does not match the installed pyicloud's signatures fails here.
"""

from datetime import datetime, timezone
from unittest.mock import create_autospec

import pytest
import requests
from pyicloud import PyiCloudService
from pyicloud import exceptions as pe
from pyicloud.services.drive import DriveNode, DriveService
from pyicloud.services.photos import PhotoAlbum, PhotoAsset, PhotoLibrary, PhotosService
from pyicloud.services.photos.models import PhotoResource

from snugport.providers.base import AuthRequired, LoginFailed, ProviderError
from snugport.providers.pyicloud_provider import PyiCloudProvider


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*a, **kw):
        raise AssertionError("network access attempted in a unit test")

    monkeypatch.setattr(requests.Session, "send", blocked)


@pytest.fixture
def provider(tmp_path):
    return PyiCloudProvider("someone@example.com", tmp_path / "session")


@pytest.fixture
def api(provider):
    provider._api = create_autospec(PyiCloudService, instance=True)
    return provider._api


class FakeResponse:
    def __init__(self, body: bytes):
        self.body = body

    def raise_for_status(self):
        pass

    def iter_content(self, chunk):
        yield self.body


# --- auth ---------------------------------------------------------------------
def test_real_library_without_session_probes_as_signed_out(provider):
    """Constructs the real PyiCloudService (offline) with our arguments."""
    st = provider.probe()
    assert (st.authenticated, st.trusted, st.ok) == (False, False, False)


def test_probe_maps_status(provider, api):
    api.get_auth_status.return_value = {"authenticated": True, "trusted_session": True,
                                        "requires_2fa": False, "requires_2sa": False}
    assert provider.probe().ok
    api.get_auth_status.return_value = {"authenticated": True, "trusted_session": False,
                                        "requires_2fa": True, "requires_2sa": False}
    st = provider.probe()
    assert not st.ok and st.requires_2fa


def test_probe_network_error_is_provider_error_not_auth(provider, api):
    api.get_auth_status.side_effect = pe.PyiCloudConnectionException("offline")
    with pytest.raises(ProviderError) as exc:
        provider.probe()
    assert not isinstance(exc.value, (AuthRequired, LoginFailed))


def test_login_requests_code_when_2fa_needed(provider, monkeypatch):
    api = create_autospec(PyiCloudService, instance=True)
    api.requires_2fa, api.requires_2sa, api.is_trusted_session = True, False, False
    seen = {}
    monkeypatch.setattr(provider, "_new_api", lambda pw: seen.setdefault("pw", pw) and api)
    st = provider.login("secret")
    assert seen["pw"] == "secret"
    api.authenticate.assert_called_once_with(force_refresh=True)
    api.request_2fa_code.assert_called_once_with()
    assert st.requires_2fa and not st.ok


def test_login_without_2fa_when_device_trust_still_valid(provider, monkeypatch):
    api = create_autospec(PyiCloudService, instance=True)
    api.requires_2fa, api.requires_2sa, api.is_trusted_session = False, False, True
    monkeypatch.setattr(provider, "_new_api", lambda pw: api)
    assert provider.login("secret").ok
    api.request_2fa_code.assert_not_called()


@pytest.mark.parametrize("exc, expected", [
    (pe.PyiCloudFailedLoginException("bad password"), LoginFailed),
    (pe.PyiCloud2FARequiredException("someone@example.com", None), AuthRequired),
    (pe.PyiCloudConnectionException("offline"), ProviderError),
])
def test_login_error_mapping(provider, monkeypatch, exc, expected):
    api = create_autospec(PyiCloudService, instance=True)
    api.authenticate.side_effect = exc
    monkeypatch.setattr(provider, "_new_api", lambda pw: api)
    with pytest.raises(expected):
        provider.login("secret")


def test_submit_2fa(provider, api):
    api.validate_2fa_code.return_value = False
    with pytest.raises(LoginFailed):
        provider.submit_2fa("000000")
    api.validate_2fa_code.return_value = True
    api.is_trusted_session, api.requires_2fa = True, False
    assert provider.submit_2fa("123456").ok
    api.validate_2fa_code.assert_called_with("123456")


# --- drive (real DriveNode objects over canned API data) ----------------------
def _file(name, ext, size, wsid):
    return {"drivewsid": wsid, "docwsid": wsid, "zone": "com.apple.CloudDocs", "name": name, "extension": ext,
            "etag": f"tag-{wsid}",
            "type": "FILE", "size": size, "dateModified": "2026-06-01T10:00:00Z"}


@pytest.fixture
def drive(api):
    conn = create_autospec(DriveService, instance=True)
    folders = {
        "root": {"drivewsid": "root", "type": "FOLDER", "name": "", "items": [
            {"drivewsid": "docs", "type": "FOLDER", "name": "Dokumente"},
            _file("Notizen", "txt", 12, "f1"),
            _file("leer", "txt", 0, "f0"),
            {"drivewsid": "pages", "type": "APP_LIBRARY", "name": "Pages"},
        ]},
        "pages": {"drivewsid": "pages", "type": "APP_LIBRARY", "name": "Pages", "items": [_file("Brief", "pages", 9, "f4")]},
        "docs": {"drivewsid": "docs", "type": "FOLDER", "name": "Dokumente", "items": [
            _file("Vertrag", "pdf", 5, "f2"),
            {"drivewsid": "tax", "type": "FOLDER", "name": "Steuer"},
        ]},
        "tax": {"drivewsid": "tax", "type": "FOLDER", "name": "Steuer", "items": [_file("2025", "pdf", 7, "f3")]},
    }
    conn.get_node_data.side_effect = lambda wsid, share_id=None: folders[wsid]
    conn.get_file.side_effect = lambda file_id, zone="x", **kw: FakeResponse(f"content-{file_id}".encode())
    api.drive.root = DriveNode(conn, folders["root"])
    # what DriveService.refresh_root does
    api.drive.refresh_root.side_effect = lambda: setattr(api.drive, "root", DriveNode(conn, conn.get_node_data("root")))
    return conn


def test_drive_listing_recurses_with_names_sizes_and_utc_times(provider, drive):
    files = {f.path: f for f in provider.iter_drive_files("/")}
    assert sorted(files) == ["Dokumente/Steuer/2025.pdf", "Dokumente/Vertrag.pdf", "Notizen.txt",
                             "Pages/Brief.pages", "leer.txt"]  # app libraries are included
    f = files["Dokumente/Vertrag.pdf"]
    assert f.size == 5 and f.modified == datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    assert f.etag == f"5-{f.modified.timestamp():.0f}|tag-f2"  # size, time and Apple's change tag


def test_drive_listing_of_subfolder_and_missing_folder(provider, drive):
    assert [f.path for f in provider.iter_drive_files("Dokumente/Steuer")] == ["2025.pdf"]
    with pytest.raises(ProviderError, match="not found"):
        list(provider.iter_drive_files("/Gibt/Es/Nicht"))


def test_drive_listing_is_read_again_on_every_run(provider, drive):
    assert "Dokumente/Steuer/2026.pdf" not in [f.path for f in provider.iter_drive_files("/")]
    drive.get_node_data("tax")["items"].append(_file("2026", "pdf", 8, "f5"))  # added in iCloud after the first run
    assert "Dokumente/Steuer/2026.pdf" in [f.path for f in provider.iter_drive_files("/")]


def test_drive_listing_does_not_read_skipped_folders(provider, drive):
    paths = [f.path for f in provider.iter_drive_files("/", lambda folder: folder == "Dokumente/Steuer")]
    assert sorted(paths) == ["Dokumente/Vertrag.pdf", "Notizen.txt", "Pages/Brief.pages", "leer.txt"]
    assert "tax" not in [c.args[0] for c in drive.get_node_data.call_args_list]


def _throttled_folder(drive, times):
    """Apple refuses the listing of one folder ``times`` times before answering."""
    answer, left = drive.get_node_data.side_effect, [times]

    def get(wsid, share_id=None):
        if wsid == "docs" and left[0]:
            left[0] -= 1
            raise pe.PyiCloudAPIResponseException("Service Unavailable", 503)
        return answer(wsid, share_id)

    drive.get_node_data.side_effect = get


def test_drive_listing_waits_when_apple_throttles_a_folder(provider, drive):
    waits = []
    provider._sleep = waits.append
    _throttled_folder(drive, 2)
    assert "Dokumente/Steuer/2025.pdf" in [f.path for f in provider.iter_drive_files("/")]
    assert waits == [60, 300]


def test_drive_listing_ends_with_a_clear_signal_when_throttling_persists(provider, drive):
    from snugport.providers.base import Throttled

    waits = []
    provider._sleep = waits.append
    _throttled_folder(drive, 99)
    with pytest.raises(Throttled, match="drosselt"):
        list(provider.iter_drive_files("/"))
    assert waits == [60, 300, 900]


def test_drive_download_and_empty_file(provider, drive, tmp_path):
    files = {f.path: f for f in provider.iter_drive_files("/")}
    provider.download_drive_file(files["Notizen.txt"], tmp_path / "a")
    assert (tmp_path / "a").read_bytes() == b"content-f1"
    assert drive.get_file.call_args.kwargs.get("stream") is True
    drive.get_file.reset_mock()
    provider.download_drive_file(files["leer.txt"], tmp_path / "b")
    assert (tmp_path / "b").read_bytes() == b""
    drive.get_file.assert_not_called()


def test_drive_session_loss_is_reported_as_auth_required(provider, api, drive):
    drive.get_node_data.side_effect = pe.PyiCloudAuthRequiredException("someone@example.com", None)
    api.drive.root = DriveNode(drive, {"drivewsid": "root", "type": "FOLDER", "name": ""})
    with pytest.raises(AuthRequired):
        list(provider.iter_drive_files("/"))


# --- photos -------------------------------------------------------------------
def _asset(id_, name, kind="image", size=100, live=None, url="https://cvws.example/orig"):
    a = create_autospec(PhotoAsset, instance=True)
    a.id, a.filename, a.item_type = id_, name, kind
    a.created = datetime(2026, 3, 4, 5, 6, tzinfo=timezone.utc)
    a.resources = {"original": PhotoResource("original", name, url, size, "public.heic", checksum="abc" + id_)}
    if live:
        a.resources["original_video"] = PhotoResource("original_video", "x.MOV", "https://cvws.example/live", live, "mov")
    a.download_url.side_effect = lambda version="original": a.resources[version].url
    a.asset_record = {"fields": {}}  # raw CloudKit record; edits live here
    a.FILE_TYPE_EXTENSIONS = PhotoAsset.FILE_TYPE_EXTENSIONS
    return a


@pytest.fixture
def photos(api):
    svc = create_autospec(PhotosService, instance=True)
    everything = create_autospec(PhotoAlbum, instance=True)
    everything.photos = iter([
        _asset("A", "IMG_1.HEIC", live=900),
        _asset("B", "IMG_2.MOV", kind="movie", size=5000),
        _asset("C", "IMG_3.HEIC", url=None),  # not downloadable yet -> skipped
    ])
    svc.all = everything
    urlaub = create_autospec(PhotoAlbum, instance=True)
    urlaub.photos = iter([_asset("A", "IMG_1.HEIC")])
    svc.albums = {"Urlaub": urlaub}
    root = create_autospec(PhotoLibrary, instance=True)
    recent = create_autospec(PhotoAlbum, instance=True)
    recent.photos = iter([_asset("N", "NEWEST.HEIC"), _asset("M", "SECOND.HEIC")])
    root.recently_added.return_value = recent
    svc.libraries = {"root": root}
    api.photos = svc
    return svc


def test_photo_listing(provider, photos):
    got = list(provider.iter_photos(None, None))
    assert [(p.id, p.filename, p.size, p.is_video, p.live_video_size, p.etag) for p in got] == [
        ("A", "IMG_1.HEIC", 100, False, 900, "abcA"),
        ("B", "IMG_2.MOV", 5000, True, None, "abcB"),
    ]
    assert [p.id for p in provider.iter_photos(None, "Urlaub")] == ["A"]
    with pytest.raises(ProviderError, match="not found"):
        list(provider.iter_photos(None, "Nope"))
    with pytest.raises(ProviderError, match="not found"):
        list(provider.iter_photos("SharedSync-123", None))


def test_photo_download_streams_original_and_live_video(provider, api, photos, tmp_path):
    api.session.get.side_effect = lambda url, stream=False, timeout=None, headers=None: FakeResponse(url.encode())
    photo = next(provider.iter_photos(None, None))
    provider.download_photo(photo, tmp_path / "p")
    provider.download_photo(photo, tmp_path / "v", live_video=True)
    assert (tmp_path / "p").read_bytes() == b"https://cvws.example/orig"
    assert (tmp_path / "v").read_bytes() == b"https://cvws.example/live"
    photo.handle.download_url.assert_called_with("original_video")


# --- renewal without a stored password ------------------------------------------
SIGNED_OUT = {"authenticated": False, "trusted_session": False, "requires_2fa": False, "requires_2sa": False}


def _relogin(provider, monkeypatch, **props):
    """Make provider._new_api hand out a passwordless service object and record how it was asked for."""
    again = create_autospec(PyiCloudService, instance=True)
    for k, v in props.items():
        setattr(again, k, v)
    asked = []
    monkeypatch.setattr(provider, "_new_api", lambda pw: asked.append(pw) or again)
    return again, asked


def test_probe_renews_with_the_stored_session_token(provider, api, monkeypatch):
    api.get_auth_status.return_value = SIGNED_OUT
    api.session.data = {"session_token": "tok"}
    again, asked = _relogin(provider, monkeypatch, is_trusted_session=True, requires_2fa=False, requires_2sa=False)
    assert provider.probe().ok
    assert asked == [None]  # an object without a password: it can only use the stored token
    again.authenticate.assert_called_once_with()
    api.authenticate.assert_not_called()
    assert provider.api is again  # the renewed session is the one used from now on


def test_probe_after_restart_when_apple_omits_the_trust_flag(provider, api, monkeypatch):
    """Found on the real NAS: after every package update a new code was demanded.
    The quick token check came back 'valid but untrusted'; a token login settles it."""
    api.get_auth_status.return_value = {"authenticated": True, "trusted_session": False,
                                        "requires_2fa": True, "requires_2sa": False}
    api.session.data = {"session_token": "tok"}
    again, asked = _relogin(provider, monkeypatch, is_trusted_session=True, requires_2fa=False, requires_2sa=False)
    st = provider.probe()
    assert st.ok and asked == [None]


def test_probe_says_why_when_the_device_is_really_no_longer_trusted(provider, api, monkeypatch):
    api.get_auth_status.return_value = {"authenticated": True, "trusted_session": False,
                                        "requires_2fa": True, "requires_2sa": False}
    api.session.data = {"session_token": "tok"}
    again, _ = _relogin(provider, monkeypatch)
    again.authenticate.side_effect = pe.PyiCloudFailedLoginException("No password set")
    st = provider.probe()
    assert not st.ok and st.requires_2fa and "PyiCloudFailedLoginException" in st.detail
    assert provider.api is api  # the failed attempt is discarded


def test_probe_leaves_a_pending_code_challenge_alone(provider, api, monkeypatch):
    new = create_autospec(PyiCloudService, instance=True)
    new.requires_2fa, new.requires_2sa, new.is_trusted_session = True, False, False
    new.get_auth_status.return_value = {"authenticated": True, "trusted_session": False, "requires_2fa": True, "requires_2sa": False}
    new.session.data = {"session_token": "tok"}
    asked = []
    monkeypatch.setattr(provider, "_new_api", lambda pw: asked.append(pw) or new)
    provider.login("secret")             # Apple sent a code, the user has not typed it yet
    asked.clear()
    st = provider.probe()                # the hourly check in the meantime
    assert st.requires_2fa and asked == [] and "steht aus" in st.detail
    new.validate_2fa_code.return_value = True
    new.is_trusted_session, new.requires_2fa = True, False
    assert provider.submit_2fa("123456").ok  # the same challenge is still answerable


@pytest.mark.parametrize("exc", [pe.PyiCloudFailedLoginException("No password set"),
                                 pe.PyiCloud2FARequiredException("someone@example.com", None)])
def test_probe_reports_signed_out_when_the_token_is_dead(provider, api, monkeypatch, exc):
    api.get_auth_status.return_value = SIGNED_OUT
    api.session.data = {"session_token": "tok"}
    again, _ = _relogin(provider, monkeypatch)
    again.authenticate.side_effect = exc
    st = provider.probe()
    assert not st.authenticated and "abgelehnt" in st.detail


def test_probe_without_any_session_does_not_try_to_log_in(provider, api, monkeypatch):
    api.get_auth_status.return_value = SIGNED_OUT
    api.session.data = {}
    _, asked = _relogin(provider, monkeypatch)
    st = provider.probe()
    assert not st.authenticated and asked == [] and "Kein gespeichertes Sitzungstoken" in st.detail


def test_passwordless_authenticate_cannot_reach_apple_in_the_real_library(provider):
    """The real pyicloud refuses an SRP login without a password before any request."""
    provider.api.session._data = {"session_token": ""}
    with pytest.raises(pe.PyiCloudFailedLoginException, match="No password set"):
        provider.api._srp_authentication()


def test_fresh_login_drops_the_old_session_first(provider, api, monkeypatch):
    new = create_autospec(PyiCloudService, instance=True)
    new.requires_2fa, new.requires_2sa, new.is_trusted_session = True, False, False
    monkeypatch.setattr(provider, "_new_api", lambda pw: new)
    provider.login("secret", fresh=True)
    api.logout.assert_called_once_with(keep_trusted=False, clear_local_session=True)
    new.authenticate.assert_called_once_with(force_refresh=True)


def test_downloads_have_timeouts(provider, api, photos, drive, tmp_path):
    api.session.get.side_effect = lambda url, stream=False, timeout=None, headers=None: FakeResponse(b"x")
    provider.download_photo(next(provider.iter_photos(None, None)), tmp_path / "p")
    assert api.session.get.call_args.kwargs["timeout"] == (30, 300)
    f = next(f for f in provider.iter_drive_files("/") if f.path == "Notizen.txt")
    provider.download_drive_file(f, tmp_path / "d")
    assert drive.get_file.call_args.kwargs["timeout"] == (30, 300)


def test_count_for_the_progress_display(provider, photos):
    photos.all.__len__.return_value = 7
    photos.albums["Urlaub"].__len__.return_value = 2
    assert provider.count_photos(None, None) == 7 and provider.count_photos(None, "Urlaub") == 2
    photos.all.__len__.side_effect = RuntimeError("iCloud says no")
    assert provider.count_photos(None, None) is None  # never worth failing a run for
    assert provider.count_photos(None, "Nope") is None


class PagedAlbum:
    """An album as pyicloud reads it: one request per page, the listing asks for page after page."""

    def __init__(self, pages, refusals):
        self.pages, self.refusals, self.asked = pages, list(refusals), []

    def _get_photos_at(self, index, direction, page_size):
        self.asked.append(index)
        if index == 1 and self.refusals:
            raise self.refusals.pop(0)
        yield from self.pages[index]

    @property
    def photos(self):
        for index in range(len(self.pages)):
            yield from self._get_photos_at(index, None, 100)


def _throttled_library(api, refusals):
    album = PagedAlbum([[_asset("A", "IMG_1.HEIC")], [_asset("B", "IMG_2.HEIC")], [_asset("C", "IMG_3.HEIC")]], refusals)
    api.photos = create_autospec(PhotosService, instance=True)
    api.photos.all = album
    return album


def test_photo_listing_waits_and_asks_for_the_same_page_again(provider, api):
    from pyicloud.services.photos.exceptions import PhotosApiError, PhotosRateLimited

    waits = []
    provider._sleep = waits.append
    album = _throttled_library(api, [
        PhotosApiError("Service Unavailable (503)", payload={"retryAfter": 605, "serverErrorCode": "TRY_AGAIN_LATER"}, status=503),
        PhotosApiError("Service Unavailable (503)", payload={"retryAfter": 86400}, status=503),
        PhotosRateLimited("Too Many Requests"),
    ])
    assert [p.id for p in provider.iter_photos(None, None)] == ["A", "B", "C"]
    assert album.asked == [0, 1, 1, 1, 1, 2]
    assert waits == [605, 900, 900]  # Apple's figure, capped; none named: the usual wait


def test_photo_listing_ends_with_a_clear_signal_when_throttling_persists(provider, api):
    from pyicloud.services.photos.exceptions import PhotosApiError
    from snugport.providers.base import Throttled

    waits = []
    provider._sleep = waits.append
    album = _throttled_library(api, [])
    list(provider.iter_photos(None, None))  # pyicloud keeps the album: a later run must not wait more often
    album.refusals = [PhotosApiError("Service Unavailable (503)", status=503)] * 99
    with pytest.raises(Throttled, match="drosselt"):
        list(provider.iter_photos(None, None))
    assert waits == [60, 300, 900]


def test_other_photo_errors_do_not_wait(provider, api):
    from pyicloud.services.photos.exceptions import PhotosApiError

    provider._sleep = lambda seconds: pytest.fail("waited")
    _throttled_library(api, [PhotosApiError("Bad Request (400)", payload={"serverErrorCode": "ATOMIC_ERROR"}, status=400)])
    with pytest.raises(ProviderError, match="Bad Request"):
        list(provider.iter_photos(None, None))


def test_real_pyicloud_still_reads_a_page_where_the_waiting_hooks_in():
    assert callable(PhotoAlbum._get_photos_at)


def test_newest_first_uses_the_recently_added_index(provider, photos):
    assert [p.filename for p in provider.iter_photos(None, None, newest_first=True)] == ["NEWEST.HEIC", "SECOND.HEIC"]
    photos.libraries["root"].recently_added.assert_called_once_with()
    # albums have no such index: the flag is ignored there
    assert [p.id for p in provider.iter_photos(None, "Urlaub", newest_first=True)] == ["A"]


# --- edited ("adjusted") and RAW versions --------------------------------------
def _edit(asset, url="https://cvws.example/edit", kind="public.jpeg", prefix="resJPEGFull"):
    asset.asset_record = {"fields": {
        f"{prefix}Res": {"value": {"downloadURL": url, "size": 777}},
        f"{prefix}FileType": {"value": kind},
        f"{prefix}Fingerprint": {"value": "fp-edit"},
    }}


def test_edited_version_is_read_from_the_asset_record(provider, api):
    svc = create_autospec(PhotosService, instance=True)
    album = create_autospec(PhotoAlbum, instance=True)
    edited, plain, clip = _asset("E", "IMG_9.HEIC"), _asset("P", "IMG_8.HEIC"), _asset("V", "IMG_7.MOV", kind="movie")
    _edit(edited)
    _edit(clip, kind="com.apple.quicktime-movie", prefix="resVidFull")
    raw = _asset("R", "IMG_6.JPG")
    raw.resources["alternative"] = PhotoResource("alternative", "IMG_6.DNG", "https://cvws.example/raw", 5555,
                                                 "com.adobe.raw-image", checksum="fp-raw")
    album.photos = iter([edited, plain, clip, raw])
    svc.all, svc.libraries = album, {}
    api.photos = svc
    got = {p.id: p for p in provider.iter_photos(None, None)}
    adj = got["E"].extra["adjusted"]
    ext = PhotoAsset.FILE_TYPE_EXTENSIONS["public.jpeg"]
    assert (adj.filename, adj.size, adj.etag) == ("IMG_9" + ext, 777, "fp-edit")  # an edited HEIC is delivered as JPEG
    assert got["P"].extra == {}
    assert got["V"].extra["adjusted"].size == 777
    alt = got["R"].extra["alternative"]
    assert (alt.filename, alt.size, alt.etag) == ("IMG_6.DNG", 5555, "fp-raw")


def test_download_of_edited_and_raw_versions(provider, api, tmp_path):
    api.session.get.side_effect = lambda url, stream=False, timeout=None, headers=None: FakeResponse(url.encode())
    from snugport.providers.base import RemotePhoto

    a = _asset("E", "IMG_9.HEIC")
    _edit(a)
    a.resources["alternative"] = PhotoResource("alternative", "IMG_9.DNG", "https://cvws.example/raw", 1, "raw")
    photo = RemotePhoto("E", "IMG_9.HEIC", a.created, 100, handle=a)
    provider.download_photo(photo, tmp_path / "e", version="adjusted")
    provider.download_photo(photo, tmp_path / "r", version="alternative")
    assert (tmp_path / "e").read_bytes() == b"https://cvws.example/edit"
    assert (tmp_path / "r").read_bytes() == b"https://cvws.example/raw"
    plain = RemotePhoto("P", "IMG_8.HEIC", a.created, 100, handle=_asset("P", "IMG_8.HEIC"))
    with pytest.raises(ProviderError, match="no download URL"):
        provider.download_photo(plain, tmp_path / "x", version="adjusted")


def test_file_names_carry_the_extension_of_the_real_file_type(provider, api):
    """As icloudpd does: iCloud's raw name may say .png or .jpeg, the file is written as .PNG / .JPG."""
    svc = create_autospec(PhotosService, instance=True)
    album = create_autospec(PhotoAlbum, instance=True)
    shot = _asset("S", "IMG_1267.png")
    shot.resources = {"original": PhotoResource("original", "IMG_1267.PNG", "https://cvws.example/o", 10, "public.png", checksum="c")}
    album.photos = iter([shot])
    svc.all, svc.libraries = album, {}
    api.photos = svc
    assert [p.filename for p in provider.iter_photos(None, None)] == ["IMG_1267.PNG"]


def test_real_pyicloud_builds_type_based_resource_names():
    from pyicloud.services.photos.mappers import build_photo_resource

    master = {"fields": {"resOriginalRes": {"value": {"downloadURL": "u", "size": 1}},
                         "resOriginalFileType": {"value": "public.png"}}}
    res = build_photo_resource(key="original", prefix="resOriginal", master_record=master, filename="IMG_1267.png",
                               item_type_extensions=PhotoAsset.FILE_TYPE_EXTENSIONS, is_live_photo=False,
                               item_type_lookup=PhotoAsset.ITEM_TYPES)
    assert res.filename == "IMG_1267.PNG"


def test_service_not_activated_is_a_session_problem_not_a_random_failure(provider, api):
    """What the NAS showed after every update: 'Webservice not available: ckdatabasews'."""
    type(api).photos = property(lambda self: (_ for _ in ()).throw(pe.PyiCloudServiceNotActivatedException("Webservice not available: ckdatabasews")))
    try:
        with pytest.raises(AuthRequired):
            list(provider.iter_photos(None, None))
    finally:
        del type(api).photos


def test_a_photo_library_without_web_index_is_not_a_session_problem(provider, api):
    """Seen with an account whose photos had never been opened on icloud.com."""
    type(api).photos = property(lambda self: (_ for _ in ()).throw(pe.PyiCloudServiceNotActivatedException(
        "iCloud Photo Library not finished indexing. Please try again in a few minutes.")))
    try:
        with pytest.raises(ProviderError) as caught:
            list(provider.iter_photos(None, None))
    finally:
        del type(api).photos
    assert not isinstance(caught.value, AuthRequired) and "icloud.com" in str(caught.value)


# --- long runs: broken transfers resume, throttling backs off -------------------
class Flow:
    """A scripted server: each entry is one response to a request."""

    def __init__(self, provider, *steps):
        self.steps, self.requests, self.waits = list(steps), [], []
        provider._sleep = self.waits.append

    def get(self, headers):
        self.requests.append(dict(headers))
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


class Part:
    def __init__(self, body=b"", status=200, then=None):
        self.body, self.status_code, self.then = body, status, then

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")

    def iter_content(self, chunk):
        yield self.body
        if self.then:
            raise self.then


def test_broken_transfer_resumes_where_it_stopped(provider, tmp_path):
    drop = requests.exceptions.ChunkedEncodingError("connection reset")
    flow = Flow(provider, Part(b"AAAA", then=drop), Part(b"BBBB", status=206, then=drop), Part(b"CC", status=206))
    provider._transfer(flow.get, tmp_path / "video.mov")
    assert (tmp_path / "video.mov").read_bytes() == b"AAAABBBBCC"
    assert flow.requests == [{}, {"Range": "bytes=4-"}, {"Range": "bytes=8-"}]
    assert flow.waits == []  # progress each time: no need to wait


def test_server_that_ignores_the_range_starts_the_file_over(provider, tmp_path):
    drop = requests.exceptions.ChunkedEncodingError("reset")
    flow = Flow(provider, Part(b"AAAA", then=drop), Part(b"AAAABBBB", status=200))
    provider._transfer(flow.get, tmp_path / "f")
    assert (tmp_path / "f").read_bytes() == b"AAAABBBB"


def test_dead_connection_gives_up_after_a_few_waits(provider, tmp_path):
    down = requests.exceptions.ConnectionError("no route")
    flow = Flow(provider, down, down, down, down)
    with pytest.raises(ProviderError, match="mehrfach abgebrochen"):
        provider._transfer(flow.get, tmp_path / "f")
    assert flow.waits == [5, 30, 120]


@pytest.mark.parametrize("signal", [Part(status=503), Part(status=429),
                                    pe.PyiCloudAPIResponseException("Service Unavailable", 503),
                                    pe.PyiCloudAPIResponseException("ACCESS_DENIED", "ACCESS_DENIED")])
def test_throttling_backs_off_then_continues(provider, tmp_path, signal):
    flow = Flow(provider, signal, signal, Part(b"ok"))
    provider._transfer(flow.get, tmp_path / "f")
    assert (tmp_path / "f").read_bytes() == b"ok" and flow.waits == [60, 300]


def test_persistent_throttling_ends_with_a_clear_signal(provider, tmp_path):
    from snugport.providers.base import Throttled

    flow = Flow(provider, *[Part(status=503)] * 4)
    with pytest.raises(Throttled, match="drosselt"):
        provider._transfer(flow.get, tmp_path / "f")
    assert flow.waits == [60, 300, 900]


def test_other_api_errors_are_not_mistaken_for_throttling(provider, tmp_path):
    flow = Flow(provider, pe.PyiCloudAPIResponseException("Gone", 410))
    with pytest.raises(pe.PyiCloudAPIResponseException):
        provider._transfer(flow.get, tmp_path / "f")
    assert flow.waits == []


def test_edited_live_photo_offers_the_video_of_the_edit(provider, api, tmp_path):
    """An edited Live Photo has resVidCompl on its asset record: the Live video with the
    edit applied, carrying the same Apple content identifier as the edited still."""
    api.session.get.side_effect = lambda url, stream=False, timeout=None, headers=None: FakeResponse(url.encode())
    svc = create_autospec(PhotosService, instance=True)
    album = create_autospec(PhotoAlbum, instance=True)
    live, clip = _asset("L", "IMG_9.HEIC"), _asset("V", "IMG_7.MOV", kind="movie")
    _edit(live)
    live.asset_record["fields"]["resVidComplRes"] = {"value": {"downloadURL": "https://cvws.example/editvid", "size": 888}}
    live.asset_record["fields"]["resVidComplFingerprint"] = {"value": "fp-vid"}
    _edit(clip, kind="com.apple.quicktime-movie", prefix="resVidFull")
    album.photos = iter([live, clip])
    svc.all, svc.libraries = album, {}
    api.photos = svc
    got = {p.id: p for p in provider.iter_photos(None, None)}
    vid = got["L"].extra["adjusted_live"]
    assert (vid.size, vid.etag) == (888, "fp-vid")
    assert "adjusted_live" not in got["V"].extra
    provider.download_photo(got["L"], tmp_path / "v", live_video=True, version="adjusted")
    assert (tmp_path / "v").read_bytes() == b"https://cvws.example/editvid"
