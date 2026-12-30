# Melodex Stems

Dodatek do [Melodex](https://github.com/grzybek27/melodex): osobny kontener LXC, który rozdziela utwory na **wokal** i **podkład** oraz rozpoznaje **tekst piosenek**.
Instaluje się jednym skryptem na hoście Proxmox VE, tak jak skrypty community-scripts.

- Debian 13, unprivileged LXC; domyślnie 4 rdzenie, 8 GB RAM, 20 GB dysku; karta graficzna nie jest potrzebna
- Silnik: [audio-separator](https://github.com/nomadkaraoke/python-audio-separator) (silnik modeli znanych z Ultimate Vocal Remover)
- Dwa podkłady do wyboru: oryginalny (wokal + podkład = utwór) i wyrównany, z podgłośnionymi miejscami, w których muzyka cichnie pod wokalem
- Tekst piosenek z czasem każdej linijki i każdego słowa oraz oznaczeniem niepewnych słów; model wybiera się w Melodexie przy każdym utworze:
  - [Cohere Transcribe 2.0](https://huggingface.co/CohereLabs/cohere-transcribe-2.0) przez [transcribe.cpp](https://github.com/handy-computer/transcribe.cpp): domyślny, zwykle najdokładniejszy, 14 języków
  - [Whisper large-v3](https://huggingface.co/openai/whisper-large-v3) przez [faster-whisper](https://github.com/SYSTRAN/faster-whisper): ok. 100 języków
- **Połączenie z Melodexem tylko lokalne**: gniazdo Unix w katalogu hosta zamontowanym w obu kontenerach.
  Usługa nie otwiera żadnego portu, a kontener nie ma dostępu do biblioteki muzyki (dostaje tylko zlecony plik)

## Instalacja

Wymaga działającego kontenera [Melodex](https://github.com/grzybek27/melodex). W powłoce **hosta Proxmox VE** (8 lub 9) jako root:

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/grzybek27/melodex-stems/main/ct/melodex-stems.sh)"
```

Skrypt znajduje Melodexa, tworzy kontener, instaluje PyTorch dla CPU, pobiera modele (ok. 6,4 GB) i łączy oba kontenery.
Melodex jest przy tym **na chwilę restartowany**.

Bez pytań:

```bash
STEMS_NONINTERACTIVE=1 bash -c "$(curl -fsSL https://raw.githubusercontent.com/grzybek27/melodex-stems/main/ct/melodex-stems.sh)"
# opcjonalnie: STEMS_MELODEX_CTID STEMS_CTID STEMS_HOSTNAME STEMS_STORAGE STEMS_BRIDGE STEMS_IP=192.168.1.60/24 STEMS_GW
#              STEMS_CORES STEMS_RAM STEMS_DISK
```

## Ustawienia

| Gdzie | Co |
|---|---|
| Melodex → Ustawienia → Kontener separacji | podgląd stanu, procesora, RAM i dysku; wstrzymanie, restart i dziennik usługi; wybór, pobieranie i usuwanie modeli; kto może zlecać, maks. długość utworu, liczba używanych rdzeni, format wyniku, limit miejsca, długość kolejki; lista gotowych ścieżek z usuwaniem i rozdzielaniem od nowa |
| Melodex → Ustawienia → Kolejka | co jest liczone, ile potrwa, zmiana kolejności, usuwanie i ponawianie |
| polecenie instalacji uruchomione ponownie na hoście | rdzenie i RAM (bez restartu), powiększenie dysku, aktualizacja, odłączenie i ponowne połączenie z Melodexem |

Przydziału rdzeni, RAM i dysku nie da się zmienić z przeglądarki celowo: wymagałoby to dania aplikacji władzy nad hostem.

## Model i jakość

Podstawowy model, wybrany pod kątem jakości: **Mel-Band RoFormer** (Kimberley Jensen), licencja wag **MIT**, 0,9 GB. Nie jest częścią paczki, pobiera go instalator.
Na liście biblioteki audio-separator ma najwyższy wynik dla wokalu (SDR 12,6). Wynik zapisywany jest w FLAC (bezstratnie) lub MP3 320 kb/s.

W panelu można pobrać drugi: **Mel-Band RoFormer Duality** (Aname-Tommy, Apache-2.0, 0,9 GB). W naszych próbach zostawiał w podkładzie dużo mniej wokalu (−48 zamiast −35 dB),
a podstawowy nieco wierniej oddawał muzykę (16,7 zamiast 16,4 dB). Czas pracy jest taki sam. Model wybiera się dla wszystkich nowych utworów albo osobno przy jednym.
Do wyboru trafiają tylko modele z licencją, która pozwala na użycie w sklepie.

Czas zależy od procesora. Na 4 rdzeniach Xeon E5-2697 v3 to ok. 3,5× długości utworu, czyli ok. 14 minut dla 4-minutowego nagrania.
Więcej rdzeni skraca czas.

Licencja modelu nie daje praw do nagrań: do udostępniania lub sprzedaży wokalu i podkładu potrzebna jest zgoda właścicieli praw do utworu.

### Bez perkusji i bez basu

Osobne zadanie, które nie rusza wokalu i podkładu. W Melodexie jest domyślnie wyłączone, a po włączeniu pobiera model **SC-Former Small** (ZFTurbo, licencja wag **MIT**, 40 MB).
Wynik to oryginał minus rozpoznany instrument. Praca trwa mniej więcej tyle co utwór. W naszej próbie na 8 utworach o znanych ścieżkach zgodność z prawdziwym nagraniem
bez instrumentu wyniosła średnio 25 dB dla perkusji i 10,5 dB dla basu, więc resztki basu bywają słyszalne. Model uczono na zbiorach MUSDB18-HQ i MoisesDB; autor udostępnia go bez gwarancji dotyczących tych nagrań.

## Utrzymanie

- Aktualizacja: w konsoli kontenera wpisz `update` (samo sprawdzenie: `update --check`) albo na hoście użyj polecenia instalacji
  z dopiskiem ` -- update <CTID>`. Model, wyniki i ustawienia zostają, a gdy aktualizacja się nie uda albo zostanie przerwana, wraca poprzednia wersja.
  Przebieg ostatnich aktualizacji: `update --log` albo w Melodexie Ustawienia → System → „Pokaż przebieg”.
  `update` zawsze sprawdza gałąź `main`, wypisuje nowe zmiany i instaluje je wszystkie, także te sprzed kolejnego wydania.
- Automatycznie: w Ustawieniach Melodexa, w kategorii System. Kontener separacji kończy najpierw zlecone zadania.
- Logi w kontenerze: `journalctl -u melodex-stems`. Stan: `curl --unix-socket /srv/melodex-stems/stems.sock http://localhost/status`.
- Przerwana instalacja lub utracone połączenie: polecenie instalacji z dopiskiem ` -- repair <CTID>`. Po ręcznym usunięciu kontenera separacji wystarczy uruchomić instalację od nowa.
- **Połączenie wiąże Melodexa z tym hostem.** Proxmox nie migruje kontenerów z takim katalogiem i nie robi ich migawek. Przed przeniesieniem
  odłącz separację, a po odtworzeniu Melodexa na innym hoście usuń punkt montowania: `pct set <CTID> --delete mpN`.
- Usunięcie: menu → „Odłącz od Melodex”, potem usuń kontener w panelu Proxmox.
- Restart usługi przerywa zadania w toku i w kolejce; gotowe ścieżki, lista nieudanych i czasy ostatnich zadań (`data/history.json`) zostają.

## Struktura

```
ct/melodex-stems.sh                skrypt hosta (kreator, ustawienia kontenera, aktualizacja)
install/melodex-stems-install.sh   instalacja wewnątrz kontenera
backend/melodex_stems/             usługa (FastAPI na gnieździe Unix, kolejka, model)
backend/tests/                     pytest (atrapa modelu)
tools/package.sh                   buduje dist/
.github/workflows/                 wydanie z paczką po wypchnięciu tagu
```

Nowe wydanie: podnieś `VERSION` w `backend/melodex_stems/config.py`, potem `git tag vX.Y.Z && git push origin main vX.Y.Z`.
Nowa instalacja pobiera najnowsze wydanie, a `update` najnowszy kod z `main`. Dlatego na `main` trafia tylko sprawdzony kod.

## Licencja

Kod: [MIT](LICENSE). Modele pobierane przez instalator mają własne licencje i nie są częścią tego repozytorium.
