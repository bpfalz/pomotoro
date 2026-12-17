#!/usr/bin/env python3
"""Pixel Totoro Pomodoro widget.

A frameless timer parked in the bottom-right corner of the desktop. Type the
minutes straight onto its belly, name the task, hit start. The belly is a clock
face: the elapsed slice fills in pale teal against dark. When time is up he
comes to the front and shivers in the rain, belly reading 00:00, while a beep
counts it out.

Stdlib only. Run `python pomodoro.py --selftest` to check the logic.
"""
from __future__ import annotations

import ctypes
import datetime as dt
import math
import json
import os
import queue
import threading
import random
import sys
import time
import tkinter as tk

import font5x7 as F

# ---------------------------------------------------------------- settings

# SecondBrain build: every focus block is written to the vault's focus log,
# one line per session in logs/focus/YYYY-MM-DD.md (the day it started):
#
#   - HH:MM | 25m | task | category | outcome
#
# which is exactly what LifeBot's !log writes and its !stats / !today read.
# "auto" finds the vault by walking up from this file to the folder that
# holds .obsidian. POMOTORO_VAULT (a path, or "off") or "vault" in state.json
# override it. Breaks are never logged: they would read as focus time.
# (append_log below is upstream's monthly Dataview writer, kept but unused.)
LOG_SESSIONS = "auto"
FOCUS_CATEGORIES = ("deep", "admin", "meeting", "coaching", "personal")
FOCUS_OUTCOMES = ("done", "partial", "quit")
DEFAULT_CATEGORY = "deep"
MIN_LOG_SECONDS = 60            # a timer abandoned inside a minute is a misfire
                                # (one that runs out is always logged, even a short test)
REVIEW_TIMEOUT_MS = 15 * 60 * 1000   # an ignored review panel saves and closes
TRAY = True                     # an icon in the taskbar's notification area
VAULT_NAME = "SecondBrain"      # for the obsidian:// link in the tray menu
LOG_DIR = os.path.join(os.path.expanduser("~"), "Notes", "Pomodoro")
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state.json")

DEFAULT_MINUTES = 50
MARGIN = 18                    # equal gap from the right edge and the taskbar
BASE_SCALE = 4                 # screen pixels per sprite pixel at 100% scaling
SCALE = BASE_SCALE
KEY = "#ff00ff"                # magenta stands in for transparent

TICK_MS = 33                    # 30 fps while a timer counts: the digits only
                                # need a second, but the slice around them
                                # fills continuously, and at 200 ms it stepped
TICK_REST_MS = 200              # every other state is a still picture -- the
                                # shower draws its own frames -- so he stops
                                # waking the machine 30 times a second to
                                # redraw something that has not changed

GRID_W, GRID_H = 44, 63
DISC_CX, DISC_CY, DISC_R = 22, 47, 11.0     # belly clock, in sprite pixels

# When the timer ends it comes on to rain and he shivers in it until it
# passes. He is the same size throughout, so the window is no longer sized
# around a swell: it keeps HEADROOM worth of clear room up and to the left of
# where he rests, which is the room the rain falls through.
HEADROOM = 1.2                  # window size as a multiple of the sprite
SHOWER_MS = 3000                # the shiver and the rain, start to finish
SHOWER_STEP_MS = 45             # 37 frames; any slower and the rain strobes
SHOWER_RAIN = 46                # streaks falling at any one moment

# The shiver is measured frame by frame off the bouncing avocado in the video
# this is modelled on, at 9:24. Three things came out of that. It holds an
# offset for three or four frames and then jumps, rather than wobbling
# smoothly -- sampling a new offset every frame reads as a buzz, not a shiver.
# It travels about half again as far sideways as it does up and down. And the
# peak travel is only about 3% of its own width, which is far less than it
# looks: the eye reads the jumping, not the distance.
SHAKE_X = 1.5                   # sprite pixels, peak
SHAKE_Y = 1.0
SHAKE_HOLD = 3                  # frames per offset, which is about 3.5 Hz
SHAKE_SETTLE = 0.15             # of the shower spent easing off

PALETTE = {
    ".": KEY, "O": "#2f2f2f",
    "D": "#4d4d4d",            # ear tips, arms, feet, shading
    "M": "#878787",            # main grey coat
    "L": "#9e9e9e",            # lit edge and inner ear
    "C": "#ffffff",            # belly
    "K": "#8c8c8c",            # the marks on it
    "E": "#2f2f2f",            # eyes and nose
    "W": "#ffffff", "B": "#ff6b81",
    "G": "#6cc24a",            # the leaf on his head
    "V": "#3f8a2c",            # its vein, stem and shaded edge
}

# the clock face moved off brown to sit with the grey coat and white belly
DISC_DARK = "#334a52"          # time remaining
DISC_LIT = "#7aa3ab"           # time already spent
DISC_EDGE = "#1e2c31"
CREAM = "#f3f8f9"
TAN = "#b3cbd0"
INK = "#22333a"

# ------------------------------------------------------------------ sprite


def _blank():
    return [["." for _ in range(GRID_W)] for _ in range(GRID_H)]


def _ellipse(g, cx, cy, rx, ry, ch):
    for y in range(GRID_H):
        for x in range(GRID_W):
            if ((x - cx) / rx) ** 2 + ((y - cy) / ry) ** 2 <= 1.0:
                g[y][x] = ch


def _ear(g, tip_x, base_x, tip_y, base_y, half, ch):
    """A tall ear that leans: the centre slides from tip to base as it widens."""
    span = base_y - tip_y
    for y in range(tip_y, base_y + 1):
        t = (y - tip_y) / span
        cx = tip_x + (base_x - tip_x) * t
        w = 0.5 + (half - 0.5) * t
        for x in range(round(cx - w), round(cx + w) + 1):
            if 0 <= x < GRID_W and 0 <= y < GRID_H:
                g[y][x] = ch


def _outline(g, body="DMLCKBWEGV", ch="O"):
    src = [row[:] for row in g]
    for y in range(GRID_H):
        for x in range(GRID_W):
            if src[y][x] != ".":
                continue
            for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                ny, nx = y + dy, x + dx
                if 0 <= ny < GRID_H and 0 <= nx < GRID_W and src[ny][nx] in body:
                    g[y][x] = ch
                    break


def _leaf(g):
    """A small leaf resting on top of his head, between the ears, tipped a
    little to one side, with a short stem curling up and to the right."""
    cx, cy, rx, ry, tilt = 22.0, 11.2, 5.6, 2.5, 0.22
    cells = []
    for y in range(GRID_H):
        for x in range(GRID_W):
            dx, dy = x - cx, y - cy
            u = dx * math.cos(tilt) + dy * math.sin(tilt)
            v = -dx * math.sin(tilt) + dy * math.cos(tilt)
            if (u / rx) ** 2 + (v / ry) ** 2 <= 1.0:
                cells.append((x, y, v))
    for x, y, v in cells:
        g[y][x] = "V" if v > ry * 0.75 else "G"
    for x in range(20, 25):                         # the midrib
        g[round(cy + (x - cx) * math.tan(tilt))][x] = "V"
    for x in range(18, 27):                         # no gap under it
        y = max(y for cx_, y, _ in cells if cx_ == x) + 1 if any(c[0] == x for c in cells) else None
        while y is not None and y < GRID_H and g[y][x] == ".":
            g[y][x] = "M"
            y += 1
    for x, y in ((23, 9), (23, 8), (24, 7), (25, 6)):   # the stem, leaning right
        g[y][x] = "V"


def build_sprite():
    """Totoro, minus the clock face -- that is drawn as a true circle.

    Follows the bead-chart proportions: tall ears leaning outward from a single
    tapered body, eyes set wide, a small dark nose high between them, and a
    white belly carrying the marks.

    There is one face. He used to pull a furious one when the timer ran out --
    brows down, eyes narrowed, a jagged mouth -- to sell a tantrum that no
    longer happens. He stands in the rain now and takes it calmly.
    """
    g = _blank()
    # ears: tall, pointed, leaning out, with a lighter core
    _ear(g, 12, 16, 2, 18, 6.5, "D")
    _ear(g, 32, 28, 2, 18, 6.5, "D")
    _ear(g, 13, 16, 5, 17, 3.6, "L")
    _ear(g, 31, 28, 5, 17, 3.6, "L")
    # one tapered body, no separate head -- he has no neck
    _ellipse(g, 22, 24, 13.0, 12.0, "M")
    _ellipse(g, 22, 43, 18.0, 18.0, "M")
    # arms tucked against the sides, feet at the bottom
    _ellipse(g, 5, 44, 2.6, 4.4, "D")
    _ellipse(g, 39, 44, 2.6, 4.4, "D")
    _ellipse(g, 15, 59, 4.4, 2.6, "D")
    _ellipse(g, 29, 59, 4.4, 2.6, "D")
    # shading along the flanks
    for y in range(GRID_H):
        for x in range(GRID_W):
            if g[y][x] == "M" and abs(x - 22) > (10.0 if y < 30 else 15.0):
                g[y][x] = "D"
    # white belly, big enough to leave a band of it above the clock
    _ellipse(g, 22, 45, 14.5, 14.5, "C")
    # the marks: a scattered row, sparser at the edges as on the chart
    for cx, cy in ((14, 34), (18, 33), (22, 32), (26, 33), (30, 34)):
        g[cy][cx] = "K"
        for dx in (-1, 0, 1):
            g[cy + 1][cx + dx] = "K"
    # eyes: wide-set white patches with a dark pupil
    for ex in (15, 29):
        _ellipse(g, ex, 20, 3.0, 3.4, "W")
        _ellipse(g, ex, 20, 1.4, 1.6, "E")
    # nose: three dots across with one under the middle
    for x in range(21, 24):
        g[20][x] = "E"
    g[21][22] = "E"
    # blush, outboard and just under the eyes
    for bx in (11, 31):
        for dx in range(2):
            g[24][bx + dx] = "B"
    _leaf(g)
    _outline(g)
    return ["".join(r) for r in g]


def sprite_photo(grid):
    img = tk.PhotoImage(width=GRID_W, height=GRID_H)
    img.put(" ".join("{" + " ".join(PALETTE[c] for c in row) + "}" for row in grid))
    return img.zoom(SCALE)


# -------------------------------------------------------------------- data


def parse_duration(text, default_minutes=DEFAULT_MINUTES):
    """Read what was typed on the belly into seconds.

    A dot separates minutes from seconds: "25" is 25 minutes, "5.3" is five and
    a half, ".3" is 30 seconds. One digit after the dot means tens of seconds,
    which is what makes ".3" read as thirty rather than three.
    """
    text = (text or "").strip()
    if not text or text == ".":
        return default_minutes * 60
    mins, _, secs = text.partition(".")
    digits = "".join(c for c in mins if c.isdigit())
    total = int(digits) * 60 if digits else 0
    sd = "".join(c for c in secs if c.isdigit())[:2]
    if sd:
        total += min(59, int(sd) * 10 if len(sd) == 1 else int(sd))
    return max(1, min(600 * 60, total)) if total else default_minutes * 60


def chord_room(radius, dy):
    """How wide a line of text may be at `dy` above or below a circle's centre.

    The 0.88 keeps the ends off the rim rather than touching it.
    """
    dy = min(abs(dy), radius)
    return 2 * (radius ** 2 - dy ** 2) ** 0.5 * 0.88


def fit_px(text, radius, dy, px):
    """Largest glyph size at or below `px` whose line fits inside the circle."""
    room = chord_room(radius, dy)
    while px > 1 and F.text_width(text, px) > room:
        px -= 1
    return px


def fmt_clock(seconds):
    # round up, not down: a 50 minute timer should read 50:00 for its first
    # second rather than dropping to 49:59 the instant it starts, and it must
    # land on 00:00 exactly as it finishes
    seconds = max(0, math.ceil(seconds - 1e-9))
    if seconds >= 3600:
        return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def fmt_length(seconds):
    """How the finished panel describes the session that just ran."""
    m, s = divmod(int(seconds), 60)
    if m and s:
        return f"{m} MIN {s} SEC"
    return f"{m} MIN" if m else f"{s} SEC"


