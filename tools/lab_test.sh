#!/usr/bin/env bash
# Testy usługi w kontenerze testowym na hoście Proxmox: bash tools/lab_test.sh root@HOST CTID
# Kontener musi mieć /opt/melodex-stems/venv (np. kopię z działającej instalacji).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../backend"
tar --owner=0 --group=0 -cf - melodex_stems tests | ssh "$1" "pct exec $2 -- sh -c 'mkdir -p /opt/wt && tar -C /opt/wt -xf -'"
ssh "$1" "pct exec $2 -- sh -s" <<'IN'
cd /opt/wt
P=/opt/melodex-stems/venv/bin/python
$P -c "import pytest, httpx" 2>/dev/null || $P -m pip install -q pytest httpx
$P -m pytest -q -p no:cacheprovider tests
IN
