#!/usr/bin/env bash
# Melodex Stems — instalacja WEWNĄTRZ kontenera (Debian 13). Wywoływany przez ct/melodex-stems.sh.
# Bezpieczny do powtarzania: zachowuje modele, wyniki i ustawienia, dokańcza przerwaną instalację.
set -Eeuo pipefail

APP=/opt/melodex-stems
LINK=/srv/melodex-stems            # katalog hosta współdzielony z kontenerem Melodex (tylko gniazdo)
SOCK="$LINK/stems.sock"
SRC="${STEMS_SRC:-/root/melodex-stems.tar.gz}"
TORCH_INDEX=https://download.pytorch.org/whl/cpu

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

STAGE=$(mktemp -d)
OLD=""      # kopia poprzedniej wersji; niepuste = aktualizacja jest w toku i błąd albo przerwanie ją cofa
service_answers() {
  for _ in $(seq 1 60); do
    if curl -fsS --max-time 5 --unix-socket "$SOCK" http://localhost/status >/dev/null 2>&1; then return 0; fi
    if (( $(systemctl show -p NRestarts --value melodex-stems) >= 3 )); then return 1; fi
    sleep 1
  done
  return 1
}
rollback() {
  msg_error "Aktualizacja nie powiodła się. Przywracanie poprzedniej wersji"
  if [[ -d "$OLD/backend" ]]; then   # bez tego kod nie był jeszcze ruszony, a usługa działa
    systemctl stop melodex-stems
    rm -rf "$APP/backend"; mv "$OLD/backend" "$APP/backend"
    cp "$OLD/VERSION" "$APP/VERSION"
    if [[ -f "$OLD/melodex-stems.service" ]]; then cp "$OLD/melodex-stems.service" /etc/systemd/system/; systemctl daemon-reload; fi
  fi
  if [[ -f "$OLD/requirements.lock" ]] && ! cmp -s "$OLD/requirements.lock" <("$APP/venv/bin/python" -m pip freeze); then
    "$APP/venv/bin/python" -m pip install -q --no-cache-dir --no-deps -r "$OLD/requirements.lock" --extra-index-url "$TORCH_INDEX" \
      && cp "$OLD/requirements.lock" "$OLD/requirements.installed" "$APP/" || msg_error "Nie udało się przywrócić bibliotek. Uruchom aktualizację ponownie."
  elif [[ -f "$OLD/requirements.installed" ]]; then cp "$OLD/requirements.installed" "$APP/"; fi
  systemctl reset-failed melodex-stems 2>/dev/null
  systemctl start melodex-stems
  if service_answers; then rm -rf "$OLD"; msg_ok "Przywrócono wersję $(cat "$APP/VERSION")"
  else msg_error "Poprzednia wersja też nie odpowiada. Sprawdź: journalctl -u melodex-stems"; fi
}
finish() {
  local rc=$?
  trap - ERR EXIT; trap '' HUP INT TERM PIPE; set +e
  if [[ -n "$OLD" ]]; then rollback; rc=$((rc ? rc : 1)); fi
  rm -rf "$STAGE"
  exit "$rc"
}
trap finish EXIT
chmod 755 "$STAGE"   # model pobiera użytkownik usługi
tar -xzf "$SRC" -C "$STAGE" --no-same-owner
[[ -d "$STAGE/backend/melodex_stems" ]] || { msg_error "Uszkodzona paczka"; exit 1; }
mkdir -p "$APP/data/models"
chown -R melodex-stems:melodex-stems "$APP/data"

# Poprzednia wersja zostaje do chwili, gdy nowa odpowie.
if [[ -d "$APP/backend" && -f "$APP/VERSION" ]]; then
  rm -rf "$APP/previous"; mkdir "$APP/previous"
  for f in "$APP/VERSION" "$APP/requirements.lock" "$APP/requirements.installed" /etc/systemd/system/melodex-stems.service; do
    if [[ -f "$f" ]]; then cp "$f" "$APP/previous/"; fi
  done
  OLD="$APP/previous"
fi

# Biblioteki i model najpierw, podmiana kodu na końcu: nieudane pobieranie nie wyłącza działającej usługi.
if ! cmp -s "$STAGE/backend/requirements.txt" "$APP/requirements.installed"; then
  msg_info "Środowisko Python i PyTorch dla CPU (ok. 1 GB, kilka minut)"
  rm -f "$APP/requirements.installed"   # przerwana instalacja ma się powtórzyć w całości
  # Kompilator jest potrzebny tylko do zbudowania jednej zależności (diffq) — potem go usuwamy.
  apt-get install -y -qq --no-install-recommends gcc g++ python3-dev libc6-dev >/dev/null
  if ! "$APP/venv/bin/python" -m pip --version &>/dev/null; then rm -rf "$APP/venv"; python3 -m venv "$APP/venv"; fi
  "$APP/venv/bin/python" -m pip install -q --no-cache-dir --upgrade pip
  "$APP/venv/bin/python" -m pip install -q --no-cache-dir torch torchvision --index-url "$TORCH_INDEX"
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
msg_info "Pobieranie modeli tekstów Cohere Transcribe 2.0 i Whisper large-v3 (ok. 5,4 GB)"
if ! runuser -u melodex-stems -- env HOME="$APP/data" "$APP/venv/bin/python" -B -m melodex_stems.lyrics_model "$APP/data/models" &>"$STAGE/model.log"; then
  tail -n 15 "$STAGE/model.log" >&2; msg_error "Nie udało się pobrać modeli tekstów"; exit 1
fi
msg_ok "Modele tekstów pobrane (sumy kontrolne zgodne)"
cd /

msg_info "Podmiana aplikacji"
systemctl stop melodex-stems 2>/dev/null || true
if [[ -n "$OLD" ]]; then mv "$APP/backend" "$OLD/backend"; else rm -rf "$APP/backend"; fi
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
# Przy zatrzymaniu sygnał dostaje tylko usługa. Sama kończy bieżące zadanie, inaczej zapisałoby się jako nieudane.
KillMode=mixed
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
if ! service_answers; then journalctl -u melodex-stems -n 30 --no-pager; msg_error "Usługa nie odpowiada"; exit 1; fi
if [[ -n "$OLD" ]]; then rm -rf "$OLD"; OLD=""; fi
install -m 755 "$STAGE/install/update.sh" /usr/bin/update   # polecenie „update” w konsoli kontenera
# Aktualizacja z panelu. Usługa strony nie ma praw roota: zostawia plik, a systemd uruchamia `update --auto`.
cat > /etc/systemd/system/melodex-stems-update.service <<'EOF'
[Unit]
Description=Aktualizacja Melodex Stems

[Service]
Type=oneshot
Environment=HOME=/root
ExecStart=/usr/bin/update --auto
EOF
cat > /etc/systemd/system/melodex-stems-update.path <<EOF
[Unit]
Description=Aktualizacja Melodex Stems: prośba z panelu

[Path]
PathExists=$APP/data/update-now

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable -q melodex-stems-update.path
systemctl restart melodex-stems-update.path
msg_ok "Usługa separacji działa (gniazdo $SOCK)"

apt-get -y -qq autoclean >/dev/null
rm -f "$SRC"
msg_ok "Gotowe"