def log_line(when, task, seconds, mode):
    """One session as Dataview inline fields, which is Obsidian's convention.

    `(key:: value)` pairs are what Dataview indexes. Carrying the mode is
    what keeps breaks out of a focus tally: a query over this file can say
    WHERE pomodoro = "WORK" and get the real total. Without that field a ten
    minute break is indistinguishable from ten minutes of work, which is the
    discrepancy this format exists to settle.
    """
    mins = max(1, round(seconds / 60))
    return (f"- (pomodoro:: {mode.upper()}) (duration:: {mins}m) "
            f"(task:: {task}) (end:: {when:%Y-%m-%d %H:%M})")


def append_log(task, seconds, mode="work", when=None, log_dir=LOG_DIR):
    """Append a finished session to that month's note.

    Never reached unless LOG_SESSIONS is set -- see the note at the top.
    """
    when = when or dt.datetime.now()
    os.makedirs(log_dir, exist_ok=True)
    path = os.path.join(log_dir, f"{when:%Y-%m}.md")
    day = f"## {when:%Y-%m-%d}"
    existing = ""
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            existing = fh.read()
    parts = []
    if not existing:
        parts.append(f"# Pomodoro {when:%B %Y}\n")
    if day not in existing:
        parts.append(f"\n{day}\n")
    parts.append(log_line(when, task, seconds, mode) + "\n")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("".join(parts))
    return path


def find_vault(start=None):
    """The vault focus sessions are written to, or None to log nothing."""
    env = os.environ.get("POMOTORO_VAULT", "").strip()
    if env.lower() in ("off", "none", "0"):
        return None
    if env:
        return env if os.path.isdir(env) else None
    saved = load_state().get("vault")
    if isinstance(saved, str) and os.path.isdir(saved):
        return saved
    d = os.path.abspath(start or HERE)
    while True:
        if os.path.isdir(os.path.join(d, ".obsidian")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def _clean(text):
    """One line, no pipes: a pipe would shift every field after it."""
    return " ".join(str(text or "").replace("|", "/").split())


def split_tag(task):
    """'hr fix #admin' -> ('hr fix', 'admin'); the first #tag is the category."""
    words, tag = [], None
    for w in (task or "").split():
        if tag is None and w.startswith("#") and len(w) > 1:
            tag = w[1:].lower()
        else:
            words.append(w)
    return " ".join(words), tag


def focus_line(start, seconds, task, category, outcome):
    """One session in the vault's focus-log format (System/focus-log-format)."""
    mins = max(1, round(seconds / 60))
    return (f"- {start:%H:%M} | {mins}m | {_clean(task) or 'focus'} | "
            f"{_clean(category).lower() or 'uncategorised'} | "
            f"{_clean(outcome).lower() or 'done'}")


def focus_path(vault, start):
    return os.path.join(vault, "logs", "focus", f"{start:%Y-%m-%d}.md")


def write_focus(vault, start, seconds, task, category, outcome):
    """Append one session to that day's focus log; returns (path, line)."""
    path = focus_path(vault, start)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    line = focus_line(start, seconds, task, category, outcome)
    lead = ""
    if os.path.exists(path) and os.path.getsize(path):
        with open(path, "rb") as fh:
            fh.seek(-1, 2)
            if fh.read(1) != b"\n":
                lead = "\n"
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(lead + line + "\n")
    return path, line


def rewrite_focus(path, old, new):
    """Swap the session's line for its corrected one (the last match wins)."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        lines = []
    for i in range(len(lines) - 1, -1, -1):
        if lines[i] == old:
            lines[i] = new
            break
    else:
        lines.append(new)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")


def guess_category(task, tag=None):
    """#tag, else what this task was filed under last time, else the last one."""
    if tag:
        return tag
    state = load_state()
    known = state.get("categories")
    if isinstance(known, dict) and task and task.lower() in known:
        return str(known[task.lower()])
    return str(state.get("last_category") or DEFAULT_CATEGORY)


def remember_category(task, category):
    state = load_state()
    known = state.get("categories")
    known = known if isinstance(known, dict) else {}
    if task:
        known[task.lower()] = category
        if len(known) > 200:                # keep state.json small
            known = dict(list(known.items())[-200:])
    save_state(last_category=category, categories=known)


def load_state():
    # utf-8-sig, not utf-8: a file written by another tool may carry a byte-order
    # mark, and json.load reads that as a syntax error and loses the settings.
    try:
        with open(STATE_FILE, encoding="utf-8-sig") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return {}
    # valid JSON is not always an object: a hand-edited "[]" used to crash
    # him on launch, so anything but a dict counts as no settings at all
    return state if isinstance(state, dict) else {}


def save_state(**kw):
    state = load_state()
    state.update(kw)
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
    except OSError:
        pass                        # a widget should never die over its own prefs


# ------------------------------------------------------------------ alarm

# Every number here is measured off a recording of the video this is modelled
# on, by filtering the audio at one frequency at a time:
#
#   partial      1      2      3      4      5      6      7
#   measured  1.000  0.008  0.334  0.006  0.207  0.002  0.150
#   a square  1.000  0.000  0.333  0.000  0.200  0.000  0.143
#
# which is a square wave at 880 Hz and not a near miss -- the odd partials
# land within two per cent of 1/k and the even ones are at half a per cent.
# The envelope peaks about 7 ms in and decays from there, down to a tenth of
# its peak by 90 ms. The gap is 500 ms, measured across six beeps: 490, 495,
# 503, 500, 502.
#
# Worth writing down because two earlier guesses went the other way. A plain
# sine was dismissed as sounding like a test tone, and short pips were pitched
# up at 1976 Hz on the reasoning that clock buzzers are high. Both were wrong
# in the same direction, and a single measurement settled what an argument
# about timbre could not.
#
# winsound.Beep is a bare square wave with no envelope: it clicks at both ends
# and cannot make noise at all. Everything below is synthesised into a WAV in
# memory and handed to PlaySound, which costs nothing extra and lets the beep
# have a shaped edge instead of a click at each end.
RATE = 22050
BEEP_HZ = 880                  # A5, measured
BEEP_MS = 120                  # it is down to a tenth of its peak by 90 ms
BEEP_PEAK = 0.55               # after normalising; a raw square sum overflows
BEEP_PERIOD_MS = 500


def _wav(samples):
    """Pack floats in -1..1 into a mono 16-bit WAV, in memory."""
    import io
    import struct
    import wave
    clipped = [max(-1.0, min(1.0, v)) for v in samples]
    frames = struct.pack(f"<{len(clipped)}h",
                         *(int(v * 32000) for v in clipped))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(frames)
    return buf.getvalue()


def _beep_samples():
    """One square-wave beep, built to the measurements above.

    The square is summed from its own odd harmonics rather than taken as
    sign(sin). Both are square waves, but the naive one puts every partial
    above 11 kHz back into the audible range folded around Nyquist, which adds
    a gritty inharmonic edge that the recording does not have. Summing stops
    at the last partial that fits.

    The decay constant is not a taste: 3.2 across the note puts it at a tenth
    of peak at 90 ms, which is where the recording has it.
    """
    n = int(RATE * BEEP_MS / 1000)
    attack = int(RATE * 0.007)                  # measured, and it stops a click
    partials = [k for k in range(1, 12, 2) if BEEP_HZ * k < RATE / 2]
    out = []
    for i in range(n):
        t = i / RATE
        env = (i / attack) if i < attack else math.exp(-3.2 * (i - attack) /
                                                       (n - attack))
        out.append(env * sum(math.sin(2 * math.pi * BEEP_HZ * k * t) / k
                             for k in partials))
    loud = max(abs(v) for v in out) or 1.0
    return [v * BEEP_PEAK / loud for v in out]


def _beep_wav():
    """One beep on its own. Nothing plays this; the checks measure it."""
    return _wav(_beep_samples())


# SecondBrain build: the finish sound is a choice, kept in state.json and set
# from the tray menu. "beep" is upstream's measured alarm; the others are soft
# and resolve on a major chord, so the end of a block sounds like a job done
# rather than an alarm going off.
SOUNDS = ("chime", "bowl", "kalimba", "beep", "off")
DEFAULT_SOUND = "chime"
SOFT_PEAK = 0.42                # the soft sounds at 100% volume
VOLUMES = (100, 75, 50, 35, 25, 15, 10, 5, 2)   # percent, from the tray menu
DEFAULT_VOLUME = 25


def _tone(out, at_s, hz, amp, decay_s, partials=((1, 1.0),), attack_s=0.012):
    """Add one struck note into out: a quick swell, then a long fade.

    partials are (multiple of hz, level) pairs; higher ones fade faster, the
    way a real bar or bell loses its brightness before its body.
    """
    start = int(at_s * RATE)
    attack = max(1, int(attack_s * RATE))
    for k, lvl in partials:
        f = hz * k
        if f >= RATE / 2:
            continue
        tau = decay_s / (1 + 0.6 * (k - 1))
        w = 2 * math.pi * f / RATE
        for i in range(len(out) - start):
            env = (i / attack) if i < attack else math.exp(-(i - attack) / (tau * RATE))
            if env < 1e-4 and i > attack:
                break
            out[start + i] += amp * lvl * env * math.sin(w * i)


def _finish_samples(kind, volume=100):
    """The finish sound, exactly SHOWER_MS long, faded to silence at the end."""
    gain = max(0, min(100, volume)) / 100
    n = int(RATE * SHOWER_MS / 1000)
    out = [0.0] * n
    if kind == "chime":
        # a rising G-C-E-G, then the C major chord rings out underneath
        warm = ((1, 1.0), (2, 0.22), (3, 0.06))
        for i, hz in enumerate((392.0, 523.25, 659.26, 783.99)):
            _tone(out, 0.16 * i, hz, 0.8 - 0.1 * i, 1.1, warm)
        for hz in (261.63, 392.0, 523.25):
            _tone(out, 0.62, hz, 0.22, 1.4, ((1, 1.0), (2, 0.1)), attack_s=0.08)
    elif kind == "bowl":
        # a singing bowl: low, slightly inharmonic partials, a slow shimmer
        # from two near-identical tones beating against each other
        bowl = ((1, 1.0), (2.71, 0.35), (5.12, 0.12))
        _tone(out, 0.0, 220.0, 0.7, 2.2, bowl, attack_s=0.02)
        _tone(out, 0.0, 221.6, 0.45, 2.2, ((1, 1.0),), attack_s=0.02)
        _tone(out, 0.0, 330.0, 0.18, 1.6, ((1, 1.0),), attack_s=0.15)
    elif kind == "kalimba":
        # two soft plucks up a fifth, then home an octave above: done, done, done
        pluck = ((1, 1.0), (4.0, 0.08))
        for at, hz, amp in ((0.0, 523.25, 0.75), (0.22, 783.99, 0.7),
                            (0.5, 1046.5, 0.65)):
            _tone(out, at, hz, amp, 0.55, pluck, attack_s=0.004)
        _tone(out, 0.5, 523.25, 0.25, 1.2, ((1, 1.0),), attack_s=0.03)
    elif kind == "beep":
        beep = _beep_samples()
        period = int(RATE * BEEP_PERIOD_MS / 1000)
        for at in range(0, n, period):
            out[at:at + len(beep)] = beep[:n - at]
        return [v * gain for v in out]
    else:
        return out                      # "off": silence, same length
    tail = int(RATE * 0.35)             # never stop on a jump, or it clicks
    for i in range(tail):
        out[n - tail + i] *= 0.5 * (1 + math.cos(math.pi * i / tail))
    loud = max(abs(v) for v in out) or 1.0
    return [v * SOFT_PEAK * gain / loud for v in out]


def current_sound():
    name = load_state().get("sound")
    return name if name in SOUNDS else DEFAULT_SOUND


def current_volume():
    vol = load_state().get("volume")
    return vol if vol in VOLUMES else DEFAULT_VOLUME


def _alarm_name():
    return f"alarm-{current_sound()}-{current_volume()}"


def _alarm_wav():
    return _wav(_finish_samples(current_sound(), current_volume()))


def _upstream_alarm_wav():
    """The whole alarm as a single waveform, exactly as long as the rain.

    This used to be one PlaySound per beep, fired from a thread that aimed at
    a fixed schedule rather than sleeping for the gap. The schedule was the
    easy part. What it could not fix was Windows: the audio device is opened
    on the first play, and until it is open a beep is heard noticeably after
    it was asked for, which put the first one -- the one you are listening
    for -- late and the next one or two unevenly behind it.

    One buffer has no first play but its own. The gaps are samples rather than
    sleeps, so the spacing is exact by construction, and the alarm cannot
    outlast or fall short of the animation because both are SHOWER_MS long.
    """
    beep = _beep_samples()
    period = int(RATE * BEEP_PERIOD_MS / 1000)
    out = [0.0] * int(RATE * SHOWER_MS / 1000)
    for at in range(0, len(out), period):
        out[at:at + len(beep)] = beep[:len(out) - at]
    return _wav(out)


def _hush_wav():
    """A few milliseconds of nothing, played to open the audio device."""
    return _wav([0.0] * int(RATE * 0.04))


_SOUNDS = {}
_SOUND_DIR = None
_SOUND_ERROR = None            # the tests read this; failures used to vanish
SOUND_PREFIX = "pomotoro-sounds-"


def _sound_file(name, make):
    """Render a sound once to a temp file and remember where it went.

    It has to be a file, not a buffer: winsound flatly refuses
    SND_MEMORY | SND_ASYNC, and playing from memory synchronously blocks for
    about 270 ms per sound, which would trample the half-second schedule.

    The file goes in a directory private to this process rather than under a
    predictable name in the shared temp folder, so nothing else can swap the
    sound out from under PlaySound. It deliberately outlives every beep:
    PlaySound re-reads the file asynchronously on each one. It is removed at
    exit; a run that never reaches exit is swept up by the next launch.
    """
    global _SOUND_DIR
    if name not in _SOUNDS:
        import atexit
        import shutil
        import tempfile
        if _SOUND_DIR is None:
            _SOUND_DIR = tempfile.mkdtemp(prefix=SOUND_PREFIX)
            atexit.register(shutil.rmtree, _SOUND_DIR, True)  # ignore_errors
        path = os.path.join(_SOUND_DIR, f"{name}.wav")
        with open(path, "wb") as fh:
            fh.write(make())
        _SOUNDS[name] = path
    return _SOUNDS[name]


def _play(name, make):
    """Play a cached sound without blocking."""
    global _SOUND_ERROR
    try:
        import winsound
        winsound.PlaySound(_sound_file(name, make),
                           winsound.SND_FILENAME | winsound.SND_ASYNC
                           | winsound.SND_NODEFAULT)
        _SOUND_ERROR = None
    except Exception as exc:
        _SOUND_ERROR = exc


def sweep_stale_sounds():
    """Delete sound folders left by runs that never reached their atexit.

    Shutting Windows down or ending him in Task Manager skips the clean-up in
    _sound_file, and each such run used to leave a folder in %TEMP%. Only the
    copy holding the single-instance lock calls this, so none of these folders
    belongs to a live copy.
    """
    import glob
    import shutil
    import tempfile
    pattern = os.path.join(glob.escape(tempfile.gettempdir()), SOUND_PREFIX + "*")
    for path in glob.glob(pattern):
        shutil.rmtree(path, ignore_errors=True)


def play_alarm():
    if current_sound() == "off":
        return
    _play(_alarm_name(), _alarm_wav)


def set_sound(name):
    """Choose the finish sound; plays it once so you hear what you picked."""
    if name not in SOUNDS:
        return
    save_state(sound=name)
    stop_alarm()
    if name != "off":
        _play(_alarm_name(), _alarm_wav)


def set_volume(percent):
    """Choose the finish volume; plays the sound once at the new level."""
    if percent not in VOLUMES:
        return
    save_state(volume=percent)
    stop_alarm()
    if current_sound() != "off":
        _play(_alarm_name(), _alarm_wav)


def stop_alarm():
    """Cut the alarm off where it is, for a shower ended early by a click."""
    try:
        import winsound
        winsound.PlaySound(None, winsound.SND_PURGE)
    except Exception:
        pass                        # nothing was playing, or nothing can


def warm_sound():
    """Render the alarm and open the audio device before either is wanted.

    Building the buffer takes tens of milliseconds and the first play of a
    run takes more again, as Windows opens the device. Both used to be paid
    at the finish, in the gap between the clock reading zero and the first
    beep being heard. They are paid when the timer starts instead: a few
    milliseconds of silence opens the device exactly as a beep would.
    """
    global _SOUND_ERROR
    try:
        if current_sound() != "off":
            _sound_file(_alarm_name(), _alarm_wav)
        _play("hush", _hush_wav)
    except Exception as exc:
        _SOUND_ERROR = exc


# ----------------------------------------------------------------- windows


def work_area():
    """The desktop minus the taskbar, so he never hides under it."""
    class R(ctypes.Structure):
        _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long),
                    ("r", ctypes.c_long), ("b", ctypes.c_long)]
    r = R()
    try:
        ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0)
        if r.r > r.l and r.b > r.t:
            return r.l, r.t, r.r, r.b
    except Exception:
        return None
    return None


