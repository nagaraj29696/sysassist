#!/bin/sh
# Builds sysassist.deb. Usage: sh build_deb.sh
set -e
cd "$(dirname "$0")"
root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
chmod 755 "$root"
app=io.github.sysassist
mkdir -p "$root/DEBIAN" "$root/usr/bin" "$root/usr/share/sysassist/sysassist" \
         "$root/usr/share/applications" "$root/usr/share/icons/hicolor/scalable/apps"
cp sysassist/*.py sysassist/style.css "$root/usr/share/sysassist/sysassist/"
mkdir -p "$root/usr/lib/systemd/user"
cp packaging/sysassist-monitor.service "$root/usr/lib/systemd/user/"
cp packaging/sysassist.desktop "$root/usr/share/applications/$app.desktop"
sed -i "s/^Icon=.*/Icon=$app/" "$root/usr/share/applications/$app.desktop"
cp packaging/sysassist.svg "$root/usr/share/icons/hicolor/scalable/apps/$app.svg"
cat > "$root/usr/bin/sysassist" <<'RUN'
#!/bin/sh
PYTHONPATH=/usr/share/sysassist exec /usr/bin/python3 -B -P -m sysassist "$@"
RUN
chmod 755 "$root/usr/bin/sysassist"
cat > "$root/DEBIAN/control" <<CTL
Package: sysassist
Version: 0.6.0
Architecture: all
Maintainer: Local User <user@localhost>
Depends: python3 (>= 3.12), python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1 (>= 1.4), python3-psutil, python3-gi-cairo, gir1.2-vte-3.91, pkexec, libnotify-bin, gir1.2-secret-1
Description: Chat-driven task manager powered by a local Ollama model
CTL
dpkg-deb --root-owner-group --build "$root" sysassist.deb
