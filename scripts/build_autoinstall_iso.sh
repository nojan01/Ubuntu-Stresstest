#!/usr/bin/env bash
# Build as a normal user. The resulting ISO automatically repartitions the target.
# Usage: bash scripts/build_autoinstall_iso.sh ubuntu-server.iso /private/path/password.hash
set -euo pipefail
umask 077
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
OUTPUT_ISO="$REPO_DIR/hardwaretest-autoinstall.iso"
if [[ $# != 2 || ! -f "$1" || ! -r "$2" || -e "$OUTPUT_ISO" || -L "$OUTPUT_ISO" ]]; then
    echo "Ubuntu-ISO und SHA-512-crypt-Datei angeben. Vorhandenes Ausgabe-ISO wird nicht ersetzt." >&2
    exit 1
fi
for tool in xorriso python3 zip unzip; do command -v "$tool" >/dev/null; done
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
xorriso -osirrox on -indev "$1" -extract /boot/grub/grub.cfg "$work/grub.cfg"
chmod u+w "$work/grub.cfg"
mkdir "$work/autoinstall"
cp "$REPO_DIR/autoinstall/meta-data" "$work/autoinstall/"
python3 - "$REPO_DIR" "$work" "$2" <<'PYTHON'
from pathlib import Path
import re
import sys
repo, work, source = map(Path, sys.argv[1:])
password = source.read_text().strip()
if not re.fullmatch(r"\$6\$(?:rounds=[0-9]+\$)?[a-zA-Z0-9./]{1,16}\$[a-zA-Z0-9./]{86}", password):
    sys.exit("SHA-512-crypt-Hash erforderlich (openssl passwd -6).")
config = (repo / "autoinstall/user-data").read_text()
if config.count('password: "!"') != 1:
    sys.exit("Passwortplatzhalter fehlt.")
(work / "autoinstall/user-data").write_text(config.replace('password: "!"', f'password: "{password}"'))
grub = work / "grub.cfg"
text, count = re.subn(r"(?m)^([ \t]*linux[ \t]+/casper/vmlinuz)(?=[ \t]|$)",
                      r"\1 autoinstall 'ds=nocloud;s=/cdrom/autoinstall/'", grub.read_text(), count=1)
if not count:
    sys.exit("Kein passender GRUB-Eintrag.")
grub.write_text(text)
PYTHON
if command -v grub-script-check >/dev/null; then grub-script-check "$work/grub.cfg"; fi
bash "$REPO_DIR/scripts/build_release_zip.sh"
version=$(awk -F '"' '/^version *=/ {print $2; exit}' "$REPO_DIR/pyproject.toml")
archive="$REPO_DIR/Hardwaretest-v$version.zip"
unzip -tq "$archive"
# Replay the original ISO's boot equipment, including appended EFI partitions.
xorriso -indev "$1" -outdev "$OUTPUT_ISO" \
    -map "$work/autoinstall" /autoinstall \
    -map "$archive" /hardwaretest/Hardwaretest.zip \
    -map "$work/grub.cfg" /boot/grub/grub.cfg \
    -boot_image any replay -commit -end
echo "Erstellt: $OUTPUT_ISO"
