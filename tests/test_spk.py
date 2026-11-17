"""Static checks of the built DSM package (dist/*.spk).

Build it first with ``.venv/bin/python packaging/build_spk.py``; without a
package these tests are skipped. They cannot replace an install on a real
NAS, but they pin down everything that can be verified from the outside:
layout, metadata consistency, CPU architecture and glibc requirements of
every bundled binary.
"""

import hashlib
import io
import json
import re
import struct
import subprocess
import tarfile
import tomllib
from pathlib import Path

import pytest

from harbor.config import UiCfg

ROOT = Path(__file__).resolve().parent.parent
VARIANTS = {"x86_64": ["x86_64"], "aarch64": ["aarch64"], "noarch": ["x86_64", "aarch64"]}
SPKS = {v: next(iter((ROOT / "dist").glob(f"icloudharbor-*-{v}.spk")), None) for v in VARIANTS}
pytestmark = pytest.mark.skipif(not all(SPKS.values()), reason="packages not built")

ARCHES = {"x86_64": (62, "/lib64/ld-linux-x86-64.so.2"), "aarch64": (183, "/lib/ld-linux-aarch64.so.1")}
# DSM 7.2 ships glibc 2.36. Everything bundled must need less.
MAX_GLIBC = (2, 28)


@pytest.fixture(scope="module", params=list(VARIANTS))
def variant(request):
    return request.param


@pytest.fixture(scope="module")
def spk(variant):
    with tarfile.open(SPKS[variant]) as tf:
        yield tf


@pytest.fixture
def arch(variant, request):
    """CPU under test; skipped when this package variant does not carry it."""
    cpu = request.param
    if cpu not in VARIANTS[variant]:
        pytest.skip(f"{variant} package has no {cpu} runtime")
    return cpu


@pytest.fixture(scope="module")
def info(spk):
    text = spk.extractfile("INFO").read().decode()
    pairs = re.findall(r'^(\w+)="(.*)"$', text, re.M)
    assert len(pairs) == len(text.strip().splitlines()), "every INFO line must be key=\"value\""
    return dict(pairs)


@pytest.fixture(scope="module")
def payload(spk):
    data = spk.extractfile("package.tgz").read()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        members = {m.name: m for m in tf.getmembers()}
        files = {}

        def read(name):
            if name not in files:
                m = members[name]
                while m.issym():  # resolve python3 -> python3.12
                    m = members[str(Path(m.name).parent / m.linkname)]
                files[name] = tf.extractfile(m).read()
            return files[name]

        yield members, read, data


def text(spk, name):
    return spk.extractfile(name).read().decode()


# --- outer archive ------------------------------------------------------------
def test_spk_layout(spk):
    names = spk.getnames()
    assert names[0] == "INFO", "DSM reads INFO first"
    for required in ("package.tgz", "conf/privilege", "conf/resource", "PACKAGE_ICON.PNG", "PACKAGE_ICON_256.PNG",
                     "WIZARD_UIFILES/install_uifile", "WIZARD_UIFILES/install_uifile_ger",
                     *(f"scripts/{s}" for s in ("preinst", "postinst", "preuninst", "postuninst", "preupgrade",
                                                "postupgrade", "start-stop-status"))):
        assert required in names, required
    for m in spk.getmembers():
        assert not m.name.startswith(("/", "..")) and (m.uid, m.gid) == (0, 0)


def test_info_fields(info, payload, variant):
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert info["package"] == "icloudharbor"
    assert re.fullmatch(r"[a-zA-Z0-9]+", info["package"]), "package name doubles as the DSM user name"
    assert re.fullmatch(rf"{re.escape(version)}-\d+", info["version"])
    major, minor = map(int, re.match(r"(\d+)\.(\d+)-\d+$", info["os_min_ver"]).groups())
    assert (major, minor) >= (7, 2)
    platforms = info["arch"].split()
    if variant == "noarch":
        assert platforms == ["noarch"]
    else:
        # Synology: one package per CPU family, listing its platform names
        assert "noarch" not in platforms and len(platforms) == len(set(platforms))
        # every platform SynoCommunity targets with its DSM 7.2 toolchains must be accepted
        intel = set("apollolake avoton braswell broadwell broadwellnk broadwellnkv2 broadwellntbap bromolow denverton "
                    "epyc7002 epyc7003 epyc7003ntb geminilake geminilakenk grantley icelaked kvmx64 purley r1000 "
                    "r1000nk v1000 v1000nk".split())
        arm = {"rtd1296", "rtd1619b", "armada37xx"}
        assert (intel <= set(platforms), arm <= set(platforms)) == (variant == "x86_64", variant == "aarch64")
        assert not set(platforms) & (arm if variant == "x86_64" else intel)
    for key in ("description", "maintainer", "displayname"):
        assert info[key]
    assert info["dsmuidir"] == "ui" and info["ctl_stop"] == "yes"
    documented = {"package", "version", "os_min_ver", "displayname", "description", "description_ger", "arch",
                  "maintainer", "ctl_stop", "beta", "silent_upgrade", "dsmuidir", "dsmappname", "adminprotocol",
                  "adminport", "adminurl", "checkport", "extractsize", "checksum"}
    assert set(info) <= documented, f"undocumented INFO keys: {set(info) - documented}"
    assert not re.search(r'[:/><|=]', info["package"])
    assert info["checksum"] == hashlib.md5(payload[2]).hexdigest()
    assert '"' not in "".join(info.values())


