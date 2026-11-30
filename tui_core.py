"""
tui_core.py - a tiny, dependency-free text UI in the style of nmtui:
blue background, grey dialog boxes, arrow-key menus.

Works on Windows 10/11 (Windows Terminal or the normal console, via msvcrt + ANSI codes)
and on Linux/macOS (termios). Nothing to install.
"""
from __future__ import annotations

import os
import shutil
import sys
import threading
import time
import unicodedata
from collections import deque
from typing import Any, Callable, Deque, List, Optional, Sequence, Tuple, Union

CONTINUE = object()          # returned by key handlers that want the loop to go on

COLORS = {"black": 0, "red": 1, "green": 2, "yellow": 3, "blue": 4, "magenta": 5, "cyan": 6, "white": 7}
PALETTE = {                  # name: (foreground, background, bold)
    "root": ("white", "blue", True),
    "bar": ("black", "cyan", False),
    "box": ("black", "white", False),
    "bold": ("black", "white", True),
    "sel": ("white", "blue", True),
    "btn": ("black", "white", False),
    "btn_on": ("white", "red", True),
    "warn": ("red", "white", True),
    "ok": ("green", "white", False),
    "dim": ("blue", "white", False),
    "input": ("black", "cyan", False),
    "cursor": ("white", "black", True),
    "shadow": ("black", "black", False),
}


# --------------------------------------------------------------------------- text width helpers
def cell_width(ch: str) -> int:
    if ch in ("\u200c", "\u200d"):
        return 0
    if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def text_width(s: str) -> int:
    return sum(cell_width(c) for c in s)


def clip(s: str, w: int) -> str:
    out, used = [], 0
    for c in s:
        cw = cell_width(c)
        if used + cw > w:
            break
        out.append(c)
        used += cw
    return "".join(out)


def pad(s: str, w: int) -> str:
    s = clip(s, w)
    return s + " " * (w - text_width(s))


def wrap(text: str, width: int) -> List[str]:
    lines: List[str] = []
    for para in text.split("\n"):
        cur = ""
        for word in para.split(" "):
            cand = word if not cur else cur + " " + word
            if text_width(cand) <= width:
                cur = cand
            else:
                if cur:
                    lines.append(cur)
                while text_width(word) > width:          # very long word
                    part = clip(word, width)
                    lines.append(part)
                    word = word[len(part):]
                cur = word
        lines.append(cur)
    return lines


# --------------------------------------------------------------------------- screen buffer
def sgr(attr: str) -> str:
    fg, bg, bold = PALETTE[attr]
    return f"\x1b[0;{'1;' if bold else ''}{30 + COLORS[fg]};{40 + COLORS[bg]}m"