SUMMON_EVENT = "PomodoroTotoro.summon"


def summon_running_copy():
    """Tell the copy that is already open to come to the front."""
    try:
        k = ctypes.windll.kernel32
        h = k.OpenEventW(0x0002, False, SUMMON_EVENT)   # EVENT_MODIFY_STATE
        if not h:
            return False
        k.SetEvent(h)
        k.CloseHandle(h)
        return True
    except Exception:
        return False


def already_running():
    """True if another copy has the widget open.

    If you put a shortcut in your Startup folder -- which you do yourself; he
    creates nothing -- then double-clicking a desktop shortcut later would
    otherwise leave two of him stacked in the corner, fighting over the same
    settings file.
    """
    try:
        # use_last_error=True is the whole point: without it ctypes never
        # captures the thread's error code, get_last_error() is always 0, and
        # the duplicate check silently reports "no other copy is running".
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        mutex = k32.CreateMutexW(None, False, "PomodoroTotoro.single")
        if not mutex:
            return False
        global _INSTANCE_LOCK
        _INSTANCE_LOCK = mutex              # hold it for the life of the process
        return ctypes.get_last_error() == 183        # ERROR_ALREADY_EXISTS
    except Exception:
        return False


_INSTANCE_LOCK = None


def sharpen_on_scaled_displays():
    """Handle DPI ourselves, then grow the sprite to match the display.

    Without this a display above 100% scaling stretches the window through a
    blur filter, which is the one thing pixel art must never get. Whole numbers
    only -- a fractional zoom would smear the grid.
    """
    global SCALE
    try:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
        SCALE = BASE_SCALE * max(1, round(ctypes.windll.user32.GetDpiForSystem() / 96))
    except Exception:
        pass


