"""Runtime self-test: proves that the bundled interpreter and every compiled
dependency work on this machine, without touching Apple or the real data.

Used by the DSM package's postinst (so a broken install fails loudly) and
for troubleshooting: ``harbor selftest``.
"""

from __future__ import annotations

import platform
import sys
import tempfile
from pathlib import Path


def run() -> int:
    steps: list[tuple[str, str]] = []

    def step(name: str, fn) -> bool:
        try:
            steps.append((name, f"ok  {fn() or ''}".rstrip()))
            return True
        except Exception as exc:  # report every failure, not just the first
            steps.append((name, f"FAILED  {type(exc).__name__}: {exc}"))
            return False

    def imports():
        import cryptography.hazmat.bindings._rust  # noqa: F401  compiled
        import fastapi  # noqa: F401
        import httpx  # noqa: F401
        import pydantic_core  # compiled
        import uvicorn  # noqa: F401
        import yaml

        from importlib.metadata import version

        import pyicloud  # noqa: F401

        return f"pyicloud {version('pyicloud')}, pydantic-core {pydantic_core.__version__}, " \
               f"libyaml={'yes' if yaml.__with_libyaml__ else 'no'}"

    def tls():
        import ssl

        import certifi

        ctx = ssl.create_default_context(cafile=certifi.where())
        return f"{ssl.OPENSSL_VERSION}, {ctx.cert_store_stats()['x509_ca']} CA certificates"

    def scrypt():
        from .runtime import hash_password, verify_password

        assert verify_password("x" * 8, hash_password("x" * 8))

    def sqlite():
        import sqlite3

        return f"SQLite {sqlite3.sqlite_version}"

    def pyicloud_offline(tmp: Path):
        from .providers.pyicloud_provider import PyiCloudProvider

        st = PyiCloudProvider("selftest@example.invalid", tmp / "session").probe()
        assert not st.authenticated
        return "session probe works without a stored session"

    def demo_sync(tmp: Path):
        from .config import Config
        from .service import Service

        cfg = Config.model_validate({
            "data_dir": str(tmp / "data"),
            "accounts": [{"name": "t", "apple_id": "selftest@example.invalid", "provider": "fake"}],
            "photos": [{"name": "p", "account": "t", "target": str(tmp / "photos")}],
            "drive": [{"name": "d", "account": "t", "target": str(tmp / "drive")}],
        })
        svc = Service(cfg)
        svc.auth["t"].login("demo")
        assert svc.auth["t"].submit_2fa("123456") == "ok"
        runs = [svc.run_job("p"), svc.run_job("d")]
        assert [r["status"] for r in runs] == ["ok", "ok"], runs
        n = sum(1 for f in tmp.rglob("*") if f.is_file() and f.suffix in (".HEIC", ".MOV", ".pdf", ".txt", ".md"))
        assert n == 32, n
        svc.state.close()
        return f"{n} files synced from the demo account"

    def web(tmp: Path):
        import warnings

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            from fastapi.testclient import TestClient

        from .runtime import Runtime
        from .web import create_app

        # Explicit data_dir: the self-test must never touch the real state.
        (tmp / "web").mkdir()
        (tmp / "web" / "config.yaml").write_text(f"data_dir: {tmp / 'web'}\n")
        rt = Runtime(tmp / "web" / "config.yaml")
        r = TestClient(create_app(rt, run_scheduler=False)).get("/api/status")
        assert r.status_code == 200 and r.json()["healthy"]
        rt.service.state.close()

    print(f"iCloud Harbor self-test - Python {platform.python_version()} on {platform.machine()} "
          f"({platform.libc_ver()[0]} {platform.libc_ver()[1]})")
    ok = step("imports", imports)
    ok &= step("tls", tls)
    ok &= step("scrypt", scrypt)
    ok &= step("sqlite", sqlite)
    with tempfile.TemporaryDirectory(prefix="harbor-selftest-") as d:
        tmp = Path(d)
        ok &= step("pyicloud", lambda: pyicloud_offline(tmp))
        ok &= step("sync", lambda: demo_sync(tmp))
        ok &= step("web", lambda: web(tmp))
    for name, result in steps:
        print(f"  {name:<9} {result}")
    print("SELFTEST OK" if ok else "SELFTEST FAILED")
    sys.stdout.flush()
    return 0 if ok else 1
