#!/bin/bash
# Simulates what DSM 7 does with the package, inside a throwaway Linux VM:
# unprivileged package user, target/var folders, SYNOPKG_* variables, script
# order for install, start/stop, crash, restart, upgrade and uninstall.
#
# This is not DSM. It proves that the bundled runtime and the scripts work on
# a real Linux with DSM 7.2's glibc generation, as a non-root user, without
# writing into the package folder.
set -u
SPK="$1"
HERE="$(cd "$(dirname "$0")" && pwd)"
PKG="snugport"
BASE="/var/packages/${PKG}"
PW='Test-Passwort 1!'
SHARE="/volume1/snugport"

fail() { echo "FAIL: $*"; echo "--- snugport.log"; tail -n 30 "${BASE}/var/snugport.log" 2>/dev/null; exit 1; }
ok() { echo "PASS: $*"; }
as_pkg() {
    runuser -u "${PKG}" -- env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin \
        SYNOPKG_PKGNAME="${PKG}" SYNOPKG_PKGDEST="${BASE}/target" SYNOPKG_PKGVAR="${BASE}/var" \
        SYNOPKG_TEMP_LOGFILE=/tmp/pkg-message "$@"
}
script() { local name="$1"; shift; as_pkg "$@" /bin/sh "${BASE}/scripts/${name}"; }
sss() { as_pkg /bin/sh "${BASE}/scripts/start-stop-status" "$1"; }
expect() { local want="$1"; shift; "$@"; local got=$?; [ "${got}" = "${want}" ] || fail "$* returned ${got}, expected ${want}"; }
unpack_target() {
    rm -rf "${BASE}/target"; mkdir -p "${BASE}/target"
    tar -xzf /tmp/spk/package.tgz -C "${BASE}/target" || fail "package.tgz does not unpack"
    # Strictest case: the package user may read but never write its program folder.
    chown -R root:root "${BASE}/target"; chmod -R a+rX,go-w "${BASE}/target"
}
e2e() { as_pkg PYTHONPATH="${BASE}/target/runtime/${ARCH}/site-packages" "${PY}" "${HERE}/e2e.py" "$1" "${PW}" "${SHARE}" || fail "end-to-end phase $1"; }

echo "== system: $(uname -m), $(ldd --version | head -n 1), /bin/sh -> $(readlink -f /bin/sh)"

# --- install -------------------------------------------------------------------
rm -rf /tmp/spk "${BASE}" "${SHARE}"; mkdir -p /tmp/spk
tar -xf "${SPK}" -C /tmp/spk || fail "spk is not a tar archive"
grep -q "^package=\"${PKG}\"$" /tmp/spk/INFO || fail "INFO package name"
id "${PKG}" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "${PKG}"
mkdir -p "${BASE}/var" "${BASE}/scripts" "${SHARE}"
cp /tmp/spk/scripts/* "${BASE}/scripts/"
chown -R "${PKG}:${PKG}" "${BASE}/var" "${SHARE}"   # what conf/privilege and the data-share resource do
unpack_target
case "$(uname -m)" in x86_64) ARCH=x86_64 ;; *) ARCH=aarch64 ;; esac
PY="${BASE}/target/runtime/${ARCH}/python/bin/python3"

expect 0 script preinst
ok "preinst"
expect 0 script postinst wizard_ui_password="${PW}"
grep -q "SELFTEST OK" "${BASE}/var/selftest.log" || fail "selftest"
sed 's/^/    /' "${BASE}/var/selftest.log"
[ "$(stat -c '%U %a' "${BASE}/var/ui_password")" = "${PKG} 600" ] || fail "ui_password owner/mode"
ok "postinst: selftest passed, password hash stored (owner ${PKG}, mode 600)"

# --- service -------------------------------------------------------------------
expect 3 sss status
expect 0 sss start
expect 0 sss status
PID="$(cat "${BASE}/var/snugport.pid")"
[ "$(ps -o user= -p "${PID}" | tr -d ' ')" = "${PKG}" ] || fail "service does not run as ${PKG}"
ok "start: running as user ${PKG} (pid ${PID})"
e2e 1
ok "end-to-end: config via API, sign-in, 2FA, sync, notifications, expiry"
[ -z "$(find "${BASE}/target" -newer /tmp/spk/INFO -type f 2>/dev/null | head -n 1)" ] || fail "something wrote into target/"
[ -z "$(find "${BASE}/target" -name __pycache__ | head -n 1)" ] || fail "__pycache__ inside target/"
ok "nothing was written into the package folder"
echo "    memory: $(ps -o rss= -p "${PID}" | awk '{printf "%.0f MB RSS", $1/1024}')"

expect 0 sss stop
expect 3 sss status
ok "stop"

# --- stale pid files (reboot) and crash -------------------------------------------
sleep 300 & ROOT_SLEEP=$!
echo "${ROOT_SLEEP}" > "${BASE}/var/snugport.pid"; chown "${PKG}" "${BASE}/var/snugport.pid"
expect 1 sss status
kill "${ROOT_SLEEP}"
runuser -u "${PKG}" -- sleep 300 & sleep 1
PKG_SLEEP="$(pgrep -u "${PKG}" -x sleep | head -n 1)"
echo "${PKG_SLEEP}" > "${BASE}/var/snugport.pid"
expect 1 sss status
ok "status: a recycled PID (foreign and own user) is not mistaken for the service"
expect 0 sss start
expect 0 sss status
kill "${PKG_SLEEP}" 2>/dev/null
kill -9 "$(cat "${BASE}/var/snugport.pid")"; sleep 1
expect 1 sss status
expect 0 sss start
ok "start: recovers after a crash"

# --- restart keeps state ---------------------------------------------------------
expect 0 sss stop
expect 0 sss start
e2e 2
ok "restart: configuration, password and sync database survive"

# --- upgrade ---------------------------------------------------------------------
expect 0 sss stop
expect 0 script preupgrade
unpack_target
expect 0 script postupgrade
expect 0 script postinst     # no wizard value on upgrades
expect 0 sss start
e2e 2
ok "upgrade: state and password survive, service starts"

# --- uninstall -------------------------------------------------------------------
expect 0 sss stop
expect 0 script preuninst
expect 0 script postuninst
[ -f "${SHARE}/Fotos/2026/01/IMG_1000.HEIC" ] || fail "synced files must stay after uninstall"
ok "uninstall scripts; synced files remain"
echo "ALL PASSED on $(uname -m)"
