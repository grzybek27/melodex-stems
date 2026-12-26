#!/usr/bin/env bash
# Melodex Stems — separacja wokalu i podkładu dla Melodex (LXC dla Proxmox VE 8/9)
# Styl skryptów community-scripts.org: uruchamiasz na HOŚCIE Proxmox jako root.
#
#   bash -c "$(curl -fsSL https://raw.githubusercontent.com/grzybek27/melodex-stems/main/ct/melodex-stems.sh)"
#
# Z pobranego pliku (przez curl argumenty dopisz po „--”):
#   bash melodex-stems.sh                   # kreator / menu ustawień kontenera (whiptail)
#   bash melodex-stems.sh update <CTID>     # aktualizacja bez pytań
#   bash melodex-stems.sh repair <CTID>     # dokończenie przerwanej instalacji, ponowne połączenie
#
# Aktualizacja instaluje najnowszy kod z gałęzi main (STEMS_BRANCH=gałąź ją zmienia), także zmiany jeszcze niewydane.
# Źródła nowej instalacji, w tej kolejności: STEMS_SRC (ścieżka .tar.gz), melodex-stems.tar.gz obok skryptu, STEMS_SRC_URL,
# a domyślnie najnowsze wydanie z GitHuba (STEMS_REPO=właściciel/repo zmienia repozytorium).
#
# Tryb nieinteraktywny:
#   STEMS_NONINTERACTIVE=1 [STEMS_MELODEX_CTID STEMS_CTID STEMS_HOSTNAME STEMS_STORAGE STEMS_BRIDGE
#    STEMS_IP=dhcp|1.2.3.4/24 STEMS_GW STEMS_CORES=4 STEMS_RAM=8192 STEMS_DISK=20] bash melodex-stems.sh
#
# Łączność: katalog hosta /var/lib/melodex-stems/<CTID Melodex> jest zamontowany w obu kontenerach i zawiera
# tylko gniazdo Unix. Kontenery nie rozmawiają przez sieć; sieć służy wyłącznie do instalacji i pobierania modeli.
set -Eeuo pipefail
umask 022  # przy umask 077 na hoście kontener nie powstaje, a usługa nie czyta swoich plików

