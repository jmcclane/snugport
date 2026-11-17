#!/usr/bin/env python3
"""Install and exercise the built .spk inside a throwaway Debian 12 VM (qemu).

Debian 12 has glibc 2.36, the same generation as DSM 7.2. aarch64 runs
hardware-accelerated on Apple Silicon; x86_64 is emulated (slow, but real).

    .venv/bin/python packaging/vm/run_vm_test.py aarch64
    .venv/bin/python packaging/vm/run_vm_test.py x86_64
    .venv/bin/python packaging/vm/run_vm_test.py aarch64 noarch   # the universal package

Needs qemu (brew install qemu). Images are cached in .cache/vm.
"""

from __future__ import annotations

import hashlib
import platform
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
VM = ROOT / ".cache" / "vm"
HERE = Path(__file__).resolve().parent
MIRROR = "https://cloud.debian.org/images/cloud/bookworm/latest"
DEB_ARCH = {"aarch64": "arm64", "x86_64": "amd64"}
SSH_PORT = {"aarch64": 2222, "x86_64": 2223}


def sh(*cmd: str, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, **kw)


def image(arch: str) -> Path:
    name = f"debian-12-genericcloud-{DEB_ARCH[arch]}.qcow2"
    path = VM / name
    VM.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        print(f"downloading {name} ...", flush=True)
        urllib.request.urlretrieve(f"{MIRROR}/{name}", path.with_suffix(".part"))
        path.with_suffix(".part").rename(path)
        sums = urllib.request.urlopen(f"{MIRROR}/SHA512SUMS", timeout=60).read().decode()
        want = next(line.split()[0] for line in sums.splitlines() if line.endswith(name))
        if hashlib.sha512(path.read_bytes()).hexdigest() != want:
            path.unlink()
            raise SystemExit(f"checksum mismatch for {name}")
    return path


def seed_iso() -> Path:
    key = VM / "id_ed25519"
    if not key.exists():
        sh("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key), "-C", "harbor-vm-test")
    seed = VM / "seed"
    shutil.rmtree(seed, ignore_errors=True)
    seed.mkdir()
    (seed / "meta-data").write_text("instance-id: harbor-test\nlocal-hostname: dsmsim\n")
    (seed / "user-data").write_text(
        "#cloud-config\nusers:\n  - name: tester\n    sudo: ALL=(ALL) NOPASSWD:ALL\n    shell: /bin/bash\n"
        f"    ssh_authorized_keys:\n      - {key.with_suffix('.pub').read_text().strip()}\n")
    iso = VM / "seed.iso"
    iso.unlink(missing_ok=True)
    sh("hdiutil", "makehybrid", "-quiet", "-o", str(iso), "-joliet", "-iso", "-default-volume-name", "cidata", str(seed))
    return iso


def qemu_cmd(arch: str, disk: Path, iso: Path) -> list[str]:
    native = platform.machine() in ("arm64", "aarch64")
    common = ["-smp", "4", "-m", "2048", "-display", "none",
              "-drive", f"if=virtio,format=qcow2,file={disk}",
              "-drive", f"if=virtio,format=raw,readonly=on,file={iso}",
              "-nic", f"user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:{SSH_PORT[arch]}-:22",
              "-serial", f"file:{VM / f'serial-{arch}.log'}",
              "-daemonize", "-pidfile", str(VM / f"qemu-{arch}.pid")]
    if arch == "aarch64":
        firmware = Path(shutil.which("qemu-system-aarch64")).resolve().parent.parent / "share/qemu/edk2-aarch64-code.fd"
        accel = ["-accel", "hvf", "-cpu", "host"] if native else ["-accel", "tcg", "-cpu", "max"]
        return ["qemu-system-aarch64", "-machine", "virt", *accel, "-bios", str(firmware), *common]
    accel = ["-accel", "tcg,thread=multi", "-cpu", "max"] if native else ["-accel", "hvf", "-cpu", "host"]
    return ["qemu-system-x86_64", "-machine", "q35", *accel, *common]


def stop(arch: str) -> None:
    pidfile = VM / f"qemu-{arch}.pid"
    if pidfile.exists():
        subprocess.run(["kill", pidfile.read_text().strip()], capture_output=True)
        pidfile.unlink(missing_ok=True)


def main(arch: str, variant: str | None = None) -> int:
    spks = sorted((ROOT / "dist").glob(f"icloudharbor-*-{variant or arch}.spk"))
    if not spks:
        raise SystemExit("build the package first: .venv/bin/python packaging/build_spk.py")
    base, iso = image(arch), seed_iso()
    stop(arch)
    disk = VM / f"run-{arch}.qcow2"
    disk.unlink(missing_ok=True)
    sh("qemu-img", "create", "-q", "-f", "qcow2", "-b", str(base), "-F", "qcow2", str(disk), "8G")
    sh(*qemu_cmd(arch, disk, iso))
    ssh_opts = ["-i", str(VM / "id_ed25519"), "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=5"]
    target = "tester@127.0.0.1"
    try:
        print(f"booting {arch} VM ...", flush=True)
        deadline = time.time() + (240 if arch == "aarch64" else 1500)
        while subprocess.run(["ssh", *ssh_opts, "-p", str(SSH_PORT[arch]), target, "cloud-init status --wait"],
                             capture_output=True).returncode != 0:
            if time.time() > deadline:
                raise SystemExit(f"VM did not come up; see {VM / f'serial-{arch}.log'}")
            time.sleep(5)
        sh("scp", *ssh_opts, "-P", str(SSH_PORT[arch]), str(spks[-1]), str(HERE / "dsm_sim.sh"), str(HERE / "e2e.py"),
           f"{target}:/tmp/")
        run = subprocess.run(["ssh", *ssh_opts, "-p", str(SSH_PORT[arch]), target,
                              f"chmod 755 /tmp/e2e.py /tmp/dsm_sim.sh && sudo bash /tmp/dsm_sim.sh /tmp/{spks[-1].name}"])
        return run.returncode
    finally:
        stop(arch)


if __name__ == "__main__":
    # usage: run_vm_test.py [aarch64|x86_64] [noarch]   (second argument: test the universal package)
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "aarch64", sys.argv[2] if len(sys.argv) > 2 else None))
