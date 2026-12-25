#!/usr/bin/env bash
# Melodex Stems — instalacja WEWNĄTRZ kontenera (Debian 13). Wywoływany przez ct/melodex-stems.sh.
# Bezpieczny do powtarzania: zachowuje modele, wyniki i ustawienia, dokańcza przerwaną instalację.
set -Eeuo pipefail

APP=/opt/melodex-stems
LINK=/srv/melodex-stems            # katalog hosta współdzielony z kontenerem Melodex (tylko gniazdo)
SOCK="$LINK/stems.sock"
SRC="${STEMS_SRC:-/root/melodex-stems.tar.gz}"

YW=$'\033[33m'; GN=$'\033[1;92m'; RD=$'\033[01;31m'; CL=$'\033[m'
msg_info()  { printf ' %s⏳%s %s...\n' "$YW" "$CL" "$1"; }
msg_ok()    { printf ' %s✔️ %s %s\n' "$GN" "$CL" "$1"; }
msg_error() { printf ' %s✖️ %s %s\n' "$RD" "$CL" "$1" >&2; }
trap 'msg_error "Błąd w linii $LINENO: $BASH_COMMAND"' ERR

[[ $EUID -eq 0 ]] || { msg_error "Uruchom jako root"; exit 1; }
[[ -f "$SRC" ]] || { msg_error "Brak paczki źródeł: $SRC"; exit 1; }
[[ -d "$LINK" ]] || { msg_error "Brak katalogu $LINK (montuje go skrypt hosta)"; exit 1; }
export DEBIAN_FRONTEND=noninteractive
umask 022

msg_info "Instalowanie zależności systemowych"
apt-get update -qq
apt-get install -y -qq --no-install-recommends python3 python3-venv python3-pip ffmpeg ca-certificates curl tzdata >/dev/null
msg_ok "Zależności zainstalowane"

id melodex-stems &>/dev/null || useradd --system --home-dir "$APP" --shell /usr/sbin/nologin melodex-stems

STAGE=$(mktemp -d); trap 'rm -rf "$STAGE"' EXIT
chmod 755 "$STAGE"   # model pobiera użytkownik usługi
tar -xzf "$SRC" -C "$STAGE" --no-same-owner
[[ -d "$STAGE/backend/melodex_stems" ]] || { msg_error "Uszkodzona paczka"; exit 1; }
mkdir -p "$APP/data/models"
chown -R melodex-stems:melodex-stems "$APP/data"

# Biblioteki i model najpierw, podmiana kodu na końcu: nieudane pobieranie nie wyłącza działającej usługi.
if ! cmp -s "$STAGE/backend/requirements.txt" "$APP/requirements.installed"; then
  msg_info "Środowisko Python i PyTorch dla CPU (ok. 1 GB, kilka minut)"
  rm -f "$APP/requirements.installed"   # przerwana instalacja ma się powtórzyć w całości
  # Kompilator jest potrzebny tylko do zbudowania jednej zależności (diffq) — potem go usuwamy.
  apt-get install -y -qq --no-install-recommends gcc g++ python3-dev libc6-dev >/dev/null
  if ! "$APP/venv/bin/python" -m pip --version &>/dev/null; then rm -rf "$APP/venv"; python3 -m venv "$APP/venv"; fi
  "$APP/venv/bin/python" -m pip install -q --no-cache-dir --upgrade pip
  "$APP/venv/bin/python" -m pip install -q --no-cache-dir torch torchvision --index-url https://download.pytorch.org/whl/cpu
  "$APP/venv/bin/python" -m pip install -q --no-cache-dir -r "$STAGE/backend/requirements.txt"
  "$APP/venv/bin/python" -m pip freeze > "$APP/requirements.lock"
  apt-get purge -y -qq gcc g++ python3-dev libc6-dev >/dev/null
  apt-get autoremove -y -qq >/dev/null
  cp "$STAGE/backend/requirements.txt" "$APP/requirements.installed"
  msg_ok "Zainstalowano: $(grep -E '^(torch|onnxruntime|audio-separator)==' "$APP/requirements.lock" | tr '\n' ' ')"
fi

cd "$STAGE/backend"
msg_info "Pobieranie modelu Mel-Band RoFormer (ok. 0,9 GB)"
if ! runuser -u melodex-stems -- env HOME="$APP/data" "$APP/venv/bin/python" -B -m melodex_stems.model "$APP/data/models" &>"$STAGE/model.log"; then
  tail -n 15 "$STAGE/model.log" >&2; msg_error "Nie udało się pobrać modelu"; exit 1
fi
msg_ok "Model pobrany"
cd /

msg_info "Podmiana aplikacji"
systemctl stop melodex-stems 2>/dev/null || true
rm -rf "$APP/backend"
cp -a "$STAGE/backend" "$APP/backend"
cp "$STAGE/VERSION" "$APP/VERSION"
chown melodex-stems:melodex-stems "$LINK"; chmod 755 "$LINK"
msg_ok "Aplikacja w $APP"

msg_info "Usługa systemd"
cat > /etc/systemd/system/melodex-stems.service <<EOF
[Unit]
Description=Melodex Stems — separacja wokalu i podkładu
After=network.target

[Service]
Type=simple
User=melodex-stems
Group=melodex-stems
Environment=STEMS_DATA_DIR=$APP/data HOME=$APP/data NUMBA_CACHE_DIR=$APP/data/numba PYTHONDONTWRITEBYTECODE=1
WorkingDirectory=$APP/backend
# Wyłącznie gniazdo Unix: żaden port TCP nie jest otwierany.
ExecStartPre=/bin/rm -f $SOCK
ExecStart=$APP/venv/bin/uvicorn melodex_stems.main:create_app --factory --uds $SOCK --no-server-header --timeout-graceful-shutdown 5
Restart=on-failure
RestartSec=3
OOMPolicy=continue
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=$APP/data $LINK
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable -q melodex-stems
systemctl restart melodex-stems
for _ in $(seq 1 30); do
  curl -fsS --unix-socket "$SOCK" http://localhost/status >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS --unix-socket "$SOCK" http://localhost/status >/dev/null || { journalctl -u melodex-stems -n 30 --no-pager; msg_error "Usługa nie odpowiada"; exit 1; }
msg_ok "Usługa separacji działa (gniazdo $SOCK)"

apt-get -y -qq autoclean >/dev/null
rm -f "$SRC"
msg_ok "Gotowe"
