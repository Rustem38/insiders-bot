"""Kijkt of de hoofdlus van de live-bot blijft hangen en schrijft dan op welke threads de processor bezet houden."""
import asyncio
import os
import sys
import threading
import time

TRAAG = 3.0          # seconden stilstand van de hoofdlus voordat we iets opschrijven
RUST = 120           # hooguit één keer per zoveel seconden

_slag = {"t": 0.0}


def cpu_per_thread():
    """{thread-id: processortijd in seconden} van dit programma."""
    uit, tik = {}, os.sysconf("SC_CLK_TCK")
    try:
        for tid in os.listdir("/proc/self/task"):
            v = open(f"/proc/self/task/{tid}/stat").read().rsplit(")", 1)[1].split()
            uit[int(tid)] = (int(v[11]) + int(v[12])) / tik
    except OSError:
        pass
    return uit


def plek(frame):
    """De binnenste twee plekken in onze eigen code, bijvoorbeeld 'hunt.py:step:120 < live.py:_hunt:2440'."""
    r = []
    while frame and len(r) < 2:
        c = frame.f_code
        if "insiders_bot" in c.co_filename:
            r.append(f"{os.path.basename(c.co_filename)}:{c.co_name}:{frame.f_lineno}")
        frame = frame.f_back
    return " < ".join(r) or "-"


def geheugen():
    try:
        m = {x.split(":")[0]: int(x.split()[1]) // 1024 for x in open("/proc/meminfo")}
        return f"geheugen vrij {m['MemAvailable']} MB, wisselbestand {m['SwapTotal'] - m['SwapFree']} MB"
    except (OSError, KeyError, ValueError, IndexError):
        return "geheugen onbekend"


def drukste(voor, na, n=3):
    frames, namen = sys._current_frames(), {t.native_id: t for t in threading.enumerate()}
    top = sorted(((na[i] - voor.get(i, 0), i) for i in na), reverse=True)[:n]
    return " | ".join(f"{d:.1f}s {plek(frames.get(namen[i].ident)) if i in namen else '?'}" for d, i in top if d >= 0.1)


def _kijk(schrijf):
    laatst, voor, t0 = 0.0, cpu_per_thread(), time.monotonic()
    while True:
        time.sleep(1)
        nu = time.monotonic()
        stil = nu - _slag["t"]
        if stil > TRAAG and nu - laatst > RUST:
            laatst = nu
            schrijf(f"TRAAG: hoofdlus {stil:.1f} s stil; in {nu - t0:.0f} s processor: {drukste(voor, cpu_per_thread())}; "
                    f"belasting {os.getloadavg()[0]:.1f}, {geheugen()}")
        if nu - t0 >= 5:
            voor, t0 = cpu_per_thread(), nu


async def hartslag(schrijf=print):
    """schrijf: de print van live.py, zodat de regels ook in /data.json komen."""
    _slag["t"] = time.monotonic()
    threading.Thread(target=_kijk, args=(schrijf,), daemon=True).start()
    while True:
        _slag["t"] = time.monotonic()
        await asyncio.sleep(0.5)