def test_scripts_are_executable_posix_sh(spk, tmp_path):
    for m in spk.getmembers():
        if not m.name.startswith("scripts/") or not m.isfile():
            continue
        assert m.mode & 0o111, f"{m.name} must be executable"
        body = spk.extractfile(m).read()
        assert body.startswith(b"#!/bin/sh\n") and b"\r" not in body
        f = tmp_path / Path(m.name).name
        f.write_bytes(body)
        for shell in ("sh", "bash", "dash"):
            assert subprocess.run([shell, "-n", str(f)], capture_output=True).returncode == 0, (shell, m.name)


def test_privilege_and_resources_are_consistent(spk, info, payload):
    members = payload[0]
    assert json.loads(text(spk, "conf/privilege")) == {"defaults": {"run-as": "package"}}
    res = json.loads(text(spk, "conf/resource"))
    share = res["data-share"]["shares"][0]
    assert share["permission"]["rw"] == [info["package"]], "the share must be writable by the package user"
    sc = f"{info['dsmuidir']}/{info['package']}.sc"
    assert res["port-config"]["protocol-file"] == sc and sc in members
    # DSM 7.4.1 refuses to install a package that also asks for "sysnotify" (push through
    # DSM's notification system): that resource is reserved for Synology's own packages.
    assert set(res) == {"data-share", "port-config"}


def test_one_port_everywhere(spk, info, payload):
    port = str(UiCfg().port)
    _, read, _ = payload
    assert info["adminport"] == port
    assert f'dst.ports="{port}/tcp"' in read("ui/icloudharbor.sc").decode()
    ui = json.loads(read("ui/config"))[".url"][info["dsmappname"]]
    assert ui["port"] == port and ui["type"] == "url" and ui["allUsers"] is False
    # exactly the keys SynoCommunity's generator writes for its DSM 7 packages
    assert set(ui) == {"title", "desc", "icon", "type", "protocol", "port", "url", "allUsers", "grantPrivilege",
                       "advanceGrantPrivilege", "texts", "preloadTexts"}
    assert ui["grantPrivilege"] == "all" and ui["advanceGrantPrivilege"] is True
    for wizard in ("install_uifile", "install_uifile_ger"):
        assert port in text(spk, f"WIZARD_UIFILES/{wizard}")


def png_size(data):
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", data[16:24])


def test_icons(spk, info, payload):
    members, read, _ = payload
    assert png_size(spk.extractfile("PACKAGE_ICON.PNG").read()) == (64, 64)
    assert png_size(spk.extractfile("PACKAGE_ICON_256.PNG").read()) == (256, 256)
    pattern = json.loads(read("ui/config"))[".url"][info["dsmappname"]]["icon"]
    for size in (16, 24, 32, 48, 64, 72, 256):
        assert png_size(read("ui/" + pattern.format(size))) == (size, size)


def test_wizard_sets_the_variable_postinst_reads(spk):
    for wizard in ("install_uifile", "install_uifile_ger"):
        # same layout as the password steps of packages known to run on DSM 7.2
        # (SynoCommunity filebrowser, copyparty): a text item, then the field
        steps = json.loads(text(spk, f"WIZARD_UIFILES/{wizard}"))
        assert len(steps) == 1 and set(steps[0]) == {"step_title", "invalid_next_disabled", "items"}
        intro, item = steps[0]["items"]
        assert set(intro) == {"desc"} and set(item) == {"type", "subitems"} and item["type"] == "password"
        sub = item["subitems"][0]
        assert set(sub) == {"key", "desc", "validator"}
        assert sub["key"] == "wizard_ui_password" and sub["validator"] == {"allowBlank": False, "minLength": 8}
    assert "${wizard_ui_password}" in text(spk, "scripts/postinst")


# --- payload ------------------------------------------------------------------
def test_payload_is_clean(payload):
    members, _, _ = payload
    for name, m in members.items():
        assert not name.startswith(("/", "..")) and ".." not in Path(name).parts
        assert (m.uid, m.gid) == (0, 0)
        base = Path(name).name
        assert "__pycache__" not in name and not base.endswith(".pyc"), name
        assert base != ".DS_Store" and not base.startswith("._"), name
    assert members["bin/harbor"].mode & 0o111
    assert {n.split("/")[0] for n in members} == {"app", "bin", "runtime", "ui"}


def test_only_the_runtimes_of_this_variant_are_bundled(payload, variant):
    members, _, _ = payload
    assert {n.split("/")[1] for n in members if n.startswith("runtime/") and "/" in n} == set(VARIANTS[variant])


