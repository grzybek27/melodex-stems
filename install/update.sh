#!/usr/bin/env bash
# Melodex Stems — aktualizacja z konsoli kontenera: wpisz `update` (jak w community-scripts).
# Instalator kopiuje ten plik do /usr/bin/update.
#   update           pokazuje i instaluje wszystkie nowe zmiany z gałęzi main, także niewydane
#   update --check   tylko pokazuje nowe zmiany
#   update --force   instaluje ponownie, nawet gdy nie ma zmian
#   update --log     pokazuje przebieg ostatnich aktualizacji (to samo co w Ustawieniach Melodexa → System)
#   update --auto    dla systemd: aktualizacja z panelu Melodexa
# UPDATE_REPO=właściciel/repo zmienia repozytorium, UPDATE_BRANCH gałąź, UPDATE_SRC=plik.tar.gz instaluje z pliku.
set -Eeuo pipefail

APP_NAME="Melodex Stems"
NAME=melodex-stems
APP=/opt/melodex-stems
SRC_VAR=STEMS_SRC
REPO="${UPDATE_REPO:-grzybek27/melodex-stems}"
BRANCH="${UPDATE_BRANCH:-main}"
COMMIT_FILE="$APP/backend/COMMIT"  # w backend: każda podmiana kodu go usuwa, a wycofanie przywraca

YW=$'\033[33m'; GN=$'\033[1;92m'; RD=$'\033[01;31m'; CL=$'\033[m'
msg_info()  { printf ' %s⏳%s %s...\n' "$YW" "$CL" "$1"; }
msg_ok()    { printf ' %s✔️ %s %s\n' "$GN" "$CL" "$1"; }
die()       { printf ' %s✖️ %s %s\n' "$RD" "$CL" "$1" >&2; exit 1; }

# Najnowszy kod z gałęzi main, a nie tylko wydania. Adresy bez limitów API GitHuba i bez pamięci podręcznej CDN.
remote_refs() { curl -fsS --retry 2 --max-time 30 "https://github.com/$REPO.git/info/refs?service=git-upload-pack" | tr -d '\000'; }
ref_commit() { sed -n "s#^[0-9a-f]\{4\}\([0-9a-f]\{40\}\) $2\$#\1#p" <<<"$1"; }   # ref_commit "lista" refs/…

show_changes() {  # show_changes [zainstalowany commit]: lista zmian od najnowszej; GitHub podaje najwyżej 20
  local feed; feed=$(curl -fsSL --retry 2 --max-time 30 "https://github.com/$REPO/commits/$BRANCH.atom") || return 0
  LC_ALL=C.UTF-8 python3 -I -c '
import sys, xml.etree.ElementTree as ET
atom, installed = "{http://www.w3.org/2005/Atom}", sys.argv[1]
print(" Nowe zmiany:")
for entry in ET.fromstring(sys.stdin.buffer.read()).iter(atom + "entry"):
    if installed and entry.findtext(atom + "id").endswith(installed):
        break
    title = "".join(c for c in " ".join(entry.findtext(atom + "title").split()) if c.isprintable())
    print("  •", entry.findtext(atom + "updated")[:10], title)
else:
    print("  … i wcześniejsze")
' "$1" <<<"$feed" 2>/dev/null || true
}

# --- aktualizacja z panelu: na prośbę Melodexa (systemd: melodex-stems-update) ---
report() {  # report stan komunikat -> plik, który pokazuje panel
  python3 -I - "$APP/update-status.json" "$1" "$2" <<'EOF'
import json, os, sys, time
path, state, message = sys.argv[1:]
with open(path + ".part", "w", encoding="utf-8") as f:
    json.dump({"state": state, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "message": message}, f, ensure_ascii=False)
os.chmod(path + ".part", 0o644)
os.replace(path + ".part", path)
EOF
}

# Przebieg na ekran i do pliku, który pokazuje panel. Nieudany zapis niczego nie przerywa, a Ctrl+C i zamknięta konsola
# nie zatrzymują zapisu, bo instalator cofa wtedy zmiany i jego komunikaty są najważniejsze.
logged() {  # logged polecenie…; kod wyjścia polecenia zostaje
  local log="$APP/update.log"
  { { tail -n 2000 "$log" 2>/dev/null || true; printf '=== %s ===\n' "$(date '+%Y-%m-%d %H:%M:%S')"; } > "$log.part"
    chmod 640 "$log.part"; chgrp "$NAME" "$log.part"; mv -f "$log.part" "$log"; } 2>/dev/null || true
  "$@" 2>&1 | { trap '' HUP INT; tee -a "$log" 2>/dev/null || true; }
}

