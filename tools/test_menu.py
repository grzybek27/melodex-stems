"""Test menu ustawień kontenera (whiptail) przez pexpect — uruchamiać na hoście Proxmox.

  python3 test_menu.py /root/melodex-stems-test/melodex-stems.sh <CTID>
Zmienia CPU i RAM kontenera, sprawdza skutek i odmowy, a na końcu przywraca poprzednie wartości.
"""
import re
import subprocess
import sys
import time

import pexpect

SCRIPT, CTID = sys.argv[1:3]
fails = 0


def config():
    out = subprocess.run(["pct", "config", CTID], capture_output=True, text=True, check=True).stdout
    return {k: re.search(rf"^{k}: (\d+)$", out, re.M)[1] for k in ("cores", "memory")}


def check(ok, label):
    global fails
    fails += not ok
    print("✔" if ok else "✖", label, flush=True)


def resources(cores, ram):
    p = pexpect.spawn("bash", [SCRIPT], env={"TERM": "xterm", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"},
                      encoding="utf-8", timeout=30, dimensions=(40, 120))
    p.expect("Ustawienia kontenera")
    time.sleep(0.5)  # whiptail kończy rysowanie
    p.send("\x1b[B\r")
    for prompt, value in (("Liczba rdzeni", cores), ("RAM .MiB", ram)):
        p.expect(prompt)
        time.sleep(0.5)
        p.send("\x7f" * 8 + str(value) + "\r")
    p.expect(pexpect.EOF)
    p.close()
    return p.exitstatus, p.before


before = config()
code, _ = resources(2, 6144)
check(code == 0 and config() == {"cores": "2", "memory": "6144"}, f"zmiana CPU i RAM: {config()}")
code, out = resources(0, 6144)
check(code != 0 and "Rdzenie" in out and config()["cores"] == "2", "0 rdzeni odrzucone")
code, out = resources(2, 1000)
check(code != 0 and "4096" in out and config()["memory"] == "6144", "za mało RAM odrzucone")
code, _ = resources(before["cores"], before["memory"])
check(code == 0 and config() == before, f"przywrócono: {config()}")
sys.exit(1 if fails else 0)