class Screen:
    """A grid of (character, style) cells. Everything is drawn here first, then flushed."""

    def __init__(self, rows: int, cols: int, ascii_only: bool = False):
        self.rows, self.cols, self.ascii = rows, cols, ascii_only
        self.ch = [[" "] * cols for _ in range(rows)]
        self.at = [["root"] * cols for _ in range(rows)]

    def put(self, y: int, x: int, text: str, attr: str = "box", maxw: Optional[int] = None) -> int:
        if not (0 <= y < self.rows):
            return 0
        limit = self.cols if maxw is None else min(self.cols, x + maxw)
        col = x
        for c in text:
            w = cell_width(c)
            if w == 0:
                continue
            if col + w > limit:
                break
            if col >= 0:
                self.ch[y][col] = c
                self.at[y][col] = attr
                if w == 2 and col + 1 < self.cols:
                    self.ch[y][col + 1] = ""
                    self.at[y][col + 1] = attr
            col += w
        return col - x

    def fill(self, y: int, x: int, h: int, w: int, attr: str = "box", char: str = " ") -> None:
        for yy in range(max(0, y), min(self.rows, y + h)):
            for xx in range(max(0, x), min(self.cols, x + w)):
                self.ch[yy][xx] = char
                self.at[yy][xx] = attr

    def hline(self, y: int, x: int, w: int, attr: str = "box") -> None:
        self.put(y, x, ("-" if self.ascii else "─") * w, attr)

    def box(self, y: int, x: int, h: int, w: int, title: str = "", attr: str = "box", shadow: bool = False) -> None:
        if h < 2 or w < 2:
            return
        tl, tr, bl, br, hh, vv = ("+", "+", "+", "+", "-", "|") if self.ascii else ("┌", "┐", "└", "┘", "─", "│")
        if shadow:
            self.fill(y + 1, x + 2, h, w, "shadow")
        self.fill(y, x, h, w, attr)
        self.put(y, x, tl + hh * (w - 2) + tr, attr)
        self.put(y + h - 1, x, bl + hh * (w - 2) + br, attr)
        for yy in range(y + 1, y + h - 1):
            self.put(yy, x, vv, attr)
            self.put(yy, x + w - 1, vv, attr)
        if title:
            t = f" {title} "
            self.put(y, x + max(1, (w - text_width(t)) // 2), t, "bold" if attr == "box" else attr, maxw=w - 2)

    def row_text(self, y: int) -> str:
        return "".join(self.ch[y]).rstrip()

    def text(self) -> str:
        return "\n".join(self.row_text(y) for y in range(self.rows))

    def render_rows(self) -> List[str]:
        out = []
        for y in range(self.rows):
            parts, cur = [], None
            for x in range(self.cols):
                c = self.ch[y][x]
                if c == "":
                    continue
                a = self.at[y][x]
                if a != cur:
                    parts.append(sgr(a))
                    cur = a
                parts.append(c)
            parts.append("\x1b[0m")
            out.append("".join(parts))
        return out


# --------------------------------------------------------------------------- keyboard parsing
_SEQ = {
    b"\x1b[A": "up", b"\x1b[B": "down", b"\x1b[C": "right", b"\x1b[D": "left",
    b"\x1bOA": "up", b"\x1bOB": "down", b"\x1bOC": "right", b"\x1bOD": "left",
    b"\x1b[H": "home", b"\x1b[F": "end", b"\x1b[1~": "home", b"\x1b[4~": "end",
    b"\x1b[7~": "home", b"\x1b[8~": "end", b"\x1bOH": "home", b"\x1bOF": "end",
    b"\x1b[3~": "delete", b"\x1b[5~": "pageup", b"\x1b[6~": "pagedown", b"\x1b[Z": "shift-tab",
    b"\x1bOP": "f1", b"\x1b[11~": "f1", b"\x1b[[A": "f1",
}
_SEQ_ORDER = sorted(_SEQ, key=len, reverse=True)


def parse_keys(data: bytes) -> List[str]:
    """Turn raw terminal bytes into key names ('up', 'enter', 'esc', 'a', ...). Unknown sequences are dropped."""
    keys: List[str] = []
    i, n = 0, len(data)
    while i < n:
        b = data[i]
        if b == 0x1B:
            for seq in _SEQ_ORDER:
                if data.startswith(seq, i):
                    keys.append(_SEQ[seq])
                    i += len(seq)
                    break
            else:
                if i + 1 < n and data[i + 1] in (0x5B, 0x4F):        # unknown CSI/SS3 sequence: swallow it
                    j = i + 2
                    while j < n and not (0x40 <= data[j] <= 0x7E):
                        j += 1
                    i = j + 1
                else:
                    keys.append("esc")
                    i += 1
            continue
        if b in (0x0D, 0x0A):
            keys.append("enter")
        elif b == 0x09:
            keys.append("tab")
        elif b in (0x7F, 0x08):
            keys.append("backspace")
        elif b < 0x20:
            pass
        else:
            ln = 1 if b < 0x80 else 2 if b >> 5 == 0b110 else 3 if b >> 4 == 0b1110 else 4 if b >> 3 == 0b11110 else 1
            try:
                keys.append(data[i:i + ln].decode("utf-8"))
            except UnicodeDecodeError:
                pass
            i += ln
            continue
        i += 1
    return keys


_NT_SPECIAL = {"H": "up", "P": "down", "K": "left", "M": "right", "G": "home", "O": "end", "S": "delete",
               "I": "pageup", "Q": "pagedown", ";": "f1", "\x0f": "shift-tab"}


# --------------------------------------------------------------------------- real terminal
def _enable_vt_windows() -> bool:
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if not k32.GetConsoleMode(h, ctypes.byref(mode)):
            return False
        return bool(k32.SetConsoleMode(h, mode.value | 0x0001 | 0x0004))
    except Exception:
        return False


class Terminal:
    def __init__(self, ascii_only: bool = False):
        self.ascii = ascii_only
        self._prev: List[str] = []
        self._pending: Deque[str] = deque()
        self._fd: Optional[int] = None
        self._old = None

    def __enter__(self) -> "Terminal":
        if os.name == "nt":
            if not _enable_vt_windows():
                raise RuntimeError("This console does not understand ANSI codes. Use Windows Terminal "
                                   "(recommended) or the plain command-line version: py main.py")
        else:
            import termios
            import tty
            self._fd = sys.stdin.fileno()
            self._old = termios.tcgetattr(self._fd)
            tty.setcbreak(self._fd)
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        self._w("\x1b[?1049h\x1b[?25l\x1b[?7l\x1b[2J")
        return self

    def __exit__(self, *exc) -> None:
        self._w("\x1b[0m\x1b[?7h\x1b[?25h\x1b[?1049l")
        if self._fd is not None and self._old is not None:
            import termios
            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old)

    @staticmethod
    def _w(s: str) -> None:
        sys.stdout.write(s)
        sys.stdout.flush()

    def size(self) -> Tuple[int, int]:
        cols, rows = shutil.get_terminal_size((80, 24))
        return rows, cols

    def draw(self, screen: Screen) -> None:
        rows = screen.render_rows()
        if len(rows) != len(self._prev):
            self._prev = []
            self._w("\x1b[2J")
        out = [f"\x1b[{y + 1};1H{r}" for y, r in enumerate(rows) if y >= len(self._prev) or self._prev[y] != r]
        if out:
            self._w("".join(out))
        self._prev = rows

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def read_key(self, timeout: float) -> Optional[str]:
        if self._pending:
            return self._pending.popleft()
        if os.name == "nt":
            return self._read_nt(timeout)
        import select
        r, _, _ = select.select([self._fd], [], [], timeout)
        if not r:
            return None
        self._pending.extend(parse_keys(os.read(self._fd, 64)))
        return self._pending.popleft() if self._pending else None

    def _read_nt(self, timeout: float) -> Optional[str]:
        import msvcrt
        end = time.time() + timeout
        while True:
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    return _NT_SPECIAL.get(msvcrt.getwch(), "") or None
                if ch == "\r":
                    return "enter"
                if ch == "\x1b":
                    return "esc"
                if ch == "\t":
                    return "tab"
                if ch == "\x08":
                    return "backspace"
                if ch == "\x03":
                    raise KeyboardInterrupt
                return ch if ch >= " " else None
            if time.time() >= end:
                return None
            time.sleep(0.015)


# --------------------------------------------------------------------------- dialogs and menus
Lines = Sequence[Union[str, Tuple[str, str]]]


def _norm_lines(lines: Lines) -> List[Tuple[str, str]]:
    return [(ln, "box") if isinstance(ln, str) else ln for ln in lines]


class TUI:
    TITLE = " IUT dining reservation "

    def __init__(self, term, ascii_only: bool = False):
        self.term, self.ascii = term, ascii_only

    # -- base screen
    def frame(self, hint: str = "") -> Screen:
        rows, cols = self.term.size()
        s = Screen(rows, cols, self.ascii)
        s.fill(0, 0, rows, cols, "root")
        s.fill(0, 0, 1, cols, "bar")
        s.put(0, 1, self.TITLE, "bar")
        s.fill(rows - 1, 0, 1, cols, "bar")
        s.put(rows - 1, 1, hint, "bar")
        if rows < 24 or cols < 80:
            s.put(2, 2, f"Terminal is {cols}x{rows}; please enlarge it to at least 80x24.", "root")
        return s

    def loop(self, draw: Callable[[Screen], None], on_key: Callable[[str], Any], hint: Any = "",
             tick: float = 0.25) -> Any:
        while True:
            s = self.frame(hint() if callable(hint) else hint)
            small = s.rows < 24 or s.cols < 80
            if not small:
                draw(s)
            self.term.draw(s)
            k = self.term.read_key(tick)
            if k is None or (small and k not in ("esc", "q")):
                continue
            r = on_key(k)
            if r is not CONTINUE:
                return r

    # -- menu with scrolling
    def menu(self, title: str, items: Sequence[str], header: Any = None, selected: int = 0,
             hint: str = "Up/Down select    Enter choose    Esc back", min_width: int = 46,
             hotkeys: bool = True) -> Optional[int]:
        st = {"i": max(0, min(selected, len(items) - 1)), "top": 0}

        def draw(s: Screen) -> None:
            hdr = _norm_lines(header() if callable(header) else (header or []))
            iw = min(s.cols - 10, max([text_width(t) for t, _ in hdr] + [text_width(f"9) {it}") for it in items] + [min_width]))
            vis = min(len(items), max(3, s.rows - 9 - len(hdr)))
            if st["i"] < st["top"]:
                st["top"] = st["i"]
            if st["i"] >= st["top"] + vis:
                st["top"] = st["i"] - vis + 1
            h = len(hdr) + (1 if hdr else 0) + vis + 4
            w = iw + 6
            y, x = max(1, (s.rows - h) // 2), (s.cols - w) // 2
            s.box(y, x, h, w, title, "box", shadow=True)
            yy = y + 2
            for t, a in hdr:
                s.put(yy, x + 3, clip(t, iw), a)
                yy += 1
            if hdr:
                yy += 1
            for k in range(vis):
                idx = st["top"] + k
                label = ((f"{idx + 1}) " if idx < 9 else "   ") if hotkeys else "") + items[idx]
                a = "sel" if idx == st["i"] else "box"
                s.fill(yy + k, x + 2, 1, w - 4, a)
                s.put(yy + k, x + 3, clip(label, iw), a)

        def on_key(k: str):
            n = len(items)
            if k == "up":
                st["i"] = (st["i"] - 1) % n
            elif k == "down":
                st["i"] = (st["i"] + 1) % n
            elif k == "home":
                st["i"] = 0
            elif k == "end":
                st["i"] = n - 1
            elif k == "pageup":
                st["i"] = max(0, st["i"] - 5)
            elif k == "pagedown":
                st["i"] = min(n - 1, st["i"] + 5)
            elif k == "enter":
                return st["i"]
            elif k == "esc":
                return None
            elif hotkeys and len(k) == 1 and k.isdigit() and 1 <= int(k) <= min(9, n):
                return int(k) - 1
            return CONTINUE

        return self.loop(draw, on_key, hint)

    # -- buttons dialog
    def choose(self, title: str, lines: Sequence[str], buttons: Sequence[str] = ("OK",), default: int = 0,
               escape: Optional[int] = None, wrap_text: bool = True, attr: str = "box") -> int:
        esc = len(buttons) - 1 if escape is None else escape
        st = {"i": default}
        labels = [f"< {b} >" for b in buttons]
        hot: dict = {}
        for i, b in enumerate(buttons):
            if b[:1].lower() and b[:1].lower() not in hot:
                hot[b[:1].lower()] = i

        def draw(s: Screen) -> None:
            maxw = max(30, min(s.cols - 10, 74))
            body: List[str] = []
            for ln in lines:
                body += wrap(ln, maxw) if wrap_text else [clip(ln, maxw)]
            btn_w = sum(text_width(l) for l in labels) + 2 * (len(labels) - 1)
            w = max([text_width(b) for b in body] + [btn_w, text_width(title) + 4]) + 6
            h = len(body) + 5
            y, x = max(1, (s.rows - h) // 2), (s.cols - w) // 2
            s.box(y, x, h, w, title, attr, shadow=True)
            for i, b in enumerate(body):
                s.put(y + 2 + i, x + 3, b, attr)
            bx = x + (w - btn_w) // 2
            for i, l in enumerate(labels):
                s.put(y + h - 2, bx, l, "btn_on" if i == st["i"] else "btn")
                bx += text_width(l) + 2

        def on_key(k: str):
            n = len(buttons)
            if k in ("left", "shift-tab"):
                st["i"] = (st["i"] - 1) % n
            elif k in ("right", "tab"):
                st["i"] = (st["i"] + 1) % n
            elif k in ("enter", " "):
                return st["i"]
            elif k == "esc":
                return esc
            elif len(k) == 1 and k.lower() in hot:
                return hot[k.lower()]
            return CONTINUE

        return self.loop(draw, on_key, "Left/Right select    Enter confirm")

    def message(self, title: str, lines: Sequence[str], wrap_text: bool = True, attr: str = "box") -> None:
        self.choose(title, lines, ("OK",), 0, 0, wrap_text, attr)

    # -- text input
    def input_box(self, title: str, prompt: str, default: str = "", password: bool = False,
                  width: int = 50) -> Optional[str]:
        st = {"t": list(default), "p": len(default)}

        def draw(s: Screen) -> None:
            w = min(s.cols - 6, max(width, text_width(prompt) + 6)) + 6
            h = 7
            y, x = max(1, (s.rows - h) // 2), (s.cols - w) // 2
            s.box(y, x, h, w, title, "box", shadow=True)
            s.put(y + 2, x + 3, clip(prompt, w - 6), "box")
            fw = w - 6
            shown = ["*" if password else c for c in st["t"]]
            start = max(0, st["p"] - fw + 1)
            s.fill(y + 4, x + 3, 1, fw, "input")
            s.put(y + 4, x + 3, "".join(shown[start:start + fw]), "input", maxw=fw)
            cx = x + 3 + text_width("".join(shown[start:st["p"]]))
            if cx < x + 3 + fw:
                ch = shown[st["p"]] if st["p"] < len(shown) else " "
                s.put(y + 4, cx, ch, "cursor")

        def on_key(k: str):
            t, p = st["t"], st["p"]
            if k == "enter":
                return "".join(t)
            if k == "esc":
                return None
            if k == "backspace" and p > 0:
                del t[p - 1]
                st["p"] -= 1
            elif k == "delete" and p < len(t):
                del t[p]
            elif k == "left":
                st["p"] = max(0, p - 1)
            elif k == "right":
                st["p"] = min(len(t), p + 1)
            elif k == "home":
                st["p"] = 0
            elif k == "end":
                st["p"] = len(t)
            elif len(k) == 1 and k.isprintable():
                t.insert(p, k)
                st["p"] += 1
            return CONTINUE

        return self.loop(draw, on_key, "Type, then Enter    Esc cancel")

    # -- long-running work with a spinner
    def busy(self, title: str, text: str, func: Callable[[Callable[[str], None]], Any]) -> Tuple[Any, Optional[BaseException]]:
        holder: dict = {"text": text, "done": False, "val": None, "exc": None}

        def runner() -> None:
            try:
                holder["val"] = func(lambda t: holder.__setitem__("text", t))
            except BaseException as e:                              # noqa: BLE001
                holder["exc"] = e
            finally:
                holder["done"] = True

        th = threading.Thread(target=runner, daemon=True)
        th.start()
        n = 0
        while not holder["done"]:
            s = self.frame("Please wait ...")
            body = wrap(holder["text"], max(30, min(s.cols - 12, 70)))
            w = max([text_width(b) for b in body] + [text_width(title) + 4, 30]) + 8
            h = len(body) + 4
            y, x = max(1, (s.rows - h) // 2), (s.cols - w) // 2
            s.box(y, x, h, w, title, "box", shadow=True)
            for i, b in enumerate(body):
                s.put(y + 2 + i, x + 6, b, "box")
            s.put(y + 2, x + 3, "|/-\\"[n % 4], "bold")
            self.term.draw(s)
            self.term.sleep(0.1)
            n += 1
        th.join()
        return holder["val"], holder["exc"]