def test_application_code_matches_source(payload):
    members, read, _ = payload
    src = ROOT / "src" / "harbor"
    expected = {str(f.relative_to(src)) for f in src.rglob("*") if f.is_file() and "__pycache__" not in f.parts}
    shipped = {n[len("app/harbor/"):] for n, m in members.items() if n.startswith("app/harbor/") and m.isfile()}
    assert shipped == expected
    assert {"dashboard.html", "config.example.yaml", "selftest.py"} <= shipped
    for rel in expected:
        assert read(f"app/harbor/{rel}") == (src / rel).read_bytes(), f"{rel} is stale - rebuild the package"


def elf_header(data):
    assert data[:4] == b"\x7fELF", "not an ELF binary"
    return data[4], struct.unpack_from("<H", data, 18)[0]  # class (2 = 64 bit), machine


def glibc_needed(data):
    return max(((int(a), int(b)) for a, b in re.findall(rb"GLIBC_(\d+)\.(\d+)", data)), default=(0, 0))


@pytest.mark.parametrize("arch", ARCHES, indirect=True)
def test_interpreter_is_a_linux_binary_for_this_cpu(payload, arch):
    members, read, _ = payload
    machine, loader = ARCHES[arch]
    exe = read(f"runtime/{arch}/python/bin/python3")
    assert elf_header(exe) == (2, machine)
    assert loader.encode() + b"\x00" in exe, "unexpected dynamic loader"
    assert f"runtime/{arch}/python/lib/python3.12/os.py" in members
    assert f"runtime/{arch}/python/lib/python3.12/encodings/__init__.py" in members
    # pruned: nothing a headless service needs
    assert not any(n.startswith(f"runtime/{arch}/python/lib/python3.12/test/") for n in members)


@pytest.mark.parametrize("arch", ARCHES, indirect=True)
def test_every_binary_matches_cpu_and_runs_on_dsm_glibc(payload, arch):
    members, read, _ = payload
    machine, _ = ARCHES[arch]
    checked, worst = 0, (0, 0)
    for name, m in members.items():
        if not name.startswith(f"runtime/{arch}/") or not m.isfile():
            continue
        if not (re.search(r"\.so(\.[\d.]+)?$", name) or "/bin/" in name):
            continue
        data = read(name)
        if data[:4] != b"\x7fELF":
            assert data[:2] == b"#!" or name.endswith((".py", ".sh")), f"unexpected non-ELF file {name}"
            continue
        assert data[:4] != b"\xcf\xfa\xed\xfe", f"macOS binary leaked into the package: {name}"
        assert elf_header(data) == (2, machine), f"{name} is built for another CPU"
        need = glibc_needed(data)
        assert need <= MAX_GLIBC, f"{name} needs glibc {need}"
        worst = max(worst, need)
        checked += 1
    assert checked >= 9, f"only {checked} binaries found for {arch}"
    print(f"{arch}: {checked} binaries, highest glibc requirement {worst[0]}.{worst[1]}")


@pytest.mark.parametrize("arch", ARCHES, indirect=True)
def test_all_locked_dependencies_are_bundled(payload, arch):
    members, _, _ = payload
    norm = lambda s: re.sub(r"[-_.]+", "-", s).lower()
    have = {}
    for name in members:
        m = re.match(rf"runtime/{arch}/site-packages/([^/]+)-([^/-]+)\.dist-info/METADATA$", name)
        if m:
            have[norm(m.group(1))] = m.group(2)
    lock = {}
    for line in (ROOT / "packaging" / "requirements.lock").read_text().splitlines():
        line = line.split("#")[0].strip()
        if line:
            pkg, version = line.split("==")
            lock[norm(pkg)] = version
    assert have == lock
    for compiled in ("pydantic_core/_pydantic_core", "cryptography/hazmat/bindings/_rust", "yaml/_yaml", "_cffi_backend"):
        hits = [n for n in members if n.startswith(f"runtime/{arch}/site-packages/{compiled}") and ".so" in n]
        assert hits and all(("x86_64" in h) == (arch == "x86_64") or "abi3" in h for h in hits), (compiled, hits)


def test_dsm_notification_strings_match_the_code(info, payload):
    """synodsmnotify resolves '<package>:<section>:<key>' in ui/texts/<lang>/strings."""
    import configparser

    from harbor import notify

    members, read, _ = payload
    assert (notify.DSM_PACKAGE, notify.DSM_APP) == (info["package"], info["dsmappname"])
    ui = json.loads(read("ui/config"))[".url"][info["dsmappname"]]
    assert ui["texts"] == "texts" and set(ui["preloadTexts"]) == {"app:app_name", "notify:message"}
    for lang in ("enu", "ger"):
        strings = configparser.ConfigParser()
        strings.read_string(read(f"ui/texts/{lang}/strings").decode())
        assert strings["app"]["app_name"] == '"iCloud Harbor"'
        assert strings["notify"]["message"] == '"{0}: {1}"'
        mails = read(f"ui/texts/{lang}/mails").decode()  # event definition for DSM's own notification system
        assert "[HarborMessage]" in mails and "Category: iCloud Harbor" in mails and "%MESSAGE%" in mails