def write_icon(path, size=128, fatten=1.3, margin=3):
    """Write Totoro to an .ico -- a PNG in an .ico wrapper, stdlib only.

    Cropped to the pixels he actually occupies, then scaled to fill the square.
    He is tall and narrow, so drawn to proportion he came out smaller and
    thinner than the other taskbar icons; `fatten` stretches him sideways so he
    sits at the same weight as his neighbours. Nearest-neighbour sampling, so
    the pixels stay square.
    """
    import struct
    import zlib
    grid = build_sprite()
    cols = [x for x in range(GRID_W)
            if any(grid[y][x] != "." for y in range(GRID_H))]
    rows = [y for y in range(GRID_H) if any(c != "." for c in grid[y])]
    x0, x1, y0, y1 = cols[0], cols[-1], rows[0], rows[-1]
    gw, gh = x1 - x0 + 1, y1 - y0 + 1

    avail = size - margin * 2
    sy = avail / gh                     # height fills the icon
    sx = min(avail / gw, sy * fatten)   # width follows, up to the fatten limit
    ox, oy = (size - gw * sx) / 2, (size - gh * sy) / 2

    px = [[(0, 0, 0, 0)] * size for _ in range(size)]
    for iy in range(size):
        gy = int((iy - oy) / sy)
        if not 0 <= gy < gh:
            continue
        for ix in range(size):
            gx = int((ix - ox) / sx)
            if not 0 <= gx < gw:
                continue
            chi = grid[y0 + gy][x0 + gx]
            if chi == ".":
                continue
            r, g, b = (int(PALETTE[chi][i:i + 2], 16) for i in (1, 3, 5))
            px[iy][ix] = (r, g, b, 255)
    raw = b"".join(b"\x00" + bytes(v for p in row for v in p) for row in px)

    def chunk(tag, data):
        c = tag + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c))

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 9))
           + chunk(b"IEND", b""))
    head = struct.pack("<HHH", 0, 1, 1) + struct.pack(
        "<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(png), 22)
    with open(path, "wb") as fh:
        fh.write(head + png)
    return path


# ------------------------------------------------------------------ widget

IDLE, RUNNING, PAUSED, DONE = "idle", "running", "paused", "done"


class Totoro:
    def __init__(self, root):
        self.root = root
        self.state = IDLE
        self.minutes_text = str(DEFAULT_MINUTES)
        self.task = ""
        self.editing = None          # no caret until a field is clicked into
        self.caret = True
        self.total = DEFAULT_MINUTES * 60
        self.left = float(self.total)
        self.ends_at = 0.0
        self.hits = {}                      # name -> (x0, y0, x1, y1)
        self.spent = 0.0                    # how much of the timer has gone
        self.dance_seq = 0                  # cancels an animation already in flight
        self.bits = []                      # rain, once the timer is up
        self.shake = (0.0, 0.0)             # how far off his mark he is now
        self.tick_id = None                 # the one pending tick, if any
        self.work_text = str(DEFAULT_MINUTES)   # the last focus length run
        self.work_task = ""
        self.pending = None                     # queued, not started
        self.loaded = None                      # what reset() put on screen
        self.session_kind = "work"              # what the running timer is
        self.vault = find_vault() if LOG_SESSIONS == "auto" else LOG_SESSIONS
        self.started_at = None                  # wall clock start of a focus block
        self.review = None                      # the open "how did it go" panel
        self.hidden = False                     # put away from the tray menu
        self.tray = None
        if TRAY:
            try:
                self.tray = Tray(os.path.join(HERE, "totoro.ico"))
                if not self.tray.ok:
                    self.tray = None
            except Exception:
                self.tray = None
        try:
            self.summon = ctypes.windll.kernel32.CreateEventW(
                None, False, False, SUMMON_EVENT)
        except Exception:
            self.summon = None
        self.caret_at = 0                   # where the cursor sits in the field
        self.field = {}                     # name -> (left edge, glyph size, len)
        self.pad = max(1, SCALE // 2)       # click slop; the tests read this too
        self.last_paint = None
        self.pinned = bool(load_state().get("pinned", False))

        # room for the weather: he rests at the bottom-right of the window
        # and the transparent padding is up and to the left of him, which is
        # where the rain falls and the only direction his shiver can carry
        # him. It was originally sized to hold him at full tantrum size.
        #
        # Ask the renderer how big he really gets rather than working it out
        # again from HEADROOM. The sprite is scaled to a whole number of
        # pixels per cell, so the two sums round differently and the window
        # comes out a few pixels too small -- which stays invisible for as
        # long as SCALE * HEADROOM lands on a whole number, and then does not.
        grown = max(SCALE, self.window_cell())      # pixels per cell, padded
        pad_w = GRID_W * (grown - SCALE)
        pad_h = GRID_H * (grown - SCALE)
        self.ox, self.oy = pad_w, pad_h
        w, h = GRID_W * SCALE + pad_w, GRID_H * SCALE + pad_h
        root.overrideredirect(True)
        root.configure(bg=KEY)
        try:
            root.attributes("-transparentcolor", KEY)
        except tk.TclError:
            pass

        area = work_area()
        m = MARGIN * (SCALE // BASE_SCALE or 1)
        right, bottom = (area[2], area[3]) if area else (
            root.winfo_screenwidth(), root.winfo_screenheight())
        root.geometry(f"{w}x{h}+{max(0, right - w - m)}+{max(0, bottom - h - m)}")

        self.canvas = tk.Canvas(root, width=w, height=h, bg=KEY,
                                highlightthickness=0, bd=0)
        self.canvas.pack()
        self.win_w, self.win_h = w, h
        self.normal = sprite_photo(build_sprite())
        self.body = self.canvas.create_image(self.ox, self.oy, image=self.normal,
                                             anchor="nw")

        self.cx = self.ox + DISC_CX * SCALE
        self.cy = self.oy + DISC_CY * SCALE
        self.R = DISC_R * SCALE
        # "him" is everything that has to travel with the sprite when he
        # shivers: the clock face, the slice and, through rect() and label(),
        # every panel and letter drawn on him. The sprite image itself is not
        # tagged, because rest_at() places it by absolute coordinates.
        self.disc = self.canvas.create_oval(0, 0, 1, 1, fill=DISC_DARK,
                                            outline=DISC_EDGE,
                                            width=max(1, SCALE // 3),
                                            tags="him")
        self.wedge = self.canvas.create_polygon(0, 0, 0, 0, 0, 0,
                                                fill=DISC_LIT, outline="",
                                                state="hidden", tags="him")
        self.offset = (0, 0)                # how far rest_at has shifted him
        self.place_disc()
        # every text size derives from the disc, so it all scales together
        self.big = max(2, round(1.5 * self.R / 29))
        self.small = max(1, round(self.big * 0.46))
        self.tiny = max(1, round(self.big * 0.34))

        # Left click only. Right-click used to close him, but it fired on the
        # press: quit() destroyed the window before the button came back up,
        # the release landed on whatever was underneath, and on the desktop
        # that opened the desktop's own context menu. The X on his flank
        # replaces it.
        self.canvas.bind("<Button-1>", self.click)
        root.bind("<Key>", self.key)
        self.apply_layer()
        self.blink()
        self.watch_summon()
        self.watch_tray()
        self.tick()

    # -- window layer -----------------------------------------------------

    def hwnd(self):
        h = self.root.winfo_id()
        try:
            return ctypes.windll.user32.GetParent(h) or h
        except Exception:
            return h

    def apply_layer(self, force_top=False):
        """Pinned rides above every window; otherwise he sinks to the desktop."""
        on_top = self.pinned or force_top
        try:
            self.root.attributes("-topmost", bool(on_top))
        except tk.TclError:
            return
        if not on_top:
            try:            # HWND_BOTTOM with NOMOVE | NOSIZE | NOACTIVATE
                ctypes.windll.user32.SetWindowPos(self.hwnd(), 1, 0, 0, 0, 0, 0x13)
            except Exception:
                pass

    def show_me(self):
        """Bring him to the front and leave him there, arrow up."""
        self.unhide()
        if not self.pinned:
            self.pinned = True
            save_state(pinned=True)
        self.apply_layer()
        try:
            self.root.lift()
        except tk.TclError:
            pass
        self.last_paint = None

    def unhide(self):
        if self.hidden:
            self.hidden = False
            try:
                self.root.deiconify()
                self.root.overrideredirect(True)
            except tk.TclError:
                pass

    def hide(self):
        if not self.hidden:
            self.hidden = True
            try:
                self.root.withdraw()
            except tk.TclError:
                pass

    def tray_command(self, cmd):
        if cmd == "show":
            if self.hidden or not self.pinned:
                self.show_me()
            else:
                self.hide()
        elif cmd == "pin":
            self.unhide()
            self.toggle_pin()
        elif cmd == "pause" and self.state in (RUNNING, PAUSED):
            if self.state == RUNNING:
                self.state, self.left = PAUSED, self.ends_at - time.monotonic()
            else:
                self.state = RUNNING
                self.ends_at = time.monotonic() + self.left
        elif cmd == "stop" and self.state in (RUNNING, PAUSED):
            self.unhide()
            self.reset_to_standard()
        elif cmd == "log":
            self.open_focus_log()
        elif cmd.startswith("sound:"):
            set_sound(cmd.split(":", 1)[1])
        elif cmd.startswith("volume:"):
            set_volume(int(cmd.split(":", 1)[1]))
        elif cmd == "quit":
            if self.state == DONE:
                self.reset()
            self.quit()
            return
        self.last_paint = None

    def open_focus_log(self):
        """Today's focus log in Obsidian, or in the default editor if that fails."""
        day = dt.date.today()
        rel = f"logs/focus/{day:%Y-%m-%d}"
        try:
            from urllib.parse import quote
            os.startfile(f"obsidian://open?vault={quote(VAULT_NAME)}&file={quote(rel)}")
        except Exception:
            if self.vault:
                try:
                    os.startfile(os.path.join(self.vault, *rel.split("/")) + ".md")
                except Exception:
                    pass

    def watch_tray(self):
        """Drain the tray's menu picks and keep its menu and tooltip current."""
        if not self.tray:
            return
        try:
            while True:
                self.tray_command(self.tray.commands.get_nowait())
        except queue.Empty:
            pass
        except tk.TclError:
            return                              # he has been closed
        lab = self.tray.labels
        lab["show"] = ("Show Totoro" if self.hidden or not self.pinned
                       else "Hide Totoro")
        lab["pin"] = self.pinned
        lab["sound"] = current_sound()
        lab["volume"] = current_volume()
        lab["pause"] = {RUNNING: "Pause", PAUSED: "Resume"}.get(self.state)
        lab["stop"] = "Stop and log" if self.state in (RUNNING, PAUSED) else None
        if self.state in (RUNNING, PAUSED):
            what = (self.task or "focus") if self.session_kind == "work" else "break"
            tip = f"Pomotoro: {fmt_clock(self.left)} left, {what}"
            if self.state == PAUSED:
                tip += " (paused)"
        else:
            tip = "Pomotoro"
        self.tray.set_tip(tip)
        try:
            self.root.after(250, self.watch_tray)
        except tk.TclError:
            pass

    def watch_summon(self):
        """Opening the shortcut again signals this; come out of hiding."""
        try:
            if self.summon and ctypes.windll.kernel32.WaitForSingleObject(
                    self.summon, 0) == 0:
                self.show_me()
        except Exception:
            pass
        self.root.after(350, self.watch_summon)

    def queue_next(self):
        """Load the other half of the pomodoro, ready but not started.

        A focus block is followed by a break a fifth of its length -- 50 gives
        10, 25 gives 5 -- and after a break the focus length comes back.

        This reads what actually just ran rather than flipping a toggle. An
        earlier version alternated blindly, so ignoring an offered break and
        starting another focus block left the toggle inverted: you were handed
        the old focus length back instead of the break you had earned.
        """
        if self.session_kind == "break":
            self.pending = (self.work_text, self.work_task, "work")
        else:
            self.work_text = self.minutes_text
            self.work_task = self.task
            mins = max(1, min(30, round(self.total / 60 / 5)))
            self.pending = (str(mins), "break", "break")

    def toggle_pin(self):
        self.pinned = not self.pinned
        save_state(pinned=self.pinned)
        self.apply_layer()
        self.last_paint = None

    # -- drawing ----------------------------------------------------------

    def fit(self, text, y, px):
        """Shrink px until the line fits the circle at that height.

        A round face has less room the further you get from the middle, so a
        long task name would otherwise poke out through the sides.
        """
        return fit_px(text, self.R, y + F.H * px / 2 - self.cy, px)

    def draw_wedge(self, spent):
        """Fill in the elapsed slice, drawn as a polygon.

        Tk paints a pieslice thinner than about a degree as a completely filled
        circle, so the arc this replaces had to stay hidden for the first ten
        seconds of a fifty minute timer -- exactly when you look at it to check
        it started. A polygon has no such floor: it is right from second one.
        """
        self.spent = min(1.0, max(0.0, spent))
        if self.spent <= 0.0:
            self.canvas.itemconfigure(self.wedge, state="hidden")
            return
        cx, cy = self.cx, self.cy
        sweep = 360.0 * self.spent
        steps = max(2, int(sweep / 3) + 1)      # smooth enough at any size
        pts = [cx, cy]
        for i in range(steps + 1):
            a = math.radians(sweep * i / steps)  # clockwise from twelve o'clock
            pts += [cx + self.R * math.sin(a), cy - self.R * math.cos(a)]
        self.canvas.coords(self.wedge, *pts)
        self.canvas.itemconfigure(self.wedge, state="normal")

    def caret_bar(self, x0, y, px, index):
        """A thin rule between two characters, rather than a whole glyph slot."""
        x = x0 + index * (F.W + F.GAP) * px - px * 0.5
        self.rect(x, y, x + max(2, round(px * 0.6)), y + F.H * px, CREAM,
                  outline="")

    def caret_from_click(self, name, ev):
        """Which gap in the text the click landed nearest."""
        x0, px, n = self.field.get(name, (self.cx, 1, 0))
        adv = (F.W + F.GAP) * px
        return max(0, min(n, round((ev.x - x0) / adv)))

    def editing_text(self):
        return self.minutes_text if self.editing == "min" else self.task

    def set_editing_text(self, value):
        if self.editing == "min":
            self.minutes_text = value
        else:
            self.task = value

    def place_disc(self):
        """Put the clock face where the body currently is, wobble included."""
        self.canvas.coords(self.disc, self.cx - self.R, self.cy - self.R,
                           self.cx + self.R, self.cy + self.R)
        self.draw_wedge(self.spent)          # the slice follows him

    def rect(self, x0, y0, x1, y1, fill, **kw):
        """Every panel rectangle goes through here, so one tag clears them."""
        return self.canvas.create_rectangle(x0, y0, x1, y1,
                                            fill=fill, tags=("ui", "him"), **kw)

    def label(self, text, y, px, fill, cx=None, hit=None, bold=False):
        """Draw one line of bitmap text centred on cx; return its box."""
        text = str(text)
        w = F.text_width(text, px)
        x0 = (self.cx if cx is None else cx) - w / 2
        for rx, ry, rw, rh in F.runs(text, px, bold):
            self.rect(x0 + rx, y + ry, x0 + rx + rw, y + ry + rh, fill, outline="")
        box = (x0, y, x0 + w, y + F.H * px)
        if hit:
            self.hits[hit] = box
        return box

    def dotted(self, y, half_w, px, fill):
        """The dashed rule under the task line, as in the video."""
        x = self.cx - half_w
        while x < self.cx + half_w:
            self.rect(x, y, x + px * 2, y + px, fill, outline="")
            x += px * 4

    def corner_button(self, name, y_sprite, glyph, lit):
        """One of the small square buttons clipped to his right side."""
        s = max(2, SCALE)
        gx, gy = self.ox + 37 * SCALE, self.oy + y_sprite * SCALE
        self.rect(gx - s * 2, gy - s * 2, gx + s * 2, gy + s * 2,
                  CREAM if lit else "#5a636e", outline=DISC_EDGE,
                  width=max(1, SCALE // 4))
        px = max(1, s // 2)
        self.label(glyph, gy - F.H * px / 2, px, INK if lit else CREAM, cx=gx)
        self.hits[name] = (gx - s * 2, gy - s * 2, gx + s * 2, gy + s * 2)

    def exit_button(self):
        """A drawn cross on his left flank, level with the layer arrow.

        Drawn rather than lettered, for the same reason the reset arrow is.
        The font's X lights all seven rows of its cell while the arrow lights
        three, so setting both as glyphs at one size made the cross look twice
        the weight and crowd its square.

        It sits at column 8 rather than 7, the exact mirror of the arrow at 37.
        One sprite pixel further in reads as better seated on the body, which
        narrows towards his left edge here.
        """
        s = max(2, SCALE)
        gx, gy = self.ox + 8 * SCALE, self.oy + 38 * SCALE
        self.rect(gx - s * 2, gy - s * 2, gx + s * 2, gy + s * 2, CREAM,
                  outline=DISC_EDGE, width=max(1, SCALE // 4))
        r = s * 0.72                            # half the cross, corner to middle
        for dx in (r, -r):
            self.canvas.create_line(gx - dx, gy - r, gx + dx, gy + r,
                                    fill=DISC_EDGE, width=max(1, round(s / 2.5)),
                                    capstyle="round", tags=("ui", "him"))
        self.hits["exit"] = (gx - s * 2, gy - s * 2, gx + s * 2, gy + s * 2)

    def reset_button(self):
        """A looping arrow, drawn rather than lettered -- no glyph reads at 4px."""
        s = max(2, SCALE)
        gx, gy = self.ox + 37 * SCALE, self.oy + 47 * SCALE
        self.rect(gx - s * 2, gy - s * 2, gx + s * 2, gy + s * 2, "#5a636e",
                  outline=DISC_EDGE, width=max(1, SCALE // 4))
        r = s * 0.9
        self.canvas.create_arc(gx - r, gy - r, gx + r, gy + r,
                               start=20, extent=290, style="arc", outline=CREAM,
                               width=max(1, round(s / 2.5)), tags=("ui", "him"))
        t = s * 0.55
        self.canvas.create_polygon(gx + r, gy - t, gx + r + t, gy + t * 0.3,
                                   gx + r - t, gy + t * 0.3, fill=CREAM,
                                   outline="", tags=("ui", "him"))
        self.hits["reset"] = (gx - s * 2, gy - s * 2, gx + s * 2, gy + s * 2)

    def repaint(self):
        self.canvas.delete("ui")
        self.hits = {}
        R = self.R
        if self.state == IDLE:
            # laid out to match the avocado: number, MIN, task, rule, start
            y_num = self.cy - 0.70 * R
            box = self.label(self.minutes_text or " ", y_num, self.big, CREAM,
                             hit="min", bold=True)
            self.field["min"] = (box[0], self.big, len(self.minutes_text))
            if self.editing == "min" and self.caret:
                self.caret_bar(box[0], y_num, self.big, self.caret_at)
            self.label("MIN", self.cy - 0.26 * R, self.tiny, TAN)

            y_task = self.cy + 0.10 * R
            typed = self.task.lower()
            shown = typed or ("" if self.editing == "task" else "(task)")
            px = self.fit(shown or "(task)", y_task, self.small)
            box = self.label(shown or " ", y_task, px, TAN, hit="task")
            self.field["task"] = (box[0], px, len(typed))
            if self.editing == "task" and self.caret:
                self.caret_bar(box[0], y_task, px, self.caret_at)
            self.hits["task"] = (self.cx - 0.7 * R, self.cy + 0.04 * R,
                                 self.cx + 0.7 * R, self.cy + 0.26 * R)
            self.dotted(self.cy + 0.36 * R, 0.68 * R, max(1, self.small // 2), TAN)
            self.label("↵ START", self.cy + 0.52 * R, self.small, CREAM, hit="start")
            self.hits["start"] = (self.cx - 0.55 * R, self.cy + 0.48 * R,
                                  self.cx + 0.55 * R, self.cy + 0.68 * R)
        else:
            # DONE is drawn exactly as RUNNING, because that is what it is: a
            # timer with nothing left on it. left is zero by then, so the
            # digits read 00:00 over a face full of the spent colour.
            heading = (self.task or "focus").upper()[:14]
            self.label(heading, self.cy - 0.50 * R,
                       self.fit(heading, self.cy - 0.50 * R, self.small), TAN)
            # an hour or more reads H:MM:SS, two glyphs wider than MM:SS, so
            # shrink it to fit and keep it centred on the same line
            clock = fmt_clock(self.left)
            mid = self.cy - 0.16 * R + F.H * self.big / 2
            px = fit_px(clock, R, mid - self.cy, self.big)
            self.label(clock, mid - F.H * px / 2, px,
                       TAN if self.state == PAUSED else CREAM, bold=True)
            if self.state == PAUSED:
                self.label("PAUSED", self.cy + 0.44 * R, self.tiny, TAN)
        if self.state == DONE:
            # The face stays, the controls do not. Nothing is clickable while
            # it rains: a click anywhere clears the shower, so a button would
            # only be a smaller target for the thing the whole widget already
            # does. quit() refuses in this state for the same reason.
            return
        self.corner_button("pin", 38, "▲" if self.pinned else "▼", self.pinned)
        self.exit_button()              # level with the arrow, other flank
        if self.state in (RUNNING, PAUSED):
            self.reset_button()

    # -- interaction ------------------------------------------------------

    def hit(self, ev, name):
        b = self.hits.get(name)
        p = self.pad
        return bool(b) and b[0] - p <= ev.x <= b[2] + p and b[1] - p <= ev.y <= b[3] + p

    def click(self, ev):
        # Both flank buttons are tested before anything else, so neither can
        # also read as a tap on the belly behind them.
        if self.hit(ev, "exit"):
            self.quit()
            return
        if self.hit(ev, "pin"):
            self.toggle_pin()
            return
        if self.state == IDLE:
            if self.hit(ev, "start"):
                self.begin()
            elif self.hit(ev, "task"):
                self.focus_field("task", self.caret_from_click("task", ev))
            elif self.hit(ev, "min"):
                self.focus_field("min", self.caret_from_click("min", ev))
            return
        if self.state == DONE:
            self.reset()                # a click cuts the shower short
            return
        if self.hit(ev, "reset"):
            self.reset_to_standard()
            return
        # running or paused: no buttons, the belly itself is the control
        if (ev.x - self.cx) ** 2 + (ev.y - self.cy) ** 2 <= self.R ** 2:
            if self.state == RUNNING:
                self.state, self.left = PAUSED, self.ends_at - time.monotonic()
            else:
                self.state = RUNNING
                self.ends_at = time.monotonic() + self.left
            self.last_paint = None

    def quit(self, ev=None):
        """The X on his left flank puts him away.

        He has no frame, no taskbar button and no close box, so without this
        the only way out was Task Manager. It closes him mid-timer too: the
        button is small and deliberate, and being unable to shut a running
        timer was the worse half of the trade.

        DONE is refused rather than merely undrawn. The alarm is playing and
        animation frames are queued against the window, and tearing it down
        underneath them raises from the callback. repaint() draws no button in
        that state, so this is a guard on a path nothing currently takes.
        """
        if self.state == DONE:
            return
        if self.state in (RUNNING, PAUSED):
            self.log_session("quit", ask=False)  # closing mid-block still counts
        if self.review:
            self.review.close()
        if self.tray:
            self.tray.stop()
            self.tray = None
        stop_alarm()
        self.root.destroy()

    def focus_field(self, which, at=None):
        self.editing = which
        text = self.minutes_text if which == "min" else self.task
        self.caret_at = len(text) if at is None else max(0, min(len(text), at))
        self.caret = True
        self.last_paint = None
        try:
            self.root.focus_force()
        except tk.TclError:
            pass

    def key(self, ev):
        if self.state == DONE:
            if ev.keysym == "Return":
                self.reset()
            return
        if self.state in (RUNNING, PAUSED):
            if ev.keysym == "Escape":
                self.reset_to_standard()
            return
        if ev.keysym == "Return":
            self.begin()
        elif ev.keysym == "Tab":
            self.focus_field("task" if self.editing == "min" else "min")
        elif ev.keysym == "Escape":
            self.editing = None
        elif self.editing:
            text = self.editing_text()
            self.caret_at = max(0, min(len(text), self.caret_at))
            if ev.keysym in ("Left", "Right", "Home", "End"):
                self.caret_at = {"Left": max(0, self.caret_at - 1),
                                 "Right": min(len(text), self.caret_at + 1),
                                 "Home": 0, "End": len(text)}[ev.keysym]
            elif ev.keysym == "BackSpace":
                if self.caret_at:
                    self.set_editing_text(text[:self.caret_at - 1]
                                          + text[self.caret_at:])
                    self.caret_at -= 1
            elif ev.keysym == "Delete":
                self.set_editing_text(text[:self.caret_at]
                                      + text[self.caret_at + 1:])
            elif ev.char and ev.char.isprintable():
                cap = 6 if self.editing == "min" else 14
                ok = (ev.char.isdigit() or ev.char == "."
                      if self.editing == "min" else True)
                if ok and len(text) < cap:
                    self.set_editing_text(text[:self.caret_at] + ev.char
                                          + text[self.caret_at:])
                    self.caret_at += 1
        self.last_paint = None

    # -- run --------------------------------------------------------------

    def begin(self):
        self.total = parse_duration(self.minutes_text)
        # it only counts as the queued break if it is still the queued break;
        # typing over it makes this a focus block like any other
        self.session_kind = "work"
        if self.loaded and (self.minutes_text, self.task) == self.loaded[:2]:
            self.session_kind = self.loaded[2]
        self.loaded = None
        self.editing = None
        self.left = float(self.total)
        self.ends_at = time.monotonic() + self.total
        self.started_at = dt.datetime.now() if self.session_kind == "work" else None
        self.state = RUNNING
        self.draw_wedge(0.0)
        warm_sound()                # so the first beep is not behind zero
        self.last_paint = None

    def reset_to_standard(self):
        """Abandon a running timer and go back to the default screen."""
        if self.state in (RUNNING, PAUSED):
            self.log_session("quit")         # stopped early: logged, then asked
        self.pending = None                  # throwing it away breaks the chain
        self.loaded = None
        self.session_kind = "work"
        self.reset()
        self.minutes_text = str(DEFAULT_MINUTES)
        self.task = ""
        self.last_paint = None

    def reset(self):
        self.dance_seq += 1                  # stop any animation in flight
        stop_alarm()
        self.bits = []
        self.canvas.delete("shower")
        self.canvas.itemconfigure(self.disc, fill=DISC_DARK, state="normal")
        self.canvas.itemconfigure(self.body, image=self.normal, state="normal")
        self.state = IDLE
        self.editing = None
        self.draw_wedge(0.0)
        if self.pending:                     # the next pomodoro, ready to go
            self.minutes_text, self.task, kind = self.pending
            self.loaded = (self.minutes_text, self.task, kind)
            self.pending = None
        self.rest_at(SCALE)                  # back on his mark, face and all
        self.place_disc()
        self.repaint()
        self.apply_layer()
        self.last_paint = None

    def finish(self):
        """Time is up. It starts raining on him rather than anything louder.

        The belly is left exactly as the last second of the timer left it: the
        face full of the spent colour, the digits reading zero. It used to be
        hidden outright so the tantrum had the screen to itself, but there is
        no tantrum now, and a finished timer that shows no time is a worse
        thing to walk back to than one that does.
        """
        self.state = DONE
        self.left = 0
        # The alarm goes first. Everything below it costs milliseconds --
        # save_state writes a file, apply_layer and lift are Win32 round
        # trips -- and every one of them used to land between the clock
        # reading zero and the first beep being heard.
        play_alarm()
        self.draw_wedge(1.0)
        self.show_me()                          # front and centre, and stays
        self.log_session("done")                # straight into logs/focus
        self.queue_next()
        self.dance_seq += 1
        self.shower(0, self.dance_seq)
        self.last_paint = None

    def focused_seconds(self):
        left = self.left
        if self.state == RUNNING:
            left = self.ends_at - time.monotonic()
        return max(0.0, self.total - max(0.0, left))     # pauses do not count

    def log_session(self, outcome, ask=True):
        """Write the focus block that just ended, then offer to correct it.

        The line is written straight away with a best guess for category and
        outcome, so nothing is lost if the panel is ignored; the panel only
        rewrites that one line if something was changed.
        """
        start, self.started_at = self.started_at, None
        if not self.vault or self.session_kind != "work" or start is None:
            return None
        seconds = self.focused_seconds()
        if outcome == "quit" and seconds < MIN_LOG_SECONDS:
            return None                         # a misfire, not a session
        task, tag = split_tag(self.task)
        category = guess_category(task, tag)
        try:
            path, line = write_focus(self.vault, start, seconds, task,
                                     category, outcome)
            remember_category(task, category)
        except OSError:
            return None                         # never die over a log line
        if ask:
            try:
                if self.review:
                    self.review.save()
                self.review = Review(self, path, line, start, seconds, task,
                                     category, outcome)
            except tk.TclError:
                self.review = None
        return line

    def rest_at(self, zoom, dx=0, dy=0):
        """Pin the sprite by its bottom-right corner, and move his face with it.

        Anchoring to that corner keeps his feet where they were and sends any
        offset up and left, into the padding rather than off the screen.

        The clock face and the lettering are canvas items of their own rather
        than part of the sprite image, so moving the image alone left them
        behind: he shivered out from under his own belly. They are shifted by
        the change in offset rather than to an absolute spot, because
        repaint() lays them out from cx/cy at moments this method does not
        control, and cx/cy therefore has to carry the offset too.
        """
        self.canvas.coords(self.body, self.win_w - GRID_W * zoom + dx,
                           self.win_h - GRID_H * zoom + dy)
        ddx, ddy = dx - self.offset[0], dy - self.offset[1]
        self.offset = (dx, dy)
        if ddx or ddy:
            self.cx += ddx
            self.cy += ddy
            self.canvas.move("him", ddx, ddy)

    @staticmethod
    def window_cell():
        """Pixels per cell the window is sized for.

        The sprite scales to a whole number of pixels per cell, so anything
        that has to agree with the window's size has to round the same way the
        sprite does. Working it out separately as SCALE * HEADROOM is the trap
        in DESIGN.md: the two sums agree only while that product lands on a
        whole number, and where it does not the padding came out short by up
        to 24 pixels.
        """
        return max(1, round(SCALE * HEADROOM))

    # Rain, in three depths. The colours are the film's night palette, which
    # is very nearly the clock face's already: indigo and blue-black. Kazuo
    # Oga's brief from Miyazaki was "subdued but beautiful" and specifically
    # not raw primary colour, so none of these is far off the greys he is
    # already drawn in.
    RAIN_COLOURS = ("#3f5f6b", "#56808e", "#7aa3ab")    # far, middle, near

    def shiver(self, t):
        """How far off his mark he is now, in pixels. Never right or down.

        He rests in the bottom-right corner with his own edges on the
        window's, and all the spare room is up and to the left of him. Shaking
        him evenly about his mark therefore put half of every shiver outside
        the window, where it was clipped against an edge nobody can see. The
        range is shifted instead of narrowed, so the distance he travels is
        still the distance measured off the reference -- he just travels it on
        the side where there is room.

        It damps to nothing over the tail, which lands him back exactly on his
        mark rather than stopping wherever the last offset happened to be.
        """
        calm = min(1.0, (1.0 - t) / SHAKE_SETTLE)
        return (round((self.shake[0] - SHAKE_X) * SCALE * calm),
                round((self.shake[1] - SHAKE_Y) * SCALE * calm))

    def shower(self, step, seq=None):
        """It rains on him, and he shivers in it until it passes.

        He stays exactly the size he is, and his belly keeps the clock face it
        had a moment ago, now reading zero. The finish used to swell him by a
        third and burst him, which is what the window's spare room was for;
        the room is still there and the rain falls through it.
        """
        if seq is not None and seq != self.dance_seq:
            return
        if step == 0:
            # seeded, so it is raining on the first frame rather than opening
            # on a clear sky with a sheet of drops arriving together
            self.bits = [self.new_streak(seeded=True)
                         for _ in range(SHOWER_RAIN)]
            self.shake = (0.0, 0.0)

        self.canvas.delete("shower")
        t = step * SHOWER_STEP_MS / SHOWER_MS
        if t >= 1.0:
            self.reset()
            return

        # A new offset every few frames, not every frame. Measured off the
        # reference, it holds one for three or four frames and then jumps;
        # resampling every frame reads as a buzz instead of a shiver.
        if step % SHAKE_HOLD == 0:
            self.shake = (random.uniform(-SHAKE_X, SHAKE_X),
                          random.uniform(-SHAKE_Y, SHAKE_Y))
        self.rest_at(SCALE, *self.shiver(t))

        # the rain thins out over the same tail the shiver damps over, so
        # the weather and his shivering stop together rather than one of them
        # carrying on alone after the other has finished
        wet = min(1.0, (1.0 - t) / SHAKE_SETTLE)
        self.rain(wet)
        self.root.after(SHOWER_STEP_MS, self.shower, step + 1, seq)

    def new_streak(self, seeded=False):
        """One streak of rain, in one of three depths.

        Far rain is dim, short, thin and slow; near rain is none of those.
        That difference is the whole illusion -- one colour at one speed looks
        like falling dashes rather than weather.
        """
        lane = random.randrange(3)
        return {
            "lane": lane,
            "x": random.uniform(0, self.win_w + 4 * SCALE),
            "y": (random.uniform(0, self.win_h) if seeded
                  else -random.uniform(0, 6) * SCALE),
            "len": (2.2 + 1.7 * lane) * SCALE,
            "vy": (3.2 + 2.3 * lane) * SCALE,
            "vx": -(0.5 + 0.25 * lane) * SCALE,         # a little wind
        }

    def rain(self, wet):
        """Fall, slanting, and wrap back to the top on landing.

        The wrap is what makes it rain. At these speeds a fixed set of drops
        has crossed the window in under a fifth of a second, which is a spray.
        """
        for i, st in enumerate(self.bits):
            st["x"] += st["vx"]
            st["y"] += st["vy"]
            if st["y"] - st["len"] > self.win_h or st["x"] + st["len"] < 0:
                self.bits[i] = st = self.new_streak()
            ln = st["len"] * wet
            if ln < 1.0:
                continue
            # the streak lies along its own path, so its slant and the slant
            # of its fall agree instead of fighting
            self.canvas.create_line(st["x"] - st["vx"] / st["vy"] * ln,
                                    st["y"] - ln, st["x"], st["y"],
                                    fill=self.RAIN_COLOURS[st["lane"]],
                                    width=max(1, round(SCALE *
                                                       (0.16 + 0.08 * st["lane"]))),
                                    tags=("shower", "shower-near" if st["lane"] == 2
                                          else "shower-far"))
        # the two far depths go behind him, the near one stays in front, which
        # is what puts him inside the weather rather than in a photograph of
        # it. Everything drawn this frame starts above him, so only the far
        # rain has to move; the clock face and the digits are his own items
        # and are left where they are.
        self.canvas.tag_lower("shower-far", self.body)

    def blink(self):
        if self.state == IDLE and self.editing:
            self.caret = not self.caret
            self.last_paint = None
        self.root.after(700, self.blink)

    def tick(self):
        if self.state == RUNNING:
            self.left = self.ends_at - time.monotonic()
            if self.left <= 0:
                self.finish()
        if self.state in (RUNNING, PAUSED) and self.total:
            self.draw_wedge(1.0 - max(0.0, self.left) / self.total)
        stamp = (self.state, self.minutes_text, self.task, self.editing, self.caret,
                 int(max(0, self.left)), self.pinned)
        if stamp != self.last_paint:
            self.last_paint = stamp
            self.repaint()
        # The tick drives the slice as well as the digits, so while a timer
        # is counting it runs at TICK_MS rather than at the once a second the
        # digits would need. It is the only state where anything it draws
        # moves, so it is the only state that pays for the rate.
        # Even so the finish would be up to a tick late, and the beep is the
        # part you notice: when the end is less than one tick away, the next
        # tick is aimed at the end instead of at the usual interval.
        gap = TICK_MS if self.state == RUNNING else TICK_REST_MS
        if self.state == RUNNING and 0 < self.left < TICK_MS / 1000:
            gap = max(1, round(self.left * 1000))
        # Exactly one tick is ever pending. Scheduling without cancelling was
        # survivable at 200 ms and is not at 33 ms: every direct call to
        # tick() -- which is how the tests step the clock -- started a second
        # self-renewing chain, and a few hundred of them between them starve
        # the event loop of everything else.
        if self.tick_id is not None:
            self.root.after_cancel(self.tick_id)    # a fired id cancels fine
        self.tick_id = self.root.after(gap, self.tick)


class Review:
    """A small panel beside him: what did that block go into, how did it go.

    Enter saves, Esc keeps what was already written. Ignored, it saves itself
    after REVIEW_TIMEOUT_MS so it never sits on the screen forever.
    """

    def __init__(self, owner, path, line, start, seconds, task, category, outcome):
        self.owner, self.path, self.line = owner, path, line
        self.start, self.seconds = start, seconds
        self.category, self.outcome = category, outcome
        font = ("Consolas", 10)
        bold = ("Consolas", 10, "bold")
        top = self.top = tk.Toplevel(owner.root)
        top.overrideredirect(True)
        top.configure(bg=DISC_EDGE)
        try:
            top.attributes("-topmost", True)
        except tk.TclError:
            pass
        box = tk.Frame(top, bg=DISC_DARK, padx=10, pady=8)
        box.pack(padx=2, pady=2)
        mins = max(1, round(seconds / 60))
        tk.Label(box, text=f"LOGGED {mins} MIN  {start:%H:%M}", font=bold,
                 bg=DISC_DARK, fg=CREAM).pack(anchor="w")
        self.task = tk.Entry(box, font=font, width=30, bg=INK, fg=CREAM,
                             insertbackground=CREAM, relief="flat")
        self.task.insert(0, task or "focus")
        self.task.pack(fill="x", pady=(6, 6), ipady=2)
        cats = list(FOCUS_CATEGORIES)
        if category not in cats:
            cats.append(category)
        self.cat_buttons = self.row(box, cats, "category", font)
        self.out_buttons = self.row(box, FOCUS_OUTCOMES, "outcome", font)
        tk.Label(box, text="enter save   esc keep", font=("Consolas", 8),
                 bg=DISC_DARK, fg=TAN).pack(anchor="e", pady=(4, 0))
        for w in (top, self.task):
            w.bind("<Return>", lambda e: self.save())
            w.bind("<KP_Enter>", lambda e: self.save())
            w.bind("<Escape>", lambda e: self.close())
        self.paint()
        self.place()
        self.timer = top.after(REVIEW_TIMEOUT_MS, self.save)
        try:
            top.focus_force()
            self.task.focus_set()
            self.task.select_range(0, "end")
        except tk.TclError:
            pass

    def row(self, parent, values, field, font):
        frame = tk.Frame(parent, bg=DISC_DARK)
        frame.pack(anchor="w", pady=2)
        buttons = {}
        for v in values:
            b = tk.Label(frame, text=v, font=font, padx=5, pady=1, cursor="hand2")
            b.pack(side="left", padx=(0, 3))
            b.bind("<Button-1>", lambda e, f=field, v=v: self.pick(f, v))
            buttons[v] = b
        return buttons

    def pick(self, field, value):
        setattr(self, field, value)
        self.paint()

    def paint(self):
        for chosen, buttons in ((self.category, self.cat_buttons),
                                (self.outcome, self.out_buttons)):
            for v, b in buttons.items():
                on = v == chosen
                b.configure(bg=CREAM if on else INK, fg=INK if on else TAN)

    def place(self):
        """Just above him, right edges lined up; beside him if that is off screen."""
        top, root = self.top, self.owner.root
        top.update_idletasks()
        w, h = top.winfo_reqwidth(), top.winfo_reqheight()
        rx, ry = root.winfo_rootx(), root.winfo_rooty()
        x = rx + self.owner.win_w - w
        y = ry + self.owner.oy - h - 6
        if y < 0:
            x = rx + self.owner.ox - w - 6
            y = ry + self.owner.win_h - h
        top.geometry(f"+{max(0, x)}+{max(0, y)}")

    def save(self):
        if not self.top:
            return
        task = self.task.get()
        task, tag = split_tag(task)
        category = tag or self.category
        new = focus_line(self.start, self.seconds, task, category, self.outcome)
        try:
            if new != self.line:
                rewrite_focus(self.path, self.line, new)
                self.line = new
            remember_category(task, category)
        except OSError:
            pass
        self.close()

    def close(self):
        if not self.top:
            return
        top, self.top = self.top, None
        try:
            top.after_cancel(self.timer)
            top.destroy()
        except tk.TclError:
            pass
        if self.owner.review is self:
            self.owner.review = None


# ------------------------------------------------------------------- tray


class Tray:
    """An icon in the notification area ("Show hidden icons") with a menu.

    Win32 through ctypes, like everything else here: a hidden window on its
    own thread owns the icon and runs a message loop. Tk is not thread-safe,
    so the thread never touches the widget; it puts menu picks on a queue the
    widget drains on its own clock. `labels` is the other direction: the
    widget writes what the menu should say, the thread only reads it.
    """
    WM_TRAY = 0x8000 + 1            # WM_APP + 1
    WM_TIP = 0x8000 + 2
    IDS = ("show", "pause", "stop", "log", "pin", "quit")

    def __init__(self, icon_path, tip="Pomotoro"):
        self.icon_path, self.tip = icon_path, tip
        self.commands = queue.Queue()
        self.labels = {"show": "Hide Totoro", "pause": None, "stop": None,
                       "pin": False}
        self.hwnd = None
        self.ok = False
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self.run, name="tray", daemon=True)
        self.thread.start()
        self.ready.wait(3)

    def run(self):
        try:
            self._run()
        except Exception:
            self.ok = False
        finally:
            self.ready.set()

    def _run(self):
        from ctypes import wintypes as W
        u32, sh, k32 = ctypes.windll.user32, ctypes.windll.shell32, ctypes.windll.kernel32
        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
        u32.DefWindowProcW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
        u32.DefWindowProcW.restype = LRESULT
        u32.CreateWindowExW.restype = W.HWND
        u32.CreateWindowExW.argtypes = [W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD,
                                        ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, W.HWND, W.HMENU,
                                        W.HINSTANCE, W.LPVOID]
        u32.LoadImageW.restype = W.HANDLE
        u32.LoadImageW.argtypes = [W.HINSTANCE, W.LPCWSTR, W.UINT, ctypes.c_int,
                                   ctypes.c_int, W.UINT]
        u32.CreatePopupMenu.restype = W.HMENU
        u32.AppendMenuW.argtypes = [W.HMENU, W.UINT, ctypes.c_size_t, W.LPCWSTR]
        u32.CreatePopupMenu.argtypes = []
        u32.TrackPopupMenu.argtypes = [W.HMENU, W.UINT, ctypes.c_int, ctypes.c_int,
                                       ctypes.c_int, W.HWND, W.LPVOID]
        u32.PostMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
        u32.DestroyMenu.argtypes = [W.HMENU]
        u32.SetForegroundWindow.argtypes = [W.HWND]
        u32.DestroyWindow.argtypes = [W.HWND]
        k32.GetModuleHandleW.restype = W.HMODULE

        class GUID(ctypes.Structure):
            _fields_ = [("a", W.DWORD), ("b", W.WORD), ("c", W.WORD),
                        ("d", ctypes.c_ubyte * 8)]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [("cbSize", W.DWORD), ("hWnd", W.HWND), ("uID", W.UINT),
                        ("uFlags", W.UINT), ("uCallbackMessage", W.UINT),
                        ("hIcon", W.HICON), ("szTip", W.WCHAR * 128),
                        ("dwState", W.DWORD), ("dwStateMask", W.DWORD),
                        ("szInfo", W.WCHAR * 256), ("uVersion", W.UINT),
                        ("szInfoTitle", W.WCHAR * 64), ("dwInfoFlags", W.DWORD),
                        ("guidItem", GUID), ("hBalloonIcon", W.HICON)]

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [("style", W.UINT), ("lpfnWndProc", WNDPROC),
                        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                        ("hInstance", W.HINSTANCE), ("hIcon", W.HICON),
                        ("hCursor", W.HANDLE), ("hbrBackground", W.HBRUSH),
                        ("lpszMenuName", W.LPCWSTR), ("lpszClassName", W.LPCWSTR)]

        sh.Shell_NotifyIconW.argtypes = [W.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
        NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
        NIF_MESSAGE, NIF_ICON, NIF_TIP = 1, 2, 4
        MF_STRING, MF_SEPARATOR, MF_CHECKED, MF_GRAYED = 0, 0x800, 0x8, 0x1
        TPM_RETURNCMD, TPM_RIGHTBUTTON, TPM_NONOTIFY = 0x100, 0x2, 0x80
        WM_DESTROY, WM_CLOSE = 0x2, 0x10
        WM_LBUTTONUP, WM_RBUTTONUP, WM_CONTEXTMENU = 0x202, 0x205, 0x7B
        taskbar_created = u32.RegisterWindowMessageW("TaskbarCreated")
        hinst = k32.GetModuleHandleW(None)

        hicon = None
        if self.icon_path and os.path.exists(self.icon_path):
            hicon = u32.LoadImageW(None, self.icon_path, 1, 0, 0, 0x10 | 0x40)
        if not hicon:
            hicon = u32.LoadIconW(None, ctypes.c_void_p(32512))   # IDI_APPLICATION

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = self.WM_TRAY
        nid.hIcon = hicon
        nid.szTip = self.tip[:127]

        def menu():
            m = u32.CreatePopupMenu()
            lab = dict(self.labels)
            u32.AppendMenuW(m, MF_STRING, 1, lab["show"])
            u32.AppendMenuW(m, MF_STRING | (MF_CHECKED if lab["pin"] else 0), 5,
                            "Keep on top")
            u32.AppendMenuW(m, MF_SEPARATOR, 0, None)
            u32.AppendMenuW(m, MF_STRING | (0 if lab["pause"] else MF_GRAYED), 2,
                            lab["pause"] or "Pause")
            u32.AppendMenuW(m, MF_STRING | (0 if lab["stop"] else MF_GRAYED), 3,
                            lab["stop"] or "Stop and log")
            u32.AppendMenuW(m, MF_SEPARATOR, 0, None)
            u32.AppendMenuW(m, MF_STRING, 4, "Open today's focus log")
            sub = u32.CreatePopupMenu()
            for j, name in enumerate(SOUNDS):
                u32.AppendMenuW(sub, MF_STRING | (MF_CHECKED if lab.get("sound") == name else 0),
                                100 + j, name.capitalize())
            u32.AppendMenuW(m, 0x10, sub, "Finish sound")     # MF_POPUP
            vol = u32.CreatePopupMenu()
            for j, pct in enumerate(VOLUMES):
                u32.AppendMenuW(vol, MF_STRING | (MF_CHECKED if lab.get("volume") == pct else 0),
                                200 + j, f"{pct}%")
            u32.AppendMenuW(m, 0x10, vol, "Volume")
            u32.AppendMenuW(m, MF_SEPARATOR, 0, None)
            u32.AppendMenuW(m, MF_STRING, 6, "Quit")
            pt = W.POINT()
            u32.GetCursorPos(ctypes.byref(pt))
            u32.SetForegroundWindow(self.hwnd)     # or the menu never closes
            pick = u32.TrackPopupMenu(m, TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_NONOTIFY,
                                      pt.x, pt.y, 0, self.hwnd, None)
            u32.PostMessageW(self.hwnd, 0, 0, 0)
            u32.DestroyMenu(m)
            if 1 <= pick <= len(self.IDS):
                self.commands.put(self.IDS[pick - 1])
            elif 100 <= pick < 100 + len(SOUNDS):
                self.commands.put("sound:" + SOUNDS[pick - 100])
            elif 200 <= pick < 200 + len(VOLUMES):
                self.commands.put(f"volume:{VOLUMES[pick - 200]}")

        def proc(hwnd, msg, wparam, lparam):
            if msg == self.WM_TRAY:
                event = lparam & 0xFFFF
                if event == WM_LBUTTONUP:
                    self.commands.put("show")
                elif event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    menu()
                return 0
            if msg == self.WM_TIP:
                nid.szTip = self.tip[:127]
                sh.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
                return 0
            if msg == taskbar_created and taskbar_created:
                sh.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))   # explorer restarted
                return 0
            if msg == WM_CLOSE:
                u32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                sh.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                u32.PostQuitMessage(0)
                return 0
            return u32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._proc = WNDPROC(proc)                  # keep it alive
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._proc
        wc.hInstance = hinst
        wc.lpszClassName = f"PomotoroTray{os.getpid()}"
        u32.RegisterClassW(ctypes.byref(wc))
        self.hwnd = u32.CreateWindowExW(0, wc.lpszClassName, "Pomotoro tray", 0,
                                        0, 0, 0, 0, None, None, hinst, None)
        nid.hWnd = self.hwnd
        self.ok = bool(self.hwnd) and bool(sh.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))
        self.ready.set()
        msg = W.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))

    def set_tip(self, tip):
        if tip != self.tip and self.hwnd:
            self.tip = tip
            try:
                ctypes.windll.user32.PostMessageW(self.hwnd, self.WM_TIP, 0, 0)
            except Exception:
                pass

    def stop(self):
        if self.hwnd:
            try:
                ctypes.windll.user32.PostMessageW(self.hwnd, 0x10, 0, 0)  # WM_CLOSE
            except Exception:
                pass
            self.thread.join(2)
            self.hwnd = None


# -------------------------------------------------------------------- test


def selftest():
    import re
    import tempfile
    globals()["LOG_SESSIONS"] = None        # the checks must never touch a vault
    globals()["TRAY"] = False               # nor leave an icon in the tray

    assert fmt_clock(0) == "00:00"
    assert fmt_clock(3000) == "50:00"
    assert fmt_clock(-5) == "00:00", "a finished timer must not show negative time"
    assert fmt_clock(3661) == "1:01:01"

    assert parse_duration("25") == 25 * 60
    assert parse_duration("") == DEFAULT_MINUTES * 60
    assert parse_duration(".3") == 30, "one digit after the dot means tens of seconds"
    assert parse_duration("5.3") == 5 * 60 + 30
    assert parse_duration("5.45") == 5 * 60 + 45, "two digits are literal seconds"
    assert parse_duration("0.5") == 50
    assert parse_duration(".") == DEFAULT_MINUTES * 60
    assert parse_duration("9999") == 600 * 60, "absurd input is clamped, not crashed"
    assert parse_duration("abc") == DEFAULT_MINUTES * 60, "junk falls back to default"

    assert fmt_length(90) == "1 MIN 30 SEC"
    assert fmt_length(60) == "1 MIN"
    assert fmt_length(30) == "30 SEC"

    when = dt.datetime(2026, 9, 8, 15, 58)
    assert log_line(when, "write memo", 3000, "work") == (
        "- (pomodoro:: WORK) (duration:: 50m) (task:: write memo) "
        "(end:: 2026-09-08 15:58)")
    with tempfile.TemporaryDirectory() as d:
        p = append_log("first", 3000, "work", when, d)
        append_log("tea", 600, "break", when.replace(hour=17, minute=0), d)
        append_log("next day", 1500, "work", when.replace(day=9), d)
        body = open(p, encoding="utf-8").read()
        assert body.count("## 2026-09-08") == 1, "day header must not repeat"
        assert body.count("## 2026-09-09") == 1
        # the mode field is what lets a query tally focus without the breaks
        assert body.count("(pomodoro:: WORK)") == 2
        assert body.count("(pomodoro:: BREAK)") == 1
        # the SecondBrain focus log: LifeBot's own parser has to read it
        lifebot = re.compile(r"^-\s*(\d{1,2}):(\d{2})\s*\|\s*(\d+)\s*(?:m|min|mins)?"
                             r"\s*\|\s*(.*?)\s*\|\s*(.*?)\s*\|\s*(.*)$")
        start = dt.datetime(2026, 12, 15, 9, 5)
        line = focus_line(start, 1490, "HR | fix", "Deep", "done")
        assert line == "- 09:05 | 25m | HR / fix | deep | done", line
        assert lifebot.match(line).groups() == ("09", "05", "25", "HR / fix",
                                                "deep", "done")
        assert focus_line(start, 30, "", "", "") == (
            "- 09:05 | 1m | focus | uncategorised | done")
        assert split_tag("hr fix #Admin") == ("hr fix", "admin")
        assert split_tag("no tag") == ("no tag", None)
        os.makedirs(os.path.join(d, "v", ".obsidian"))
        os.makedirs(os.path.join(d, "v", "System", "pomotoro"))
        assert find_vault(os.path.join(d, "v", "System", "pomotoro")) == os.path.join(d, "v")
        vault = os.path.join(d, "v")
        fp = focus_path(vault, start)
        os.makedirs(os.path.dirname(fp))
        with open(fp, "w", encoding="utf-8") as fh:
            fh.write("- 08:00 | 25m | earlier | admin | done")   # no newline
        path, first = write_focus(vault, start, 1500, "a", "deep", "done")
        write_focus(vault, start, 600, "b", "admin", "quit")
        rewrite_focus(path, first, focus_line(start, 1500, "a", "deep", "partial"))
        rows = open(path, encoding="utf-8").read().splitlines()
        assert rows == ["- 08:00 | 25m | earlier | admin | done",
                        "- 09:05 | 25m | a | deep | partial",
                        "- 09:05 | 10m | b | admin | quit"], rows
        assert all(lifebot.match(r) for r in rows)
        head = open(write_icon(os.path.join(d, "g.ico")), "rb").read(30)
        assert head[:4] == bytes([0, 0, 1, 0]), "not an .ico container"
        assert bytes([0x89]) + b"PNG" in head, "icon payload must be a PNG"

    grid = build_sprite()
    assert len(grid) == GRID_H and len(grid[0]) == GRID_W
    assert set("".join(grid)) <= set(PALETTE), "sprite uses a colour not in the palette"
    # the clock face has to land on him, not hang off him
    for ang in range(0, 360, 15):
        x = int(round(DISC_CX + (DISC_R + 1.5) * math.cos(math.radians(ang))))
        y = int(round(DISC_CY + (DISC_R + 1.5) * math.sin(math.radians(ang))))
        assert grid[y][x] != ".", f"clock face overhangs the body at {ang} degrees"
    # the belly has to dominate, the way the avocado's does
    belly = sum(1 for y in range(21, GRID_H) for x in range(GRID_W)
                if grid[y][x] != ".")
    head = sum(1 for y in range(0, 21) for x in range(GRID_W) if grid[y][x] != ".")
    assert belly > head * 1.4, "belly should be clearly bigger than the head"

    # nothing may spill out of the circle, however long the task name is
    R = DISC_R * 8
    for text, dyf, px in (("00:00", -0.14, 5), ("9:59:59", -0.14, 5),
                          ("COMPLETED", -0.66, 2),
                          ("50 MIN 30 SEC DONE", -0.32, 2),
                          ('"' + "W" * 16 + '"', -0.08, 2),
                          ("W" * 14, -0.54, 2)):
        got = fit_px(text, R, dyf * R, px)
        assert F.text_width(text, got) <= chord_room(R, dyf * R), \
            f"{text!r} still overflows the disc at size {got}"
    assert chord_room(10, 0) > chord_room(10, 8), "a circle narrows towards the rim"
    assert chord_room(10, 99) == 0, "past the rim there is no room at all"

    # build the real widget once: a missing colour or a typo in the drawing
    # code is invisible to every check above, and only shows up on launch
    root = tk.Tk()
    root.withdraw()
    global STATE_FILE
    keep, STATE_FILE = STATE_FILE, os.path.join(tempfile.gettempdir(),
                                                "pomodoro_st.json")
    try:
        # valid JSON that is not an object used to crash him on launch
        with open(STATE_FILE, "w", encoding="utf-8") as fh:
            fh.write("[]")
        assert load_state() == {}, "a non-object state.json must read as empty"
        w = Totoro(root)
        for st in (IDLE, RUNNING, PAUSED, DONE):
            w.state = st
            w.repaint()
        root.update()
        # The X on his left flank is the only way to close him. Right-click is
        # gone deliberately: it fired on the press, so quit() tore the window
        # down before the button came back up and the release reached whatever
        # lay underneath -- on the desktop, that opened the desktop's menu.
        assert not w.canvas.bind("<Button-3>"), "right-click should not be bound"

        # The clock face has to shiver with him. It is a canvas item of its
        # own, so moving the sprite image alone left it pinned to the window
        # and he visibly slid out from under his own belly. The face is
        # checked against the sprite, not against a remembered number, so it
        # also catches a redraw that puts it back where it never moved from.
        w.state = DONE
        w.repaint()
        for dx, dy in ((0, 0), (-7, -5), (-SCALE, 0), (-3, -11), (0, 0)):
            w.rest_at(SCALE, dx, dy)
            w.repaint()
            bx, by = w.canvas.coords(w.body)
            x0, y0, x1, y1 = w.canvas.coords(w.disc)
            assert abs((x0 + x1) / 2 - (bx + DISC_CX * SCALE)) < 1.0 and \
                abs((y0 + y1) / 2 - (by + DISC_CY * SCALE)) < 1.0, \
                f"the clock face stayed behind at an offset of {(dx, dy)}"
        closed = []
        real_destroy = root.destroy
        root.destroy = lambda: closed.append(True)
        try:
            for st in (IDLE, RUNNING, PAUSED):
                w.state = st
                w.repaint()
                assert "exit" in w.hits, f"no X on his flank while {st}"
                closed.clear()
                w.quit()
                assert closed, f"the X did not close him while {st}"
            # while it rains the alarm is playing and animation frames are
            # queued against the window: no button, and quit refuses anyway
            w.state = DONE
            w.repaint()
            assert "exit" not in w.hits, "the X must not be drawn in the rain"
            closed.clear()
            w.quit()
            assert not closed, "the X must not close him in the rain"
        finally:
            root.destroy = real_destroy
            w.state = IDLE
        # the window has to hold the whole scene, or its edge clips along a
        # boundary nobody can see. The padding and the sprite size used to be
        # worked out by two separate sums that agreed only while
        # SCALE * HEADROOM landed on a whole number. test_timer.py catches this
        # too, but that suite does not run in CI, and this is the check that
        # would have caught it there.
        grown = w.window_cell()
        assert w.win_w >= GRID_W * grown, (
            f"window {w.win_w}px too narrow for its padding "
            f"of {GRID_W * grown}px")
        assert w.win_h >= GRID_H * grown, (
            f"window {w.win_h}px too short for its padding "
            f"of {GRID_H * grown}px")
        # he shivers up and to the left into that same padding, so the
        # window has to hold him at his furthest offset, not just at rest
        assert w.ox - 2 * SHAKE_X * SCALE >= 0 and w.oy - 2 * SHAKE_Y * SCALE >= 0, \
            "the shiver reaches off the top-left of the window"
    finally:
        STATE_FILE = keep
        root.destroy()

    # both corner buttons have to sit on his body, not hang beside it
    for name, bx, by in (("pin", 37, 38), ("reset", 37, 47), ("exit", 8, 38)):
        for dy in (-2, 2):
            for dx in (-2, 2):
                assert grid[by + dy][bx + dx] != ".", \
                    f"the {name} button hangs off the body at corner {(dx, dy)}"

    # a second copy has to bow out, or two of him stack in the corner. Only the
    # second call is asserted: the widget may well be running while this does.
    already_running()
    assert already_running() is True, "a second copy must detect the first"

    # actually play both, and fail loudly if the platform refuses. Swallowing
    # this is how the beeps went silent without anything noticing.
    #
    # A machine with no sound card cannot answer the question either way, and a
    # CI runner is such a machine, so there the playback is skipped by setting
    # POMODORO_SKIP_AUDIO_CHECK. The waveform checks below need no device and
    # always run.
    if os.environ.get("POMODORO_SKIP_AUDIO_CHECK"):
        print("no audio device assumed: skipping the playback check")
    else:
        _play("alarm-check", lambda: _wav(_finish_samples("beep")))
        stop_alarm()                        # do not beep for four seconds here
        assert _SOUND_ERROR is None, f"the alarm would not play: {_SOUND_ERROR}"

    # a waveform that starts or ends on a jump clicks in the speaker
    import io as _io
    import struct as _struct
    import wave as _wave
    for label, raw in [("one beep", _beep_wav())] + [
            (k, _wav(_finish_samples(k))) for k in SOUNDS if k != "off"]:
        wf = _wave.open(_io.BytesIO(raw))
        cnt = wf.getnframes()
        d = _struct.unpack(f"<{cnt}h", wf.readframes(cnt))
        assert cnt > 0, f"{label} is empty"
        assert abs(d[0]) < 2000, f"{label} starts on a jump and will click"
        assert abs(d[-1]) < 2000, f"{label} ends on a jump and will click"
        assert max(abs(v) for v in d) < 32700, f"{label} clips"
        # a beep longer than its gap would overlap the next one, and this one
        # is 120 ms of a 500 ms period
        if label == "one beep":
            assert cnt / RATE * 1000 < BEEP_PERIOD_MS, \
                "the beep outlasts the gap between beeps and will overlap itself"

    # The alarm and the rain are one event, so the buffer has to be exactly as
    # long as the animation, and the beeps in it exactly BEEP_PERIOD_MS apart.
    # Both used to depend on a thread hitting a schedule, which a test can only
    # measure against the wall clock and only loosely; in one buffer they are
    # sample positions, and can be read off exactly.
    loud = max(abs(v) for v in _finish_samples("chime", 50))
    quiet = max(abs(v) for v in _finish_samples("chime", 10))
    assert abs(quiet / loud - 0.2) < 0.01, "volume must scale the sound"
    for k in SOUNDS:
        assert abs(len(_finish_samples(k)) / RATE * 1000 - SHOWER_MS) < 1.0, \
            f"the {k} sound is not as long as the rain"
    wf = _wave.open(_io.BytesIO(_wav(_finish_samples("beep"))))
    cnt = wf.getnframes()
    d = _struct.unpack(f"<{cnt}h", wf.readframes(cnt))
    assert abs(cnt / RATE * 1000 - SHOWER_MS) < 1.0, (
        f"the alarm runs {cnt / RATE * 1000:.0f} ms, the rain runs {SHOWER_MS}")
    # ceil, not round: a shower that is not a whole number of periods
    # long still starts a last beep in the part period, and counting it
    # as absent would report the wrong number against a real waveform
    want = math.ceil(SHOWER_MS / BEEP_PERIOD_MS)
    period = int(RATE * BEEP_PERIOD_MS / 1000)
    # A beep begins where sound follows real silence. Testing one sample for
    # being loud finds four onsets per beep instead of one, because an 880 Hz
    # tone crosses zero 1760 times a second; the gaps between beeps are the
    # only place that is quiet for several milliseconds together.
    hush = int(RATE * 0.009)
    onsets = [i for i in range(cnt) if d[i] and not any(d[max(0, i - hush):i])]
    assert len(onsets) == want, f"{len(onsets)} beeps in the alarm, expected {want}"
    for i, at in enumerate(onsets):
        off = (at - onsets[0] - i * period) / RATE * 1000
        assert abs(off) < 1.0, f"beep {i + 1} sits {off:+.1f} ms off its slot"

    # The Windows-only guard, checked by pretending not to be on Windows. It
    # has to be the first thing main() does, or --selftest would reach the
    # duplicate-copy check and fail there instead, which is exactly the
    # confusing failure the guard exists to replace.
    # argv and these two stubs send a guard-less main() down the harmless
    # "a copy is already running, bow out" path, so that if the guard is ever
    # removed this fails on the assertion below rather than recursing back
    # into selftest or opening a window.
    real_platform, real_argv = sys.platform, sys.argv
    real_running, real_summon = already_running, summon_running_copy
    try:
        sys.platform, sys.argv = "darwin", ["pomodoro.py"]
        globals()["already_running"] = lambda: True
        globals()["summon_running_copy"] = lambda: None
        try:
            main()
        except SystemExit as exc:
            assert "Windows" in str(exc),                 f"the guard must say why it stopped, not {str(exc)!r}"
        else:
            assert False, "main() must refuse to run anywhere but Windows"
    finally:
        sys.platform, sys.argv = real_platform, real_argv
        globals()["already_running"] = real_running
        globals()["summon_running_copy"] = real_summon

    assert F.text_width("", 3) == 0
    assert F.text_width("AB", 2) == (2 * 6 - 1) * 2
    assert set("0123456789:.- ") <= set(F.GLYPHS), "font missing a clock character"
    assert all(len(r) == F.W for g in F.GLYPHS.values() for r in g), "bad glyph row"
    assert all(len(g) == F.H for g in F.GLYPHS.values()), "bad glyph height"
    assert list(F.runs("-", 1)) == [(0, 3 * 1, 5 * 1, 1)], "runs should merge a row"
    print("all checks passed")


def main():
    if sys.platform != "win32":
        # Every Win32 call in this file is wrapped in try/except. On Windows
        # that is a safety net; anywhere else it is a blindfold, and it let
        # him start into a broken state rather than not start. On a Mac he
        # opened a solid opaque box with no transparency, no layering and no
        # sound, saying nothing about why, and --selftest failed on the
        # duplicate-copy check as though that check were broken rather than
        # inapplicable. Refusing up front is the honest answer until there is
        # a port to point at.
        sys.exit("Pomotoro is Windows only for now. See the README.")
    if "--selftest" in sys.argv:
        selftest()
        return
    if "--make-icon" in sys.argv:
        print(write_icon(os.path.join(HERE, "totoro.ico")))
        return
    running = already_running()
    if running and "--force" not in sys.argv:
        # Opening the shortcut again is how you summon him: the copy already
        # running comes to the front, and this one bows out.
        summon_running_copy()
        return
    if not running:
        sweep_stale_sounds()        # the lock is ours, so no live copy owns them
    sharpen_on_scaled_displays()
    root = tk.Tk()
    Totoro(root)
    root.mainloop()


if __name__ == "__main__":
    main()
