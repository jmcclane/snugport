#!/usr/bin/env python3
"""Build the Synology DSM 7.2+ packages into dist/:

    icloudharbor-<version>-x86_64.spk    Intel/AMD models
    icloudharbor-<version>-aarch64.spk   64-bit ARM models
    icloudharbor-<version>-noarch.spk    both runtimes; fallback for models whose
                                         platform name is missing from the lists below

Each package is self-contained: it bundles a standalone CPython plus all
dependencies as manylinux2014 wheels (glibc >= 2.17), so it needs neither
Docker nor a Python package from a third-party source.

Run from the project root with the development venv:
    .venv/bin/python packaging/build_spk.py
"""

from __future__ import annotations

import fnmatch
import hashlib
import shutil
import subprocess
import sys
import tarfile
import tomllib
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "packaging" / "spk"
CACHE = ROOT / ".cache"
BUILD = ROOT / "build" / "spk"
DIST = ROOT / "dist"

PACKAGE = "icloudharbor"
PORT = 8477
OS_MIN_VER = "7.2-64570"
BUILD_NUMBER = 43

# Standalone CPython from https://github.com/astral-sh/python-build-standalone
PY_RELEASE = "20261026"
PY_VERSION = "3.12.16"
RUNTIMES = {
    "x86_64": "ce4f6d0a6cfdb3bed6e44c2f9affd85943c76a42e25ad3a259002f31d6fb8a20",
    "aarch64": "bb4b6392670c5d3f93876996fcaa19858a4a413a0c7720144c18b0d6f1f0db2d",
}
# INFO "arch" values. Synology asks for one package per CPU family instead of
# "noarch" for binaries. The lists are the union of Synology's Developer Guide
# (Appendix A) and the platforms SynoCommunity builds its DSM 7.2 packages for
# (spksrc toolchain/syno-x64-7.2 and syno-aarch64-7.2, TC_ARCH).
VARIANTS = {
    "x86_64": (["x86_64"], "x86_64 apollolake avoton braswell broadwell broadwellnk broadwellnkv2 broadwellntb "
                           "broadwellntbap bromolow cedarview coffeelake denverton epyc7002 epyc7003 epyc7003ntb "
                           "geminilake geminilakenk grantley icelaked kvmx64 purley r1000 r1000nk skylaked v1000 "
                           "v1000nk"),
    "aarch64": (["aarch64"], "armv8 rtd1296 armada37xx rtd1619 rtd1619b"),
    "noarch": (["x86_64", "aarch64"], "noarch"),
}

# Parts of the standard library a headless service never loads.
PRUNE = [
    "include", "share", "lib/pkgconfig", "lib/libpython3*",  # the interpreter is linked statically
    "lib/tcl*", "lib/tk*", "lib/itcl*", "lib/thread*", "lib/libtcl*",
    "lib/libtk*", "lib/python3.12/test", "lib/python3.12/idlelib", "lib/python3.12/tkinter",
    "lib/python3.12/turtledemo", "lib/python3.12/ensurepip", "lib/python3.12/lib2to3",
    "lib/python3.12/site-packages", "lib/python3.12/lib-dynload/_tkinter*", "lib/python3.12/config-3.12-*",
    "bin/idle*", "bin/pydoc*", "bin/2to3*", "bin/pip*", "bin/python*-config",
]


def log(msg: str) -> None:
    print(f"[build] {msg}", flush=True)


def project_version() -> str:
    return tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]


def runtime_name(arch: str) -> str:
    return f"cpython-{PY_VERSION}+{PY_RELEASE}-{arch}-unknown-linux-gnu-install_only_stripped.tar.gz"


