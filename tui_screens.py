"""tui_screens.py - the preferences editor and the reservation screens."""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Deque, Dict, List, Optional

from engine import (TEHRAN, DayPlan, EngineConfig, Status, Timing, fmt_remaining, opening_time,
                    run_reservation)
from iut_api import CREDIT_WARN_BELOW, norm
from prefs import Preferences, default_choices, fa
from settings import WEEKDAYS, Settings, parse_hhmm, save_settings
from tui_core import CONTINUE, TUI, Screen, clip, pad, text_width

DAY_ABBR = ["Sat", "Sun", "Mon", "Tue", "Wed", "Thu", "Fri"]
DAY_FULL = ["Saturday", "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]


def day_abbr(day_id: int) -> str:
    return DAY_ABBR[day_id] if 0 <= day_id < 7 else "?"


def short_self(name: str) -> str:
    n = norm(name).replace(norm("رستوران مکمل"), "").replace(norm("(ناهار)"), "").strip()
    return n or name


def cell(text: str, width: int) -> str:
    """Persian-safe cell: cut the logical text first, then shape/reorder it for a left-to-right terminal."""
    return fa(clip(text, width))


def credit_text(credit: Optional[int]):
    if credit is None:
        return "Credit: ...", "box"
    if credit < CREDIT_WARN_BELOW:
        return f"Credit: {credit:,}  LOW (< {CREDIT_WARN_BELOW:,})", "warn"
    return f"Credit: {credit:,}", "box"


# =========================================================================== preferences editor
EDITOR_HELP = [
    "Up/Down        select a choice            Left/Right/Tab   change day",
    "u / d          move choice up / down      t                move to top",
    "x or Delete    remove the choice          X                skip this whole day",
    "a              add a food from the menu   r                reset day to default order",
    "R              reset ALL days             p                existing reservations: replace / keep",
    "s              save                       Esc or q         back",
    "1-9            jump to that choice",
    "",
    "Order = priority. At 18:30 the script tries #1; if it is full it goes to #2, and so on.",
    "The first one that works wins; later ones are not tried.",
]


class EditorState:
    def __init__(self, prefs: Preferences, credit_fn: Callable[[], Optional[int]] = lambda: None, note: str = ""):
        self.prefs, self.credit_fn, self.note = prefs, credit_fn, note
        self.day = 0
        self.cursor = [0] * len(prefs.days)
        self.dirty = False

    @property
    def cur(self):
        return self.prefs.days[self.day]

    def clamp(self) -> None:
        n = len(self.cur.choices)
        self.cursor[self.day] = max(0, min(self.cursor[self.day], n - 1)) if n else 0


def editor(tui: TUI, ed: EditorState) -> str:
    """Runs until the user wants to save / quit / add / see help. Returns that action."""

    def draw(s: Screen) -> None:
        p = ed.prefs
        h, w = s.rows - 3, s.cols - 2
        s.box(1, 1, h, w, "Preferences" + (" *" if ed.dirty else ""), "box")
        # info line (short enough for an 80-column terminal)
        def put_i(xx: int, text: str, attr: str) -> int:
            return s.put(2, xx, text, attr, maxw=max(0, s.cols - 3 - xx))
        x = 3
        x += put_i(x, f"Week {p.week_first[5:]} -> {p.week_last[5:]}    ", "box")
        txt, a = credit_text(ed.credit_fn())
        x += put_i(x, txt, a)
        if ed.note:
            put_i(x + 3, fa(ed.note), "dim")
        s.hline(3, 2, w - 2)
        # day list (left)
        for i, d in enumerate(p.days):
            mark = ">" if i == ed.day else " "
            label = f"{mark} {day_abbr(d.info.day_id)} {d.info.date[5:]} ({len(d.choices)})"
            a = "sel" if i == ed.day else "box"
            s.fill(4 + i, 3, 1, 17, a)
            s.put(4 + i, 3, label, a)
        by = 4 + len(p.days) + 1
        s.put(by, 3, "Existing", "box")
        s.put(by + 1, 3, "reservations:", "box")
        s.put(by + 2, 3, p.policy.upper(), "bold")
        s.put(by + 3, 3, "(p to change)", "dim")
        for yy in range(4, h):
            s.put(yy, 21, "|" if s.ascii else "│", "box")
        # right pane
        d = ed.cur
        xr, xe = 23, s.cols - 3
        wr = xe - xr + 1
        s.put(4, xr, f"{DAY_FULL[d.info.day_id] if 0 <= d.info.day_id < 7 else ''} {d.info.date}", "bold")
        cur = d.existing_text
        s.put(5, xr, clip("Currently reserved: " + (fa(cur) if cur else "nothing"), wr), "dim")
        show_rest = wr >= 75                     # the priority label already names the restaurant
        fw = max(10, wr - (40 if show_rest else 29))
        xf = xr + 18
        xs = xf + fw + 1
        xp = xs + 11 if show_rest else xf + fw + 1
        s.put(6, xr, "  #  Priority      Food", "bold")
        if show_rest:
            s.put(6, xs, "Restaurant", "bold")
        s.put(6, xp, "   Price", "bold")
        if not d.options:
            s.put(8, xr, "(no lunch menu published for this day yet)", "box")
        elif not d.choices:
            s.put(8, xr, "(nothing will be reserved on this day - press 'a' to add, 'r' to reset)", "box")
        cap = max(1, h - 7)
        top = max(0, ed.cursor[ed.day] - cap + 1) if ed.cursor[ed.day] >= cap else 0
        for k, c in enumerate(d.choices[top:top + cap]):
            i = top + k
            y = 7 + k
            a = "sel" if i == ed.cursor[ed.day] else "box"
            s.fill(y, xr, 1, wr, a)
            s.put(y, xr, f"{i + 1:>3}.", a)
            s.put(y, xr + 5, pad(c.label or "-", 12), a)
            s.put(y, xf, pad(cell(c.food_name, fw), fw), a)
            if show_rest:
                s.put(y, xs, pad(cell(short_self(c.self_name), 10), 10), a)
            s.put(y, xp, f"{c.price:,}".rjust(9), a)

    def on_key(k: str):
        d, n = ed.cur, len(ed.cur.choices)
        c = ed.cursor[ed.day]
        days = len(ed.prefs.days)
        if k == "up" and n:
            ed.cursor[ed.day] = (c - 1) % n
        elif k == "down" and n:
            ed.cursor[ed.day] = (c + 1) % n
        elif k in ("left", "shift-tab"):
            ed.day = (ed.day - 1) % days
        elif k in ("right", "tab"):
            ed.day = (ed.day + 1) % days
        elif k == "home":
            ed.cursor[ed.day] = 0
        elif k == "end" and n:
            ed.cursor[ed.day] = n - 1
        elif k == "u" and n and c > 0:
            d.choices[c - 1], d.choices[c] = d.choices[c], d.choices[c - 1]
            ed.cursor[ed.day] = c - 1
            ed.dirty = True
        elif k == "d" and n and c < n - 1:
            d.choices[c + 1], d.choices[c] = d.choices[c], d.choices[c + 1]
            ed.cursor[ed.day] = c + 1
            ed.dirty = True
        elif k == "t" and n and c > 0:
            d.choices.insert(0, d.choices.pop(c))
            ed.cursor[ed.day] = 0
            ed.dirty = True
        elif k in ("x", "delete") and n:
            del d.choices[c]
            ed.clamp()
            ed.dirty = True
        elif k == "X" and n:
            d.choices = []
            ed.cursor[ed.day] = 0
            ed.dirty = True
        elif k == "r":
            d.choices = default_choices(d.options)
            ed.clamp()
            ed.dirty = True
        elif k == "p":
            ed.prefs.policy = "keep" if ed.prefs.policy == "replace" else "replace"
            ed.dirty = True
        elif len(k) == 1 and k.isdigit() and 1 <= int(k) <= n:
            ed.cursor[ed.day] = int(k) - 1
        elif k == "a":
            return "add"
        elif k == "R":
            return "reset_all"
        elif k == "s":
            return "save"
        elif k in ("?", "f1"):
            return "help"
        elif k in ("esc", "q"):
            return "quit"
        return CONTINUE

    return tui.loop(draw, on_key, "u/d move   x delete   a add   r reset   p policy   s save   ? help   Esc back")


# =========================================================================== reservation setup
def reserve_setup(tui: TUI, prefs: Preferences, credit_fn: Callable[[], Optional[int]],
                  settings: Optional[Settings] = None, save_fn: Callable[[Settings], None] = save_settings,
                  now_fn: Callable[[], datetime] = lambda: datetime.now(TEHRAN)) -> Optional[Dict[str, Any]]:
    opts: Dict[str, Any] = {"live": True, "now": False, "parallel": True, "deadline": 15}
    cfg = settings or Settings()

    def target_info():
        target, already_open = opening_time(now_fn(), weekday=cfg.open_weekday, hour=cfg.open_hour,
                                            minute=cfg.open_minute)
        return target, already_open

    def draw(s: Screen) -> None:
        w, h = min(s.cols - 6, 92), min(s.rows - 4, 12 + len(prefs.days))   # 17 rows for 5 days
        y, x = max(1, (s.rows - h) // 2), (s.cols - w) // 2
        s.box(y, x, h, w, "Reserve food", "box", shadow=True)
        yy = y + 2
        s.put(yy, x + 3, f"Preferences for week {prefs.week_first} -> {prefs.week_last}", "bold")
        yy += 1
        for d in prefs.days:
            if d.choices:
                c = d.choices[0]
                txt = f"{day_abbr(d.info.day_id)} {d.info.date[5:]}  1. {c.label:<12} "
                s.put(yy, x + 3, txt, "box")
                s.put(yy, x + 3 + len(txt), pad(cell(c.food_name, w - 6 - len(txt) - 14), w - 6 - len(txt) - 14), "box")
                s.put(yy, x + w - 14, f"+{len(d.choices) - 1} fallback" + ("s" if len(d.choices) != 2 else ""), "dim")
            else:
                s.put(yy, x + 3, f"{day_abbr(d.info.day_id)} {d.info.date[5:]}  (skipped)", "dim")
            yy += 1
        txt, a = credit_text(credit_fn())
        s.put(yy, x + 3, txt, a)
        yy += 1
        target, already_open = target_info()
        if opts["now"] or already_open:
            s.put(yy, x + 3, "Start:   immediately" + ("  (the registration window is open now)" if already_open and not opts["now"] else ""), "box")
        else:
            left = target.timestamp() - time.time()
            s.put(yy, x + 3, f"Opens:   {target:%A %Y-%m-%d %H:%M} Tehran time   (in {fmt_remaining(left)})", "box")
            s.put(yy, x + w - 8, "(t)", "dim")
        yy += 2
        s.put(yy, x + 3, "[x] " if opts["live"] else "[ ] ", "box")
        s.put(yy, x + 7, "LIVE: real reservations will be made" if opts["live"] else "DRY RUN: nothing is sent",
              "warn" if opts["live"] else "ok")
        s.put(yy, x + w - 8, "(d)", "dim")
        s.put(yy + 1, x + 3, ("[x] " if opts["now"] else "[ ] ") + "Start immediately (don't wait for opening)", "box")
        s.put(yy + 1, x + w - 8, "(n)", "dim")
        s.put(yy + 2, x + 3, ("[x] " if opts["parallel"] else "[ ] ") + "Reserve the days in parallel (faster)", "box")
        s.put(yy + 2, x + w - 8, "(p)", "dim")
        s.put(yy + 3, x + 3, f"    Give up after {opts['deadline']} min", "box")
        s.put(yy + 3, x + w - 8, "([ ])", "dim")
        s.put(y + h - 2, x + 3, "Enter start   Esc back   (also starts when the site says OPEN)", "dim", maxw=w - 6)

    def on_key(k: str):
        if k == "d":
            opts["live"] = not opts["live"]
        elif k == "n":
            opts["now"] = not opts["now"]
        elif k == "p":
            opts["parallel"] = not opts["parallel"]
        elif k == "t":
            txt = tui.input_box("Opening time", f"Registration opens on {WEEKDAYS[cfg.open_weekday]} at (HH:MM, Tehran time):",
                                cfg.time_text(), width=30)
            if txt is not None:
                try:
                    cfg.open_hour, cfg.open_minute = parse_hhmm(txt)
                    save_fn(cfg)
                except ValueError as e:
                    tui.message("Opening time", [str(e)])
        elif k == "]":
            opts["deadline"] = min(120, opts["deadline"] + 5)
        elif k == "[":
            opts["deadline"] = max(5, opts["deadline"] - 5)
        elif k == "esc":
            return None
        elif k == "enter":
            if opts["live"]:
                i = tui.choose("Confirm", ["Start the LIVE reservation? Real reservations (and charges) "
                                           "will be made as soon as registration opens."], ("Start", "Back"), 1, 1)
                if i == 1:
                    return CONTINUE
            return dict(opts)
        return CONTINUE

    return tui.loop(draw, on_key, "d dry-run/live   n now   p parallel   t opening time   [ ] limit   Enter start   Esc back")


# =========================================================================== live view
@dataclass
class LiveState:
    prefs: Preferences
    target_ts: float
    live: bool
    plans: List[DayPlan] = field(default_factory=list)
    status: str = "starting ..."
    log: Deque[str] = field(default_factory=lambda: deque(maxlen=200))
    done: bool = False
    cancelled: bool = False
    error: Optional[BaseException] = None
    actual: Dict[str, Any] = field(default_factory=dict)
    stop: threading.Event = field(default_factory=threading.Event)


def start_reservation_thread(client, prefs: Preferences, st: LiveState, cfg: EngineConfig,
                             timing: Timing) -> threading.Thread:
    def out(msg: str) -> None:
        m = msg.strip()
        if m.startswith("waiting for registration") or m.startswith("T-"):
            st.status = m
            return
        st.status = m or st.status
        st.log.append(f"{time.strftime('%H:%M:%S')} {m}")

    def set_plans(plans: List[DayPlan]) -> None:
        st.plans = plans

    def worker() -> None:
        try:
            plans, actual = run_reservation(client, prefs, st.target_ts, cfg, timing, out=out, stop=st.stop,
                                            on_plans=set_plans)
            st.plans, st.actual = plans or st.plans, actual
        except BaseException as e:                                    # noqa: BLE001
            st.error = e
        finally:
            st.done = True

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    return th


def _plan_line(p: DayPlan) -> str:
    if p.status == Status.PENDING:
        if p.cands:
            c = p.cands[min(p.idx, len(p.cands) - 1)]
            return f"trying #{p.idx + 1}/{len(p.cands)} {c.label}  (attempt {p.attempts}, pass {p.passes + 1})"
        return "waiting"
    if p.status in (Status.DONE, Status.KEPT) and p.result:
        return f"{p.result.label}  {fa(clip(p.result.food_name, 30))}  #{p.reserve_number}"
    return p.note or p.status.value


def live_view(tui: TUI, st: LiveState, thread: threading.Thread) -> None:
    def draw(s: Screen) -> None:
        w, h = min(s.cols - 4, 100), min(s.rows - 3, 26)
        y, x = 1, (s.cols - w) // 2
        s.box(y, x, h, w, "Reserving" + (" (DRY RUN)" if not st.live else ""), "box")
        if st.done:
            state = "cancelled" if st.cancelled else ("ERROR: " + str(st.error) if st.error else "finished")
            s.put(y + 2, x + 3, f"Status: {state}", "warn" if st.error else "bold")
        else:
            s.put(y + 2, x + 3, "Status: " + clip(st.status, w - 14), "bold")
        left = st.target_ts - time.time()
        s.put(y + 3, x + 3, f"Opening: {fmt_remaining(left)}" if left > 0 else "Opening time reached", "box")
        s.hline(y + 4, x + 1, w - 2)
        plans = st.plans
        rows = ([(day_abbr(p.info.day_id), p.info.date[5:], p.status, _plan_line(p)) for p in plans] if plans else
                [(day_abbr(d.info.day_id), d.info.date[5:], None, "waiting" if d.choices else "skipped")
                 for d in st.prefs.days])
        for i, (day, date, status, line) in enumerate(rows):
            icon = {Status.DONE: "OK ", Status.KEPT: "OK ", Status.FAILED: "!! ", Status.TIMEOUT: "!! ",
                    Status.SKIPPED: "-- ", Status.PENDING: "...", None: "..."}.get(status, "?  ")
            a = "ok" if icon == "OK " else ("warn" if icon == "!! " else "box")
            s.put(y + 5 + i, x + 3, f"{icon} {day} {date}", a)
            s.put(y + 5 + i, x + 17, clip(line, w - 20), "box")
        ly = y + 6 + len(rows)
        s.hline(ly, x + 1, w - 2)
        s.put(ly, x + 3, " log ", "bold")
        cap = max(1, y + h - 2 - (ly + 1))
        for k, ln in enumerate(list(st.log)[-cap:]):
            s.put(ly + 1 + k, x + 2, clip(ln, w - 4), "dim")

    def on_key(k: str):
        if st.done:
            if k in ("enter", "esc", "q"):
                return True
        elif k in ("esc", "q"):
            if tui.choose("Cancel", ["Stop the reservation run?"], ("Stop", "Keep going"), 1, 1) == 0:
                st.cancelled = True
                st.stop.set()
        return CONTINUE

    tui.loop(draw, on_key, lambda: "Enter = close" if st.done else "Esc = cancel")
    st.stop.set()
    thread.join(timeout=5)


def result_lines(st: LiveState) -> List[str]:
    lines: List[str] = []
    ok = 0
    for p in st.plans:
        ex = st.actual.get(p.date) if st.actual else None
        if ex:
            line, good = f"{fa(clip(ex.food_name, 34))} @ {fa(clip(short_self(ex.self_name), 12))}  #{ex.reserve_number}", True
        elif p.status in (Status.DONE, Status.KEPT) and p.result and not st.actual:
            line, good = f"{fa(clip(p.result.food_name, 34))}  #{p.reserve_number}", True
        else:
            line, good = "-- nothing reserved --", False
        ok += good
        lines.append(f"{'OK ' if good else '!! '} {day_abbr(p.info.day_id)} {p.date[5:]}  {line}")
    lines.append("")
    lines.append(f"{ok}/{len(st.plans)} days reserved")
    if not st.actual and st.plans:
        lines.append("(could not re-read the final state from the site - check it manually)")
    return lines
