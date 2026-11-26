#!/bin/sh
# Runs the package's scripts and runtime on a real NAS as an ordinary user,
# inside one folder, without installing anything and without root.
# Usage: userspace_test.sh <spk> <workdir>
set -u
SPK="$1"; WORK="$2"
HERE="$(cd "$(dirname "$0")" && pwd)"
PW='Test-Passwort 1!'
fail() { echo "FAIL: $*"; tail -n 30 "${WORK}/var/snugport.log" 2>/dev/null; sss stop >/dev/null 2>&1; exit 1; }
ok() { echo "PASS: $*"; }
run() { env SYNOPKG_PKGNAME=snugport SYNOPKG_PKGDEST="${WORK}/target" SYNOPKG_PKGVAR="${WORK}/var" \
        SYNOPKG_TEMP_LOGFILE="${WORK}/message" "$@"; }
script() { name="$1"; shift; run "$@" /bin/sh "${WORK}/spk/scripts/${name}"; }
sss() { run /bin/sh "${WORK}/spk/scripts/start-stop-status" "$1"; }
expect() { want="$1"; shift; "$@"; got=$?; [ "${got}" = "${want}" ] || fail "$* returned ${got}, expected ${want}"; }

rm -rf "${WORK}"; mkdir -p "${WORK}/spk" "${WORK}/target" "${WORK}/var" "${WORK}/share"
tar -xf "${SPK}" -C "${WORK}/spk" || fail "spk does not unpack"
tar -xzf "${WORK}/spk/package.tgz" -C "${WORK}/target" || fail "package.tgz does not unpack"
echo "== $(uname -m), DSM $(grep productversion /etc.defaults/VERSION | cut -d'"' -f2), /bin/sh -> $(readlink -f /bin/sh)"
expect 0 script preinst
ok "preinst"
expect 0 script postinst wizard_ui_password="${PW}"
sed 's/^/    /' "${WORK}/var/selftest.log"
ok "postinst: selftest and password"
expect 3 sss status
expect 0 sss start
expect 0 sss status
ok "start/status"
case "$(uname -m)" in x86_64) ARCH=x86_64 ;; *) ARCH=aarch64 ;; esac
run SNUGPORT_E2E_USER="$(id -un)" PYTHONPATH="${WORK}/target/runtime/${ARCH}/site-packages" \
    "${WORK}/target/runtime/${ARCH}/python/bin/python3" "${HERE}/e2e.py" 1 "${PW}" "${WORK}/share" || fail "end-to-end"
ok "end-to-end: config, sign-in, 2FA, sync, notifications, expiry"
expect 0 sss stop
expect 3 sss status
ok "stop"
expect 0 sss start
run SNUGPORT_E2E_USER="$(id -un)" PYTHONPATH="${WORK}/target/runtime/${ARCH}/site-packages" \
    "${WORK}/target/runtime/${ARCH}/python/bin/python3" "${HERE}/e2e.py" 2 "${PW}" "${WORK}/share" || fail "restart"
expect 0 sss stop
ok "restart keeps state"
echo "ALL PASSED on real DSM (userspace)"
