#!/bin/sh
# Install unlockctl.
set -e

PREFIX="${PREFIX:-/usr/local}"
LIBDIR="${LIBDIR:-/usr/lib/unlockctl}"
UNITDIR="${UNITDIR:-/etc/systemd/system}"
STATEDIR="${STATEDIR:-/var/lib/unlockctl}"

if [ "$(id -u)" != "0" ]; then
    echo "install.sh needs root" >&2
    exit 1
fi

SRC="$(cd "$(dirname "$0")" && pwd)"

echo "installing unlockctl into ${LIBDIR}"
mkdir -p "${LIBDIR}"
cp -r "${SRC}/unlockctl" "${LIBDIR}/"
find "${LIBDIR}/unlockctl" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true

mkdir -p "${PREFIX}/bin"
cat > "${PREFIX}/bin/unlockctl" <<EOF
#!/bin/sh
exec python3 -c 'import sys; sys.path.insert(0, "${LIBDIR}"); from unlockctl.cli import main; sys.exit(main())' "\$@"
EOF
chmod 0755 "${PREFIX}/bin/unlockctl"

mkdir -p "${STATEDIR}"

echo "installing the systemd unit into ${UNITDIR}"
mkdir -p "${UNITDIR}"
sed "s|@PREFIX@|${PREFIX}|g" "${SRC}/systemd/unlockctl-apply.service" \
    > "${UNITDIR}/unlockctl-apply.service"
systemctl daemon-reload 2>/dev/null || true

echo
echo "done. try:"
echo "    unlockctl status"
echo "    sudo unlockctl unlock --profile gaming --dry-run"
echo
echo "to apply it at every boot:"
echo "    systemctl enable --now unlockctl-apply.service"