def fetch_runtime(arch: str) -> Path:
    name = runtime_name(arch)
    dest = CACHE / "runtime" / name
    if not dest.exists():
        url = (f"https://github.com/astral-sh/python-build-standalone/releases/download/{PY_RELEASE}/"
               + name.replace("+", "%2B"))
        log(f"downloading {name}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".part")
        with urllib.request.urlopen(url, timeout=120) as resp, tmp.open("wb") as fh:
            shutil.copyfileobj(resp, fh)
        tmp.rename(dest)
    digest = hashlib.sha256(dest.read_bytes()).hexdigest()
    if digest != RUNTIMES[arch]:
        dest.unlink()
        raise SystemExit(f"checksum mismatch for {name}: {digest}")
    return dest


def pip(*args: str) -> None:
    subprocess.run([sys.executable, "-m", "pip", "--disable-pip-version-check", "-q", *args], check=True)


def platform_args(arch: str) -> list[str]:
    return ["--platform", f"manylinux2014_{arch}", "--python-version", "3.12", "--implementation", "cp",
            "--abi", "cp312", "--only-binary=:all:", "--no-deps"]


def pruned(rel: str) -> bool:
    return "__pycache__" in rel or any(fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(rel, p + "/*") for p in PRUNE)


def add_python(arch: str, out: tarfile.TarFile) -> int:
    """Copy the interpreter straight from its tarball into package.tgz.

    It is never unpacked on the build machine: macOS file systems ignore
    case, which would corrupt entries that differ only by case.
    """
    size = 0
    with tarfile.open(fetch_runtime(arch)) as tf:
        for m in tf:
            if not m.name.startswith("python/") or pruned(m.name[len("python/"):]):
                continue
            data = tf.extractfile(m) if m.isfile() else None
            if m.islnk():
                m.linkname = f"runtime/{arch}/{m.linkname}"
            m.name = f"runtime/{arch}/{m.name}"
            out.addfile(tar_filter(m), data)
            size += m.size
    return size


def stage_wheels(arch: str, target: Path) -> None:
    rt = target / "runtime" / arch
    rt.mkdir(parents=True)
    wheels = CACHE / "wheels" / arch
    lock = ROOT / "packaging" / "requirements.lock"
    log(f"{arch}: fetching wheels")
    pip("download", "-d", str(wheels), "-r", str(lock), *platform_args(arch))
    log(f"{arch}: installing wheels")
    site = rt / "site-packages"
    pip("install", "--target", str(site), "--no-index", "--find-links", str(wheels), "--no-compile",
        "-r", str(lock), *platform_args(arch))
    shutil.rmtree(site / "bin", ignore_errors=True)


def make_icons(target: Path, spk_root: Path) -> None:
    from PIL import Image, ImageDraw

    s = 1024
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((32, 32, s - 32, s - 32), radius=220, fill=(31, 111, 235, 255))
    white = (255, 255, 255, 255)
    for box in ((200, 400, 520, 720), (360, 250, 720, 610), (560, 400, 840, 680)):  # cloud
        d.ellipse(box, fill=white)
    d.rounded_rectangle((280, 540, 760, 720), radius=90, fill=white)
    blue = (31, 111, 235, 255)
    d.rectangle((482, 440, 542, 600), fill=blue)  # down arrow into the cloud
    d.polygon(((412, 580), (612, 580), (512, 690)), fill=blue)
    images = target / "ui" / "images"
    images.mkdir(parents=True)
    for size in (16, 24, 32, 48, 64, 72, 256):
        img.resize((size, size), Image.LANCZOS).save(images / f"harbor-{size}.png")
    img.resize((64, 64), Image.LANCZOS).save(spk_root / "PACKAGE_ICON.PNG")
    img.resize((256, 256), Image.LANCZOS).save(spk_root / "PACKAGE_ICON_256.PNG")


def tar_filter(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    return info


def info_file(version: str, size: int, package_tgz: Path, arch_value: str) -> str:
    size_kb = size // 1024
    fields = {
        "package": PACKAGE,
        "version": f"{version}-{BUILD_NUMBER}",
        "os_min_ver": OS_MIN_VER,
        "displayname": "iCloud Harbor",
        "description": "Syncs iCloud Photos and iCloud Drive to this NAS. Watches the Apple sign-in, warns before "
                       "it expires and notifies you when a new verification code is needed.",
        "description_ger": "Synchronisiert iCloud Fotos und iCloud Drive auf dieses NAS. Überwacht die "
                           "Apple-Anmeldung, warnt vor dem Ablauf und benachrichtigt, sobald ein neuer "
                           "Bestätigungscode nötig ist.",
        "arch": arch_value,
        "maintainer": "iCloud Harbor",
        "ctl_stop": "yes",
        "beta": "yes",
        "silent_upgrade": "yes",
        "dsmuidir": "ui",
        "dsmappname": "com.icloudharbor.app",
        "adminprotocol": "http",
        "adminport": str(PORT),
        "adminurl": "/",
        "checkport": "yes",
        "extractsize": str(size_kb),
        "checksum": hashlib.md5(package_tgz.read_bytes()).hexdigest(),
    }
    return "".join(f'{k}="{v}"\n' for k, v in fields.items())


def build(variant: str) -> Path:
    archs, arch_value = VARIANTS[variant]
    version = project_version()
    shutil.rmtree(BUILD, ignore_errors=True)
    target = BUILD / "target"
    spk_root = BUILD / "spk"
    target.mkdir(parents=True)
    spk_root.mkdir()

    shutil.copytree(ROOT / "src" / "harbor", target / "app" / "harbor",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(PKG / "bin", target / "bin")
    (target / "bin" / "harbor").chmod(0o755)
    make_icons(target, spk_root)
    for name in ("config", f"{PACKAGE}.sc"):
        shutil.copy(PKG / "ui" / name, target / "ui" / name)
    shutil.copytree(PKG / "ui" / "texts", target / "ui" / "texts")
    for arch in archs:
        stage_wheels(arch, target)
    names = [str(f.relative_to(target)) for f in target.rglob("*")]
    assert len({n.lower() for n in names}) == len(names), "case-colliding file names in the staged package"

    package_tgz = spk_root / "package.tgz"
    with tarfile.open(package_tgz, "w:gz", format=tarfile.GNU_FORMAT, compresslevel=9) as tf:
        for child in sorted(target.iterdir()):
            tf.add(child, arcname=child.name, filter=tar_filter)
        size = sum(f.stat().st_size for f in target.rglob("*") if f.is_file())
        for arch in archs:
            size += add_python(arch, tf)

    (spk_root / "INFO").write_text(info_file(version, size, package_tgz, arch_value), encoding="utf-8")
    for sub in ("scripts", "conf", "WIZARD_UIFILES"):
        shutil.copytree(PKG / sub, spk_root / sub)
    for script in (spk_root / "scripts").iterdir():
        script.chmod(0o755)

    DIST.mkdir(exist_ok=True)
    spk = DIST / f"{PACKAGE}-{version}-{variant}.spk"
    order = ["INFO", "package.tgz", "scripts", "conf", "WIZARD_UIFILES", "PACKAGE_ICON.PNG", "PACKAGE_ICON_256.PNG"]
    assert sorted(order) == sorted(p.name for p in spk_root.iterdir())
    with tarfile.open(spk, "w", format=tarfile.GNU_FORMAT) as tf:
        for name in order:
            tf.add(spk_root / name, arcname=name, filter=tar_filter)
    log(f"built {spk.relative_to(ROOT)} ({spk.stat().st_size / 1e6:.1f} MB)")
    return spk


if __name__ == "__main__":
    for old in DIST.glob(f"{PACKAGE}-*.spk"):
        old.unlink()
    for variant in sys.argv[1:] or VARIANTS:
        build(variant)
