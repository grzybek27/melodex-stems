#!/usr/bin/env bash
# Buduje dist/melodex-stems.tar.gz (backend + install + VERSION). Testy nie trafiają do paczki.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
VERSION=$(sed -n 's/^VERSION = "\(.*\)"/\1/p' backend/melodex_stems/config.py)
[[ -n "$VERSION" ]] || { echo "Brak VERSION w config.py" >&2; exit 1; }
if grep -rIl $'\r' backend install ct; then echo "BŁĄD: pliki z końcami linii CRLF (wyżej)" >&2; exit 1; fi
STAGE=$(mktemp -d); trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/backend" dist
cp -R backend/melodex_stems backend/requirements.txt "$STAGE/backend/"
cp -R install "$STAGE/"
printf '%s\n' "$VERSION" > "$STAGE/VERSION"
find "$STAGE" -name '__pycache__' -prune -exec rm -rf {} +
tar -czf dist/melodex-stems.tar.gz -C "$STAGE" --owner=0 --group=0 backend install VERSION
cp ct/melodex-stems.sh dist/
echo "dist/melodex-stems.tar.gz ($VERSION, $(du -h dist/melodex-stems.tar.gz | cut -f1))"