APP="Melodex Stems"
TAG="melodex-stems"
LINK_BASE=/var/lib/melodex-stems
LINK=/srv/melodex-stems
REPO="${STEMS_REPO:-grzybek27/melodex-stems}"
BRANCH="${STEMS_BRANCH:-main}"  # skąd biorą się aktualizacje; nowa instalacja używa najnowszego wydania
# Uruchomiony z pliku czy przez bash -c "$(curl …)"? W drugim przypadku nie ma katalogu skryptu ani $0.
if [[ -f "${BASH_SOURCE[0]:-}" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; SELF="bash $0"
else
  SCRIPT_DIR=""; SELF="bash -c \"\$(curl -fsSL https://raw.githubusercontent.com/$REPO/main/ct/melodex-stems.sh)\" --"
fi
NI="${STEMS_NONINTERACTIVE:-0}"
BT="Melodex Stems — instalator LXC"

YW=$'\033[33m'; GN=$'\033[1;92m'; RD=$'\033[01;31m'; BL=$'\033[36m'; BD=$'\033[1m'; CL=$'\033[m'
msg_info()  { printf ' %s⏳%s %s...\n' "$YW" "$CL" "$1"; }
msg_ok()    { printf ' %s✔️ %s %s\n' "$GN" "$CL" "$1"; }
msg_error() { printf ' %s✖️ %s %s\n' "$RD" "$CL" "$1" >&2; }
die()       { msg_error "$1"; exit 1; }
trap 'msg_error "Błąd w linii $LINENO: $BASH_COMMAND"' ERR

header() {
  if [[ "$NI" != 1 && -t 1 && -n "${TERM:-}" ]]; then clear || true; fi
  printf '\n%s  Melodex Stems%s — separacja wokalu i podkładu\n\n' "$BL$BD" "$CL"
}

ask_input() {
  if [[ "$NI" == 1 ]]; then printf '%s' "$3"; return 0; fi
  whiptail --backtitle "$BT" --title "$1" --inputbox "$2" 10 70 "$3" 3>&1 1>&2 2>&3
}
ask_yesno() {
  [[ "$NI" == 1 ]] && return 0
  whiptail --backtitle "$BT" --title "$1" --yesno "$2" 13 72
}

# --- wyszukiwanie kontenerów (po pełnym tagu, z plików konfiguracyjnych) -------------------
cts_with_tag() {
  local f
  for f in /etc/pve/lxc/*.conf; do
    # Tylko bieżąca konfiguracja: sekcje migawek zaczynają się od „[”.
    [[ -f "$f" ]] && sed '/^\[/,$d' "$f" | grep -E "^tags:[[:space:]]*(.*[;, ])?$1([;, ].*)?$" >/dev/null && basename "$f" .conf
  done
  return 0
}
link_target() {  # CTID kontenera separacji -> CTID Melodexa, z którym jest połączony
  local cfg; cfg=$(pct config "$1" 2>/dev/null) || return 0
  sed -n "s#^mp[0-9]*: $LINK_BASE/\([0-9]*\),.*#\1#p" <<<"$cfg" | head -1
}
pick_from() {  # pick_from "tytuł" "lista id" -> stdout
  if [[ $(wc -l <<<"$2") -eq 1 ]]; then printf '%s' "$2"; return; fi
  [[ "$NI" != 1 ]] || die "Znaleziono kilka kontenerów — podaj ID w zmiennej lub argumencie"
  local items=() id
  for id in $2; do items+=("$id" "$(pct config "$id" | awk '/^hostname:/ {print $2}')"); done
  whiptail --backtitle "$BT" --title "Kontener" --menu "$1" 15 60 6 "${items[@]}" 3>&1 1>&2 2>&3
}
pick_stems_ct() {
  local ids; ids=$(cts_with_tag "$TAG")
  [[ -n "$ids" ]] || die "Brak kontenera $APP (tag: $TAG)"
  CTID=$(pick_from "Który kontener separacji?" "$ids") || die "Anulowano"
}
require_stems_ct() {  # nigdy nie ruszamy kontenera, który nie jest nasz
  if ! grep -qxF "$1" <<<"$(cts_with_tag "$TAG")"; then die "Kontener $1 nie ma tagu $TAG"; fi
}

stems_for() {  # CTID Melodexa -> CTID kontenera separacji, który używa tego samego katalogu
  local id
  for id in $(cts_with_tag "$TAG"); do
    if [[ "$(link_target "$id")" == "$1" ]]; then printf '%s' "$id"; return 0; fi
  done
}
melodex_mount() {  # CTID Melodexa -> nazwa punktu montowania (mpN) z katalogiem separacji; puste = brak
  local cfg; cfg=$(pct config "$1" 2>/dev/null) || return 0
  sed -n "s#^\(mp[0-9]*\): $LINK_BASE/$1,.*#\1#p" <<<"$cfg" | head -1
}
link_ct() {  # łączy kontener separacji $CTID z jego Melodexem (bezpieczne do powtarzania)
  local mct mp dir; mct=$(link_target "$CTID")
  [[ -n "$mct" ]] || die "Kontener $CTID nie ma katalogu połączenia z Melodexem"
  grep -qx "$mct" <<<"$(cts_with_tag melodex)" || die "Melodex $mct już nie istnieje na tym hoście"
  dir="$LINK_BASE/$mct"
  if [[ -n "$(melodex_mount "$mct")" ]]; then msg_ok "Melodex $mct jest połączony"; return; fi
  ask_yesno "Połączenie" "Melodex (CT $mct) zostanie na chwilę zrestartowany, żeby dodać lokalne połączenie. Kontynuować?" || die "Anulowano"
  msg_info "Łączenie z Melodex (CT $mct)"
  mp=$(free_mp "$mct") || die "Nie można odczytać konfiguracji Melodexa $mct"
  restart_ct "$mct" "--mp$mp" "$dir,mp=$LINK,ro=1" || die "Nie udało się połączyć z Melodexem $mct"
  if grep -q running <<<"$(pct status "$mct")"; then
    pct exec "$mct" -- test -d "$LINK" || die "Melodex $mct nie widzi katalogu połączenia"
  fi
  msg_ok "Połączono"
}
finished() { printf '\n %s%s gotowy!%s Ustawienia: Melodex → Ustawienia → Kontener separacji.\n\n' "$GN" "$APP" "$CL"; }
do_repair() {  # dokończenie przerwanej instalacji albo ponowne połączenie
  UNFINISHED="$CTID"
  do_update
  link_ct
  UNFINISHED=""
  finished
}
on_exit() {
  rm -rf "${WORK:-}"
  if [[ -n "${UNFINISHED:-}" ]]; then
    printf '\n %sInstalacja nie została ukończona.%s Kontener %s został na hoście.\n   Dokończ:  %s repair %s\n   Usuń:     pct stop %s; pct destroy %s\n\n' \
      "$YW" "$CL" "$UNFINISHED" "$SELF" "$UNFINISHED" "$UNFINISHED" "$UNFINISHED" >&2
  fi
}

# --- źródła --------------------------------------------------------------------------------
work_dir() { [[ -n "${WORK:-}" ]] || { WORK=$(mktemp -d); trap on_exit EXIT; }; }
own_source() { [[ -n "${STEMS_SRC:-}${STEMS_SRC_URL:-}" || ( -n "$SCRIPT_DIR" && -f "$SCRIPT_DIR/melodex-stems.tar.gz" ) ]]; }   # wskazana paczka zamiast GitHuba
fetch_updater() {  # aktualizacje zawsze z gałęzi main, tym samym skryptem na hoście i w konsoli kontenera
  curl -fsSL --retry 2 "https://raw.githubusercontent.com/$REPO/$BRANCH/install/update.sh" -o "$WORK/update.sh" || die "Nie udało się pobrać skryptu aktualizacji z github.com/$REPO"
}
update_from_main() {  # update_from_main [--force]: aktualizuje kontener $CTID
  fetch_updater
  pct push "$CTID" "$WORK/update.sh" /root/melodex-stems-update.sh
  pct exec "$CTID" -- env LC_ALL=C.UTF-8 LANG=C.UTF-8 PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    UPDATE_REPO="$REPO" UPDATE_BRANCH="$BRANCH" bash /root/melodex-stems-update.sh "$@" </dev/null || die "Kontener $CTID nie został zaktualizowany (komunikat wyżej)"
  pct exec "$CTID" -- rm -f /root/melodex-stems-update.sh
}

resolve_source() {
  work_dir
  if [[ -n "${STEMS_SRC:-}" ]]; then SRC="$STEMS_SRC"
  elif [[ -n "$SCRIPT_DIR" && -f "$SCRIPT_DIR/melodex-stems.tar.gz" ]]; then SRC="$SCRIPT_DIR/melodex-stems.tar.gz"
  else
    local url="${STEMS_SRC_URL:-https://github.com/$REPO/releases/latest/download/melodex-stems.tar.gz}"
    msg_info "Pobieranie paczki"
    SRC="$WORK/src.tar.gz"
    curl -fsSL "$url" -o "$SRC" || die "Nie udało się pobrać paczki: $url"
    msg_ok "Pobrano paczkę"
  fi
  [[ -f "$SRC" ]] || die "Nie ma pliku: $SRC"
  tar -xzf "$SRC" -C "$WORK" install/melodex-stems-install.sh VERSION 2>/dev/null || die "Uszkodzona paczka: $SRC"
  VERSION="$(cat "$WORK/VERSION")"
}

pick_storage() {
  if [[ -n "${STEMS_STORAGE:-}" ]]; then STORAGE="$STEMS_STORAGE"; return; fi
  local list
  list=$(pvesm status -content rootdir 2>/dev/null | awk 'NR>1 && $3=="active" {print $1, $6}' | sort -k2 -nr)
  [[ -n "$list" ]] || die "Brak magazynu z obsługą 'rootdir'"
  if [[ "$NI" == 1 ]] || [[ $(wc -l <<<"$list") -eq 1 ]]; then STORAGE=$(head -1 <<<"$list" | cut -d' ' -f1); return; fi
  local items=() name free
  while read -r name free; do items+=("$name" "wolne: $((free / 1024 / 1024)) GiB"); done <<<"$list"
  STORAGE=$(whiptail --backtitle "$BT" --title "Magazyn" --menu "Gdzie utworzyć dysk kontenera?" 16 60 6 "${items[@]}" 3>&1 1>&2 2>&3) || die "Anulowano"
}

ensure_template() {
  local tstore name
  tstore=$(pvesm status -content vztmpl 2>/dev/null | awk 'NR>1 && $3=="active" {print $1; exit}')
  [[ -n "$tstore" ]] || die "Brak magazynu na szablony (vztmpl)"
  TEMPLATE=$(pveam list "$tstore" 2>/dev/null | awk '{print $1}' | grep -E 'debian-13-standard_.*_amd64' | sort -V | tail -1 || true)
  if [[ -z "$TEMPLATE" ]]; then
    msg_info "Pobieranie szablonu Debian 13"
    pveam update >/dev/null
    name=$(pveam available --section system | awk '{print $2}' | grep -E '^debian-13-standard_.*_amd64' | sort -V | tail -1)
    [[ -n "$name" ]] || die "Nie znaleziono szablonu Debian 13"
    pveam download "$tstore" "$name" >/dev/null
    TEMPLATE="$tstore:vztmpl/$name"
  fi
  msg_ok "Szablon: $TEMPLATE"
}

check_resources() {  # check_resources RDZENIE RAM
  [[ "$1" =~ ^[0-9]+$ && "$1" -ge 1 && "$1" -le "$(nproc)" ]] || die "Rdzenie: od 1 do $(nproc)"
  [[ "$2" =~ ^[0-9]+$ && "$2" -ge 4096 ]] || die "RAM: min. 4096 MiB (tyle wymagają modele)"
}

collect_settings() {
  local ids; ids=$(cts_with_tag melodex)
  [[ -n "$ids" ]] || die "Nie znaleziono kontenera Melodex. Najpierw zainstaluj Melodex: https://github.com/grzybek27/melodex"
  MCT="${STEMS_MELODEX_CTID:-}"
  [[ -n "$MCT" ]] || MCT=$(pick_from "Do którego Melodexa podłączyć separację?" "$ids") || die "Anulowano"
  grep -qx "$MCT" <<<"$ids" || die "Kontener $MCT nie jest kontenerem Melodex (brak tagu melodex)"
  # Jeden katalog = jedna usługa. Istniejący kontener naprawiamy zamiast tworzyć drugi.
  local old; old=$(stems_for "$MCT")
  if [[ -n "$old" ]]; then
    [[ "$NI" != 1 ]] || die "Melodex $MCT ma już kontener separacji: $old. Dokończ: $SELF repair $old"
    ask_yesno "Istniejący kontener" "Melodex $MCT ma już kontener separacji: CT $old.\n\nDokończyć jego instalację i połączyć go z Melodexem?\n\n(Aby zacząć od nowa, usuń najpierw CT $old w panelu Proxmox.)" || die "Anulowano"
    CTID="$old"; REPAIR=1; return
  fi

  CTID="${STEMS_CTID:-$(pvesh get /cluster/nextid)}"
  local cores_max; cores_max=$(nproc)
  HN="${STEMS_HOSTNAME:-melodex-stems}"; CORES="${STEMS_CORES:-$((cores_max < 4 ? cores_max : 4))}"; RAM="${STEMS_RAM:-8192}"; DISK="${STEMS_DISK:-20}"
  BRIDGE="${STEMS_BRIDGE:-vmbr0}"; NET_IP="${STEMS_IP:-dhcp}"; GW="${STEMS_GW:-}"
  if [[ "$NI" != 1 ]] && ! whiptail --backtitle "$BT" --title "Ustawienia" --yesno \
      "Użyć ustawień domyślnych?\n\n  ID: $CTID   Nazwa: $HN\n  CPU: $CORES   RAM: $RAM MiB   Dysk: $DISK GiB\n  Sieć: $BRIDGE, DHCP (tylko instalacja i pobieranie modeli)\n  Melodex: CT $MCT, połączenie lokalne\n\n»Nie« = ustawienia zaawansowane." 16 70; then
    CTID=$(ask_input "ID kontenera" "ID kontenera:" "$CTID") || die "Anulowano"
    HN=$(ask_input "Nazwa" "Nazwa hosta:" "$HN") || die "Anulowano"
    CORES=$(ask_input "CPU" "Liczba rdzeni (więcej = szybsza separacja):" "$CORES") || die "Anulowano"
    RAM=$(ask_input "RAM" "Pamięć RAM (MiB):" "$RAM") || die "Anulowano"
    DISK=$(ask_input "Dysk" "Rozmiar dysku (GiB) — modele i gotowe ścieżki:" "$DISK") || die "Anulowano"
    BRIDGE=$(ask_input "Sieć" "Mostek sieciowy:" "$BRIDGE") || die "Anulowano"
    NET_IP=$(ask_input "Adres IP" "Adres IP w formacie CIDR lub dhcp:" "$NET_IP") || die "Anulowano"
    if [[ "$NET_IP" != dhcp ]]; then GW=$(ask_input "Brama" "Brama domyślna:" "$GW") || die "Anulowano"; fi
  fi

  [[ "$CTID" =~ ^[0-9]+$ && "$CTID" -ge 100 ]] || die "Nieprawidłowe ID: $CTID"
  if pct status "$CTID" &>/dev/null || qm status "$CTID" &>/dev/null; then die "ID $CTID jest już zajęte"; fi
  [[ "$HN" =~ ^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$ ]] || die "Nieprawidłowa nazwa hosta: $HN"
  check_resources "$CORES" "$RAM"
  [[ "$DISK" =~ ^[0-9]+$ && "$DISK" -ge 10 ]] || die "Dysk: min. 10 GiB"
  ip link show "$BRIDGE" &>/dev/null || die "Mostek $BRIDGE nie istnieje"
  if [[ "$NET_IP" != dhcp ]]; then
    [[ "$NET_IP" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}/[0-9]{1,2}$ ]] || die "Nieprawidłowy adres: $NET_IP"
    [[ -z "$GW" || "$GW" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || die "Nieprawidłowa brama: $GW"
  fi
  pick_storage
  ask_yesno "Podsumowanie" "Utworzyć kontener $CTID ($HN)?\n\n  CPU: $CORES   RAM: $RAM MiB   Dysk: $STORAGE $DISK GiB\n\nMelodex (CT $MCT) zostanie na chwilę zrestartowany, żeby dodać lokalne połączenie. Połączenie wiąże go z tym hostem: przed przeniesieniem na inny węzeł odłącz separację." || die "Anulowano"
}

run_installer() {  # run_installer CTID install|update
  pct push "$1" "$SRC" /root/melodex-stems.tar.gz
  pct push "$1" "$WORK/install/melodex-stems-install.sh" /root/melodex-stems-install.sh
  pct exec "$1" -- env LC_ALL=C.UTF-8 LANG=C.UTF-8 PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin STEMS_SRC=/root/melodex-stems.tar.gz bash /root/melodex-stems-install.sh "$2"
  pct exec "$1" -- rm -f /root/melodex-stems-install.sh
}
wait_for_network() {
  for _ in $(seq 1 60); do
    if pct exec "$CTID" -- sh -c 'getent hosts deb.debian.org >/dev/null 2>&1'; then return 0; fi
    sleep 1
  done
  die "Kontener nie uzyskał dostępu do sieci (DHCP/DNS?)"
}
restart_ct() {  # restart_ct CTID argumenty `pct set`... — kontener, który działał, wstaje także po błędzie
  local id="$1" running=0 rc=0; shift
  trap '' INT TERM HUP   # przerwanie w tym miejscu zostawiłoby Melodexa wyłączonego
  if grep -q running <<<"$(pct status "$id")"; then
    running=1
    pct shutdown "$id" --timeout 30 2>/dev/null || pct stop "$id" || true
    for _ in $(seq 1 60); do grep -q stopped <<<"$(pct status "$id")" && break; sleep 1; done  # HA zatrzymuje z opóźnieniem
    grep -q stopped <<<"$(pct status "$id")" || die "Kontener $id nie zatrzymał się (kopia zapasowa? HA?). Nic nie zmieniono."
  fi
  pct set "$id" "$@" || rc=$?
  if [[ $running == 1 ]] && ! pct start "$id"; then
    rc=1
    if [[ "$1" == --mp* ]]; then
      msg_error "Kontener $id nie wstał z nowym punktem montowania — cofam zmianę"
      pct set "$id" --delete "${1#--}" || true
      pct start "$id" || true
    fi
    grep -q running <<<"$(pct status "$id")" || msg_error "Kontener $id jest zatrzymany. Uruchom go: pct start $id"
  fi
  trap - INT TERM HUP
  return "$rc"
}
free_mp() {
  local cfg n=0; cfg=$(pct config "$1") || return 1   # bez konfiguracji nie zgadujemy: mp0 to zwykle muzyka
  while grep -q "^mp$n:" <<<"$cfg"; do n=$((n + 1)); done
  printf '%s' "$n"
}

do_install() {
  REPAIR=0
  collect_settings
  if [[ "$REPAIR" == 1 ]]; then do_repair; return; fi
  ensure_template
  local net="name=eth0,bridge=$BRIDGE,ip=$NET_IP"; [[ -n "$GW" ]] && net+=",gw=$GW"
  local dir="$LINK_BASE/$MCT"
  mkdir -p "$dir"; chmod 700 "$LINK_BASE"; chmod 755 "$dir"   # na hoście wchodzi tu tylko root
  chown 100000:100000 "$dir"
  msg_info "Tworzenie kontenera $CTID"
  pct create "$CTID" "$TEMPLATE" --hostname "$HN" --cores "$CORES" --memory "$RAM" --swap 512 \
    --rootfs "$STORAGE:$DISK" --net0 "$net" --unprivileged 1 --features nesting=1 --onboot 1 --ostype debian \
    --tags "$TAG" --timezone host --mp0 "$dir,mp=$LINK" \
    --description "<h2>Melodex Stems</h2><p>Separacja wokalu i podkładu dla Melodex (CT $MCT). Wersja $VERSION.</p><p>Bez portów sieciowych: połączenie przez $dir.</p>" >/dev/null
  UNFINISHED="$CTID"
  pct start "$CTID"
  wait_for_network
  msg_ok "Kontener $CTID działa"
  run_installer "$CTID" install
  local ni="$NI"; NI=1; link_ct; NI="$ni"   # zgoda na restart była w podsumowaniu
  UNFINISHED=""
  finished
}

do_update() {
  grep -q running <<<"$(pct status "$CTID")" || pct start "$CTID"
  wait_for_network
  if ! own_source && pct exec "$CTID" -- test -f /opt/melodex-stems/VERSION; then
    if [[ -n "${UNFINISHED:-}" ]]; then update_from_main --force; else update_from_main; fi   # naprawa instaluje od nowa także bez zmian
  else   # wskazana paczka albo niedokończona instalacja
    resolve_source
    run_installer "$CTID" update
    msg_ok "Zaktualizowano do $VERSION. Modele, wyniki i ustawienia zachowane."
  fi
  local mct; mct=$(link_target "$CTID")
  if [[ -z "${UNFINISHED:-}" && -n "$mct" && -z "$(melodex_mount "$mct")" ]]; then
    printf ' %s⚠️  Kontener nie jest połączony z Melodexem. Połącz go: %s repair %s%s\n' "$YW" "$SELF" "$CTID" "$CL"
  fi
}

do_resources() {
  local cfg cores ram
  cfg=$(pct config "$CTID")
  cores=$(ask_input "CPU" "Liczba rdzeni kontenera (host ma $(nproc)):" "$(awk '/^cores:/ {print $2}' <<<"$cfg")") || die "Anulowano"
  ram=$(ask_input "RAM" "Pamięć RAM (MiB):" "$(awk '/^memory:/ {print $2}' <<<"$cfg")") || die "Anulowano"
  check_resources "$cores" "$ram"
  pct set "$CTID" --cores "$cores" --memory "$ram"
  msg_ok "CPU: $cores, RAM: $ram MiB (działa od razu, bez restartu)"
}

do_disk() {
  local add
  add=$(ask_input "Dysk" "O ile GiB powiększyć dysk? (zmniejszyć się nie da)" "10") || die "Anulowano"
  [[ "$add" =~ ^[1-9][0-9]*$ ]] || die "Nieprawidłowa wartość"
  pct resize "$CTID" rootfs "+${add}G" >/dev/null
  msg_ok "Dysk powiększony o $add GiB"
}

do_unlink() {
  local mct mp; mct=$(link_target "$CTID")
  [[ -n "$mct" ]] || die "Kontener $CTID nie jest połączony z Melodex"
  mp=$(melodex_mount "$mct")
  [[ -n "$mp" ]] || die "Melodex $mct nie ma podłączonej separacji"
  ask_yesno "Odłączenie" "Odłączyć separację od Melodex (CT $mct)?\n\nMelodex zostanie zrestartowany. Kontener $CTID zostaje: możesz go później połączyć ponownie albo usunąć w panelu Proxmox." || die "Anulowano"
  restart_ct "$mct" --delete "$mp"
  msg_ok "Odłączono"
}

# W konsoli kontenera ten sam skrypt aktualizuje aplikację, jak w community-scripts (argumenty są zbędne).
update_here() {
  [[ -d /opt/melodex-stems ]] || die "Tu nie ma Melodex Stems ani Proxmox VE. Instalacja: uruchom to polecenie w konsoli hosta Proxmox. Aktualizacja: na hoście albo w konsoli kontenera separacji."
  command -v curl >/dev/null || die "Brak programu curl. Zainstaluj go: apt-get update && apt-get install -y curl"
  # Zawsze skrypt z main: ten z wersji 1.2.1 i starszych widzi tylko wydania, a 1.0.0 nie ma go wcale.
  header
  work_dir
  if own_source; then resolve_source; UPDATE_SRC="$SRC"; export UPDATE_SRC; fi
  fetch_updater
  UPDATE_REPO="$REPO" UPDATE_BRANCH="$BRANCH" bash "$WORK/update.sh" || exit 1
}

main() {
  case "${1:-}" in
    ""|update|repair) ;;
    *) printf 'Użycie: %s [update|repair [CTID]]\n' "$SELF"; [[ "$1" == -h || "$1" == --help ]]; exit ;;
  esac
  [[ $EUID -eq 0 ]] || die "Uruchom jako root"
  if ! command -v pveversion >/dev/null; then update_here; return; fi
  [[ "$NI" == 1 ]] || command -v whiptail >/dev/null || die "Brak whiptail"
  header
  work_dir
  if [[ -n "${1:-}" ]]; then
    if [[ -n "${2:-}" ]]; then CTID="$2"; require_stems_ct "$CTID"; else pick_stems_ct; fi
    if [[ "$1" == update ]]; then do_update; else do_repair; fi
    return
  fi
  resolve_source
  msg_ok "Paczka $APP $VERSION"
  if [[ "$NI" == 1 || -z "$(cts_with_tag "$TAG")" ]]; then do_install; return; fi

  local choice
  choice=$(whiptail --backtitle "$BT" --title "$APP" --menu "Ustawienia kontenera separacji" 18 72 7 \
    "1" "Aktualizuj aplikację" \
    "2" "Zmień CPU i RAM" \
    "3" "Powiększ dysk" \
    "4" "Odłącz od Melodex" \
    "5" "Napraw / połącz ponownie z Melodex" \
    "6" "Nowa instalacja (dla kolejnego Melodexa)" 3>&1 1>&2 2>&3) || die "Anulowano"
  if [[ "$choice" == 6 ]]; then do_install; return; fi
  pick_stems_ct
  case "$choice" in 1) do_update ;; 2) do_resources ;; 3) do_disk ;; 4) do_unlink ;; 5) do_repair ;; esac
}

main "$@"