auto() {
  local data="$APP/data" now skip="" out state=ok n=0
  now="$data/update-now"
  [[ -e "$now" ]] || return 0
  grep -qsx manual "$now" || skip=1
  rm -f "$now"   # najpierw, bo dopóki plik istnieje, systemd uruchamia aktualizację od nowa
  # Aktualizacja przerwałaby separację, więc czekamy, aż skończą się zlecone zadania (najwyżej 6 godzin).
  while [[ "$(curl -fsS --max-time 10 --unix-socket /srv/melodex-stems/stems.sock http://localhost/status 2>/dev/null)" == *'"busy":true'* ]]; do
    if (( n++ == 0 )); then report waiting "Czeka na koniec zadań"; fi
    if (( n > 360 )); then report error "Kontener separacji był zajęty przez 6 godzin. Spróbuję następnym razem"; return 0; fi
    sleep 60
  done
  report running "Trwa aktualizacja"
  out=$(UPDATE_SKIP_FAILED=$skip bash /usr/bin/update 2>&1) || state=error
  printf '%s\n' "$out"   # całość: journalctl -u $NAME-update
  report "$state" "$(sed -E 's/\x1b\[[0-9;]*m//g; s/^[^[:alnum:]]+//' <<<"$out" | grep . | tail -1)"
}

main() {
  local mode="${1:-}" current
  umask 022  # pliki z paczki czyta użytkownik usługi
  case "$mode" in ""|--check|--force|--auto|--log) ;; *) printf 'Użycie: update [--check|--force|--log]\n'; [[ "$mode" == -h || "$mode" == --help ]]; exit ;; esac
  [[ $EUID -eq 0 ]] || die "Uruchom jako root"
  current=$(cat "$APP/VERSION" 2>/dev/null) || die "Nie znaleziono instalacji $APP_NAME w $APP"
  if [[ "$mode" == --auto ]]; then auto; return; fi
  if [[ "$mode" == --log ]]; then cat "$APP/update.log" 2>/dev/null || printf ' Nie ma jeszcze zapisu żadnej aktualizacji\n'; return; fi
  exec 9>"/run/$NAME-update.lock"; flock -n 9 || die "Aktualizacja już trwa"
  WORK=$(mktemp -d); trap 'rm -rf "${WORK:?}"' EXIT
  if [[ "$mode" == --check ]]; then install_changes; else logged install_changes; fi
}

install_changes() {  # korzysta ze zmiennych mode, current i WORK z main
  local latest pkg refs commit="" installed=""
  pkg="$WORK/$NAME.tar.gz"

  if [[ -n "${UPDATE_SRC:-}" ]]; then
    cp "$UPDATE_SRC" "$pkg" || die "Nie można odczytać pliku: $UPDATE_SRC"
  else
    refs=$(remote_refs) || die "Nie udało się sprawdzić zmian na github.com/$REPO (brak sieci albo repozytorium jest prywatne)"
    commit=$(ref_commit "$refs" "refs/heads/$BRANCH")
    [[ -n "$commit" ]] || die "Repozytorium github.com/$REPO nie ma gałęzi $BRANCH"
    # Instalacja z wydania nie zapisuje commita: bierzemy go z tagu (dla tagu z opisem z wpisu „^{}”).
    if [[ -f "$COMMIT_FILE" ]]; then installed=$(cat "$COMMIT_FILE")
    else installed=$(ref_commit "$refs" "refs/tags/v$current^{}"); installed="${installed:-$(ref_commit "$refs" "refs/tags/v$current")}"; fi
    if [[ "$mode" != --force && "$installed" == "$commit" ]]; then msg_ok "$APP_NAME $current (${commit:0:7}): brak nowych zmian"; return; fi
    if [[ -n "${UPDATE_SKIP_FAILED:-}" && "$mode" != --force && "$(cat "$APP/update-failed" 2>/dev/null)" == "$commit" ]]; then
      die "Zmiana ${commit:0:7} nie dała się wcześniej zainstalować. Czekam na następną"
    fi
    if [[ "$installed" != "$commit" ]]; then show_changes "$installed"; fi
    if [[ "$mode" == --check ]]; then printf ' Aby zainstalować, wpisz: update\n'; return; fi
    msg_info "Pobieranie $APP_NAME (${commit:0:7})"
    curl -fsSL --retry 2 "https://github.com/$REPO/archive/$commit.tar.gz" -o "$WORK/src.tar.gz" || die "Nie udało się pobrać kodu ${commit:0:7}"
    mkdir "$WORK/src"
    tar -xzf "$WORK/src.tar.gz" -C "$WORK/src" --strip-components=1 --no-same-owner || die "Uszkodzone archiwum z GitHuba"
    bash "$WORK/src/tools/package.sh" >/dev/null || die "Nie udało się zbudować paczki"
    mv "$WORK/src/dist/$NAME.tar.gz" "$pkg"
  fi
  tar -xzf "$pkg" -C "$WORK" "install/$NAME-install.sh" VERSION 2>/dev/null || die "Uszkodzona paczka"
  latest=$(cat "$WORK/VERSION")
  if [[ "$mode" == --check ]]; then printf ' Wersja w pliku: %s, zainstalowana: %s\n' "$latest" "$current"; return; fi
  env "$SRC_VAR=$pkg" bash "$WORK/install/$NAME-install.sh" update </dev/null || {
    printf '%s\n' "$commit" > "$APP/update-failed"
    die "Aktualizacja nie powiodła się, działa poprzednia wersja"
  }
  rm -f "$APP/update-failed"
  if [[ -n "$commit" ]]; then printf '%s\n' "$commit" > "$COMMIT_FILE"; fi   # dopiero po udanej aktualizacji
  msg_ok "$APP_NAME: $current → $latest${commit:+ (${commit:0:7})}. Dane i ustawienia zachowane."
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then main "$@"; fi   # testy tylko wczytują funkcje
