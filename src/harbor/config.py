"""Configuration model, loaded from a YAML file.

String values may reference environment variables as ``${NAME}`` so that
secrets (bot tokens, SMTP passwords) stay out of the file.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

EVENTS = (
    "auth_required",
    "auth_expiring",
    "auth_restored",
    "auth_error",
    "sync_started",
    "sync_failed",
    "sync_recovered",
    "sync_summary",
    "job_stale",
    "delete_brake",
    "test",
)
# Routine messages are opt-in per account; by default an account reports the alerts only.
ROUTINE_EVENTS = ("sync_started", "sync_summary")
ALERT_EVENTS = tuple(e for e in EVENTS if e not in ROUTINE_EVENTS and e != "test")


DAILY_AT = r"^([01]\d|2[0-3]):[0-5]\d$"


def _time_from_yaml(cls, value):
    # YAML reads an unquoted 13:15 as the number 795 (base 60); take it as the time it was meant to be.
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 24 * 60:
        return f"{value // 60:02d}:{value % 60:02d}"
    return value


class AccountCfg(BaseModel):
    name: str
    apple_id: str
    provider: Literal["pyicloud", "fake"] = "pyicloud"
    # The password is never written to the state database. It comes from an
    # env var, a file (Docker secret) or is typed into the dashboard and kept
    # in memory only.
    password_env: str | None = None
    password_file: Path | None = None
    china_mainland: bool = False
    # When this account's jobs run: every N minutes, or once a day at HH:MM (local time).
    interval_minutes: int = Field(360, ge=1)
    daily_at: str | None = Field(None, pattern=DAILY_AT)
    # What this account reports. Problems and all-clears by default; add
    # sync_started / sync_summary for a message on every run, or "*" for everything.
    notify: list[str] = Field(default_factory=lambda: list(ALERT_EVENTS))

    _yaml_time = field_validator("daily_at", mode="before")(_time_from_yaml)

    def wants(self, event: str) -> bool:
        return event == "test" or "*" in self.notify or event in self.notify

    def resolve_password(self) -> str | None:
        if self.password_file and self.password_file.is_file():
            return self.password_file.read_text().strip() or None
        if self.password_env:
            return os.environ.get(self.password_env) or None
        return None


class AuthCfg(BaseModel):
    check_interval_minutes: int = Field(60, ge=1)
    # Apple does not publish the lifetime of a trusted session. In practice it
    # is 30-60 days; this value only drives the early warning. The periodic
    # probe is what detects the real expiry.
    session_lifetime_days: int = Field(60, ge=1)
    warn_days_before_expiry: int = Field(7, ge=0)
    reminder_interval_hours: int = Field(24, ge=1)


class _JobBase(BaseModel):
    name: str
    account: str
    target: Path
    # A schedule of the job's own: every N minutes, or once a day at HH:MM (local time).
    # Neither = the account's schedule.
    interval_minutes: int | None = Field(None, ge=1)
    daily_at: str | None = Field(None, pattern=DAILY_AT)
    enabled: bool = True

    _yaml_time = field_validator("daily_at", mode="before")(_time_from_yaml)

    @model_validator(mode="after")
    def _one_schedule(self) -> "_JobBase":
        if self.interval_minutes is not None and self.daily_at is not None:
            raise ValueError("a job runs either at an interval ('interval_minutes') or at a time of day ('daily_at'), not both")
        return self


class PhotosJob(_JobBase):
    kind: Literal["photos"] = "photos"
    library: str | None = None  # None = primary library
    albums: list[str] = []  # empty = whole library
    folder_template: str = "{year}/{month}"
    include_videos: bool = True
    live_photo_videos: bool = True
    recent: int | None = Field(None, ge=1)  # only the N most recently added assets
    # With ``recent``: go through the whole library every N days all the same. Only that
    # notices edits and date changes of older photos. None = never.
    full_every_days: int | None = Field(None, ge=1)
    redownload_missing: bool = False
    # original = as taken; adjusted = with edits applied (falls back to the original
    # for unedited photos); alternative = second file of a RAW+JPEG pair
    # Default: what the Photos app shows. Add "original" to also keep the untouched
    # original of edited items, "alternative" for the RAW twin.
    versions: list[Literal["original", "adjusted", "alternative"]] = Field(["adjusted"], min_length=1)
    # Name of a Live Photo's video: "original" = IMG_1.MOV, "suffix" = IMG_1_HEVC.MOV for
    # HEIC stills (the icloudpd default; needed to take over an icloudpd folder).
    live_photo_mov_name: Literal["original", "suffix"] = "original"
    # For folders that a photo gallery (Synology Photos) shows: one visible file per photo
    # or video - the edit, else the original - plus the Live Photo video. The original of
    # an edited item and the RAW twin lie beside it as IMG_1.HEIC.original, which the
    # gallery ignores. Nothing is lost, and everything stays in one folder tree.
    # false = original and edit side by side as two pictures, the way icloudpd stores them.
    one_visible_file: bool = True
    # What happens locally when a photo disappears from iCloud.
    on_remote_delete: Literal["keep", "trash", "delete"] = "keep"
    max_delete_percent: int = Field(10, ge=0, le=100)
    max_delete_count: int = Field(50, ge=0)

    @model_validator(mode="after")
    def _recent_needs_whole_library(self) -> "PhotosJob":
        # Only the library as a whole has a "recently added" index.
        if self.recent and self.albums:
            raise ValueError("'recent' cannot be combined with 'albums'")
        if self.on_remote_delete != "keep" and self.albums:
            # An album never lists the whole library, so "deleted" cannot be told from "not in it".
            # With 'recent', deletions are followed on the full runs only.
            raise ValueError("'on_remote_delete' other than 'keep' needs the whole library (no 'albums')")
        return self


class DriveJob(_JobBase):
    kind: Literal["drive"] = "drive"
    remote_path: str = "/"
    ignore: list[str] = [".DS_Store", "*.tmp"]
    on_remote_delete: Literal["keep", "trash", "delete"] = "trash"
    max_delete_percent: int = Field(10, ge=0, le=100)
    max_delete_count: int = Field(50, ge=0)


class NotifyChannel(BaseModel):
    """One notification target. Type-specific options are extra fields."""

    model_config = ConfigDict(extra="allow")

    type: Literal["ntfy", "telegram", "pushover", "discord", "webhook", "email", "synology", "log"]
    name: str | None = None
    # Which of the messages that accounts report this channel delivers. Usually everything.
    events: list[str] = ["*"]

    def wants(self, event: str) -> bool:
        return event == "test" or "*" in self.events or event in self.events

    def opt(self, key: str, default: Any = None) -> Any:
        return (self.model_extra or {}).get(key, default)


class UiCfg(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8477
    username: str = Field("admin", min_length=1)
    password_env: str = "HARBOR_UI_PASSWORD"
    # Send the session cookie over HTTPS only. For a dashboard that is reached through an
    # HTTPS reverse proxy; with plain http://host:port a sign-in is then no longer possible.
    https_only: bool = False

    def resolve_password(self) -> str | None:
        return os.environ.get(self.password_env) or None


class Config(BaseModel):
    data_dir: Path = Field(default_factory=lambda: Path(os.environ.get("HARBOR_DATA_DIR", "/data")))
    accounts: list[AccountCfg] = []
    auth: AuthCfg = AuthCfg()
    photos: list[PhotosJob] = []
    drive: list[DriveJob] = []
    notifications: list[NotifyChannel] = []
    ui: UiCfg = UiCfg()
    # Language of the dashboard, of messages and of notifications.
    language: Literal["de", "en"] = "de"
    # Alert when a job has not finished successfully for this long.
    stale_after_hours: int = Field(48, ge=1)

    @property
    def jobs(self) -> list[PhotosJob | DriveJob]:
        return [*self.photos, *self.drive]

    def account(self, name: str) -> AccountCfg:
        for a in self.accounts:
            if a.name == name:
                return a
        raise KeyError(name)

    @model_validator(mode="after")
    def _check(self) -> "Config":
        names = [a.name for a in self.accounts]
        if len(set(names)) != len(names):
            raise ValueError("account names must be unique")
        job_names = [j.name for j in self.jobs]
        if len(set(job_names)) != len(job_names):
            raise ValueError("job names must be unique across photos and drive")
        for j in self.jobs:
            if j.account not in names:
                raise ValueError(f"job '{j.name}' references unknown account '{j.account}'")
        for owner in (*self.notifications, *self.accounts):
            for ev in (owner.events if isinstance(owner, NotifyChannel) else owner.notify):
                if ev != "*" and ev not in EVENTS:
                    raise ValueError(f"unknown notification event '{ev}' (known: {', '.join(EVENTS)})")
        return self


def _expand(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, list):
        return [_expand(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    return value


def parse_config(text: str, default_data_dir: Path | None = None) -> Config:
    """Parse YAML text. Without an explicit ``data_dir`` the state lives in
    $HARBOR_DATA_DIR or, failing that, next to the configuration file."""
    raw = yaml.safe_load(text) or {}
    if not isinstance(raw, dict):
        raise ValueError("the configuration must be a YAML mapping")
    if "data_dir" not in raw and not os.environ.get("HARBOR_DATA_DIR") and default_data_dir:
        raw["data_dir"] = str(default_data_dir)
    return Config.model_validate(_expand(raw))


# --- form view: the same configuration as plain data, for the dashboard --------
# Placeholders like ${NAME} are kept as written, so a secret never ends up in
# the form or gets baked into the file when the form is saved.
def _raw(text: str) -> dict:
    raw = yaml.safe_load(text) or {}
    if not isinstance(raw, dict):
        raise ValueError("the configuration must be a YAML mapping")
    return raw


def text_to_form(text: str) -> dict:
    """YAML text -> complete settings (defaults filled in) for the form."""
    raw = _raw(text)
    form = Config.model_validate(raw).model_dump(mode="json")
    form["data_dir"] = raw.get("data_dir")  # None = "not set"; the form does not edit it
    return form


def form_to_text(form: dict) -> str:
    """Form settings -> YAML text holding only what differs from the defaults."""
    form = dict(form)
    if form.get("data_dir") is None:
        form.pop("data_dir", None)
    cfg = Config.model_validate(form)
    data = cfg.model_dump(mode="json", exclude_defaults=True)
    if "data_dir" in form:
        data = {"data_dir": str(form["data_dir"]), **data}
    else:
        data.pop("data_dir", None)
    if not data:
        return STARTER
    head = "configuration (created in the dashboard)" if cfg.language == "en" else "Konfiguration (im Dashboard erzeugt)"
    return f"# iCloud Harbor - {head}\n" + yaml.safe_dump(
        data, sort_keys=False, allow_unicode=True, default_flow_style=False, width=100)


STARTER = """\
# iCloud Harbor - Konfiguration
# Ein vollstaendiges Beispiel zeigt das Dashboard unter "Konfiguration".
accounts: []
photos: []
drive: []
notifications: []
"""


def load_config(path: str | Path, create: bool = False) -> Config:
    path = Path(path)
    if create and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(STARTER)
    return parse_config(path.read_text(), path.parent)
