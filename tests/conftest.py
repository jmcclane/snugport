import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from snugport.config import Config
from snugport.notify import Notifier
from snugport.providers.fake import FakeProvider
from snugport.service import Service
from snugport.state import State


class Clock:
    def __init__(self):
        self.now = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


class Env:
    """A service wired to a fake iCloud account and a captured webhook."""

    def __init__(self, tmp_path, **cfg_extra):
        self.clock = Clock()
        self.sent: list[dict] = []
        self.cfg = Config.model_validate({
            "data_dir": str(tmp_path / "data"),
            "accounts": [{"name": "home", "apple_id": "demo@example.com", "provider": "fake"}],
            "photos": [{"name": "fotos", "account": "home", "target": str(tmp_path / "photos"),
                        "versions": ["original"], "one_visible_file": False}],  # icloudpd-style unless a test says otherwise
            "drive": [{"name": "drive", "account": "home", "target": str(tmp_path / "drive")}],
            "notifications": [{"type": "webhook", "url": "http://hook.test/"}],  # default: alerts only
            **cfg_extra,
        })
        self.state = State(":memory:")

        def handler(request: httpx.Request) -> httpx.Response:
            self.sent.append(json.loads(request.content))
            return httpx.Response(200)

        self.notifier = Notifier(self.cfg.notifications, self.state,
                                 http=httpx.Client(transport=httpx.MockTransport(handler)), clock=self.clock)
        self.provider = FakeProvider()
        self.svc = Service(self.cfg, self.state, {"home": self.provider}, self.notifier, self.clock)
        self.auth = self.svc.auth["home"]

    def events(self) -> list[str]:
        return [m["event"] for m in self.sent]

    def sign_in(self):
        self.auth.login("demo")
        self.auth.submit_2fa("123456")
        self.sent.clear()


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)
