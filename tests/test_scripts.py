"""Behaviour of the DSM package scripts, run for real in a simulated package
environment: SYNOPKG_PKGDEST / SYNOPKG_PKGVAR point at temp folders and the
bundled interpreter is replaced by this machine's Python.
"""

import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SPK = ROOT / "packaging" / "spk"
SHELLS = [s for s in ("sh", "bash", "dash") if shutil.which(s)]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Pkg:
    def __init__(self, tmp: Path):
        self.dest, self.var, self.msg = tmp / "target", tmp / "var", tmp / "message"
        shutil.copytree(SPK / "bin", self.dest / "bin")
        (self.dest / "app").symlink_to(ROOT / "src")
        for arch in ("x86_64", "aarch64"):
            (self.dest / "runtime" / arch / "site-packages").mkdir(parents=True)
            self.fake_python(arch, f'exec "{sys.executable}" "$@"')
        self.port = free_port()
        self.var.mkdir()
        (self.var / "config.yaml").write_text(f"ui: {{host: 127.0.0.1, port: {self.port}}}\n")
        self.env = {"PATH": os.environ["PATH"], "SYNOPKG_PKGDEST": str(self.dest), "SYNOPKG_PKGVAR": str(self.var),
                    "SYNOPKG_TEMP_LOGFILE": str(self.msg), "SYNOPKG_PKGNAME": "snugport"}
        self.shell = "sh"

    def fake_python(self, arch: str, body: str) -> None:
        exe = self.dest / "runtime" / arch / "python" / "bin" / "python3"
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_text(f"#!/bin/sh\n{body}\n")
        exe.chmod(0o755)

    def fake_uname(self, tmp: Path, machine: str) -> None:
        (tmp / "fakebin").mkdir()
        (tmp / "fakebin" / "uname").write_text(f"#!/bin/sh\necho {machine}\n")
        (tmp / "fakebin" / "uname").chmod(0o755)
        self.env["PATH"] = f"{tmp / 'fakebin'}:{self.env['PATH']}"

    def script(self, name: str, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run([self.shell, str(SPK / "scripts" / name), *args], env={**self.env, **env},
                              capture_output=True, text=True, timeout=120)

    def sss(self, action: str) -> int:
        return self.script("start-stop-status", action).returncode

    def http(self, path: str) -> int:
        try:
            return urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5).status
        except urllib.error.HTTPError as exc:
            return exc.code

    def wait_http(self) -> None:
        for _ in range(50):
            try:
                self.http("/healthz")
                return
            except OSError:
                time.sleep(0.2)
        raise AssertionError("service did not answer:\n" + (self.var / "snugport.log").read_text())


@pytest.fixture
def pkg(tmp_path):
    p = Pkg(tmp_path)
    yield p
    p.sss("stop")


# --- preinst ------------------------------------------------------------------
def test_preinst_accepts_supported_cpu(pkg, tmp_path):
    for machine in ("x86_64", "aarch64"):
        shutil.rmtree(tmp_path / "fakebin", ignore_errors=True)
        pkg.fake_uname(tmp_path, machine)
        assert pkg.script("preinst").returncode == 0


def test_preinst_rejects_unsupported_cpu_with_message(pkg, tmp_path):
    pkg.fake_uname(tmp_path, "armv7l")
    assert pkg.script("preinst").returncode == 1
    assert "armv7l" in pkg.msg.read_text()


# --- launcher -----------------------------------------------------------------
def test_launcher_selects_runtime_by_cpu(pkg, tmp_path):
    pkg.fake_python("x86_64", "echo intel")
    pkg.fake_python("aarch64", "echo arm")
    run = lambda: subprocess.run([str(pkg.dest / "bin" / "snugport")], env=pkg.env, capture_output=True, text=True)
    pkg.fake_uname(tmp_path, "x86_64")
    assert run().stdout.strip() == "intel"
    shutil.rmtree(tmp_path / "fakebin")
    pkg.fake_uname(tmp_path, "aarch64")
    assert run().stdout.strip() == "arm"
    shutil.rmtree(tmp_path / "fakebin")
    pkg.fake_uname(tmp_path, "armv7l")
    r = run()
    assert r.returncode == 126 and "unsupported CPU" in r.stderr


