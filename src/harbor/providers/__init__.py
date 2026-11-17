from __future__ import annotations

from pathlib import Path

from ..config import AccountCfg
from .base import (AuthRequired, AuthStatus, LoginFailed, PhotoVersion, Provider, ProviderError, RemoteFile,
                   RemotePhoto)

__all__ = [
    "AuthRequired", "AuthStatus", "LoginFailed", "Provider", "ProviderError",
    "PhotoVersion", "RemoteFile", "RemotePhoto", "make_provider",
]


def make_provider(account: AccountCfg, data_dir: Path) -> Provider:
    if account.provider == "fake":
        from .fake import FakeProvider

        return FakeProvider(account.apple_id)
    from .pyicloud_provider import PyiCloudProvider

    return PyiCloudProvider(account.apple_id, data_dir / "sessions" / account.name, account.china_mainland)
