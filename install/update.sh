#!/usr/bin/env bash
# Melodex Stems — aktualizacja z konsoli kontenera: wpisz `update` (jak w community-scripts).
# Instalator kopiuje ten plik do /usr/bin/update.
#   update           najnowsze wydanie z GitHuba; nic nie robi, gdy wersja jest aktualna
#   update --check   tylko sprawdza
#   update --force   instaluje ponownie najnowsze wydanie
# UPDATE_REPO=właściciel/repo zmienia repozytorium, UPDATE_SRC=plik.tar.gz instaluje z pliku.
set -Eeuo pipefail

APP_NAME="Melodex Stems"
NAME=melodex-stems
APP=/opt/melodex-stems
SRC_VAR=STEMS_SRC
REPO="${UPDATE_REPO:-grzybek27/melodex-stems}"

YW=$'\033[33m'; GN=$'\033[1;92m'; RD=$'\033[01;31m'; CL=$'\033[m'
msg_info()  { printf ' %s⏳%s %s...\n' "$YW" "$CL" "$1"; }
msg_ok()    { printf ' %s✔️ %s %s\n' "$GN" "$CL" "$1"; }
die()       { printf ' %s✖️ %s %s\n' "$RD" "$CL" "$1" >&2; exit 1; }

latest_version() {  # wersja z adresu, na który przekierowuje „latest”: bez limitów API GitHuba
  local url
  url=$(curl -fsSLI --retry 2 --max-time 30 -o /dev/null -w '%{url_effective}' "https://github.com/$REPO/releases/latest") || return 1
  [[ "$url" =~ /releases/tag/v([0-9]+\.[0-9]+\.[0-9]+)$ ]] || return 1
  printf '%s' "${BASH_REMATCH[1]}"
}

main() {
  local mode="${1:-}" current latest pkg
  case "$mode" in ""|--check|--force) ;; *) printf 'Użycie: update [--check|--force]\n'; [[ "$mode" == -h || "$mode" == --help ]]; exit ;; esac
  [[ $EUID -eq 0 ]] || die "Uruchom jako root"
  current=$(cat "$APP/VERSION" 2>/dev/null) || die "Nie znaleziono instalacji $APP_NAME w $APP"
  exec 9>"/run/$NAME-update.lock"; flock -n 9 || die "Aktualizacja już trwa"
  WORK=$(mktemp -d); trap 'rm -rf "${WORK:?}"' EXIT
  pkg="$WORK/$NAME.tar.gz"

  if [[ -n "${UPDATE_SRC:-}" ]]; then
    cp "$UPDATE_SRC" "$pkg" || die "Nie można odczytać pliku: $UPDATE_SRC"
  else
    latest=$(latest_version) || die "Nie udało się sprawdzić wydań github.com/$REPO (brak sieci, brak wydania albo repozytorium jest prywatne)"
    if [[ "$mode" != --force ]] && [[ "$(printf '%s\n' "$current" "$latest" | sort -V | tail -1)" == "$current" ]]; then
      msg_ok "$APP_NAME $current: aktualna wersja"; return
    fi
    if [[ "$mode" == --check ]]; then printf ' Dostępna wersja %s (zainstalowana %s). Aby zaktualizować, wpisz: update\n' "$latest" "$current"; return; fi
    msg_info "Pobieranie $APP_NAME $latest (zainstalowana $current)"
    curl -fsSL --retry 2 "https://github.com/$REPO/releases/download/v$latest/$NAME.tar.gz" -o "$pkg" || die "Nie udało się pobrać paczki $latest"
  fi
  tar -xzf "$pkg" -C "$WORK" "install/$NAME-install.sh" VERSION 2>/dev/null || die "Uszkodzona paczka"
  latest=$(cat "$WORK/VERSION")
  if [[ "$mode" == --check ]]; then printf ' Wersja w pliku: %s, zainstalowana: %s\n' "$latest" "$current"; return; fi
  env "$SRC_VAR=$pkg" bash "$WORK/install/$NAME-install.sh" update </dev/null || die "Aktualizacja nie powiodła się (komunikat wyżej)"
  msg_ok "$APP_NAME: $current → $latest. Dane i ustawienia zachowane."
}

main "$@"