def test_launcher_points_config_and_data_at_package_var(pkg):
    pkg.fake_python("x86_64", 'echo "$SNUGPORT_CONFIG|$SNUGPORT_DATA_DIR|$PYTHONPATH|$HOME"')
    pkg.fake_python("aarch64", 'echo "$SNUGPORT_CONFIG|$SNUGPORT_DATA_DIR|$PYTHONPATH|$HOME"')
    out = subprocess.run([str(pkg.dest / "bin" / "snugport")], env=pkg.env, capture_output=True, text=True).stdout
    config, data, pythonpath, home = out.strip().split("|")
    assert config == f"{pkg.var}/config.yaml" and data == str(pkg.var) and home == str(pkg.var)
    app, site = pythonpath.split(":")
    assert Path(app).resolve() == ROOT / "src" and site.endswith("/site-packages")


# --- postinst -----------------------------------------------------------------
def test_postinst_runs_selftest_and_stores_password_hash(pkg):
    r = pkg.script("postinst", wizard_ui_password="geheim-123 $x'\"")
    assert r.returncode == 0, r.stderr + pkg.msg.read_text() if pkg.msg.exists() else r.stderr
    assert "SELFTEST OK" in (pkg.var / "selftest.log").read_text()
    stored = (pkg.var / "ui_password").read_text()
    assert stored.startswith("scrypt$") and "geheim" not in stored
    assert (pkg.var / "ui_password").stat().st_mode & 0o777 == 0o600
    from snugport.runtime import verify_password
    assert verify_password("geheim-123 $x'\"", stored)


def test_postinst_on_upgrade_keeps_existing_password(pkg):
    assert pkg.script("postinst", wizard_ui_password="erstes-passwort").returncode == 0
    before = (pkg.var / "ui_password").read_text()
    assert pkg.script("postinst").returncode == 0  # upgrade: no wizard value
    assert (pkg.var / "ui_password").read_text() == before


def test_postinst_fails_loudly_when_runtime_is_broken(pkg):
    for arch in ("x86_64", "aarch64"):
        pkg.fake_python(arch, "echo 'cannot execute binary file' >&2; exit 126")
    assert pkg.script("postinst", wizard_ui_password="geheim-123").returncode == 1
    msg = pkg.msg.read_text()
    assert "does not work on this NAS" in msg and "cannot execute binary file" in msg
    assert not (pkg.var / "ui_password").exists()


def test_postinst_rejects_short_password(pkg):
    assert pkg.script("postinst", wizard_ui_password="kurz").returncode == 1
    assert "password" in pkg.msg.read_text()


# --- start-stop-status --------------------------------------------------------
@pytest.mark.parametrize("shell", SHELLS)
def test_service_lifecycle(pkg, shell):
    pkg.shell = shell
    assert pkg.script("postinst", wizard_ui_password="geheim-123").returncode == 0
    assert pkg.sss("status") == 3
    assert pkg.sss("start") == 0
    assert pkg.sss("status") == 0
    pid = (pkg.var / "snugport.pid").read_text().strip()
    assert pkg.http("/healthz") == 200  # "start" only returns once the port really answers
    assert pkg.http("/healthz") == 200
    assert pkg.http("/api/status") == 401  # dashboard is password protected after install
    assert pkg.sss("start") == 0  # idempotent
    assert (pkg.var / "snugport.pid").read_text().strip() == pid
    assert pkg.script("start-stop-status", "log").stdout.strip() == str(pkg.var / "snugport.log")
    assert pkg.sss("stop") == 0
    assert pkg.sss("status") == 3
    assert not (pkg.var / "snugport.pid").exists()
    with pytest.raises(OSError):
        pkg.http("/healthz")
    assert pkg.sss("stop") == 0  # stopping twice is fine
    # the state survives a restart
    assert (pkg.var / "snugport.db").exists() and (pkg.var / "config.yaml").exists()


def test_start_reports_failure_when_port_is_taken(pkg):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", pkg.port))
        s.listen()
        assert pkg.sss("start") == 1
    assert pkg.sss("status") == 3
    assert "address already in use" in (pkg.var / "snugport.log").read_text().lower()


def test_stale_pid_file_is_detected_and_start_recovers(pkg):
    dead = subprocess.Popen(["true"])
    dead.wait()
    (pkg.var / "snugport.pid").write_text(f"{dead.pid}\n")
    assert pkg.sss("status") == 1  # dead, pid file exists
    assert pkg.sss("start") == 0
    assert pkg.sss("status") == 0
    assert (pkg.var / "snugport.pid").read_text().strip() != str(dead.pid)


def test_unknown_action_fails(pkg):
    assert pkg.sss("frobnicate") == 1


@pytest.mark.parametrize("name", ["preuninst", "postuninst", "preupgrade", "postupgrade"])
def test_noop_scripts_succeed(pkg, name):
    assert pkg.script(name).returncode == 0
