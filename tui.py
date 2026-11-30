#!/usr/bin/env python3
"""
IUT dining - terminal UI (nmtui style).      Run:   py tui.py

Arrow keys + Enter everywhere, Esc goes back.
Your username/password are read from the file .env (see .env.example); if they are missing
you will be asked for them.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional

from engine import TEHRAN, EngineConfig, Timing, fmt_remaining, opening_time
from iut_api import BASE_URL, IUTClient, IUTError, LoginError
from main import HERE, PREFS_PATH, load_env
from settings import SETTINGS_PATH, load_settings, save_settings
from prefs import (Preferences, build_preferences, default_choices, fa, label_for, load_preferences,
                   save_preferences)
from tui_core import TUI, Terminal, clip, text_width
from tui_screens import (EDITOR_HELP, EditorState, LiveState, credit_text, day_abbr, editor, live_view,
                         reserve_setup, result_lines, start_reservation_thread)

log = logging.getLogger("iut")
LOG_DIR = HERE / "logs"


class DequeHandler(logging.Handler):
    """Copies log lines into the live view's log pane."""

    def __init__(self, dq):
        super().__init__(logging.INFO)
        self.dq = dq

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        if any(ord(c) > 0x600 for c in msg):
            msg = fa(msg)
        self.dq.append(f"{time.strftime('%H:%M:%S')} {msg}")


def setup_file_logging() -> Path:
    LOG_DIR.mkdir(exist_ok=True)
    path = LOG_DIR / f"tui-{datetime.now():%Y%m%d-%H%M%S}.log"
    root = logging.getLogger("iut")
    root.setLevel(logging.DEBUG)
    root.handlers.clear()                      # no console output: it would wreck the screen
    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d %(levelname)-7s %(message)s", "%H:%M:%S"))
    root.addHandler(fh)
    root.propagate = False
    return path


def save_env(user: str, pw: str, path: Path) -> None:
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    out, seen = [], set()
    for ln in lines:
        key = ln.split("=", 1)[0].strip()
        if key == "IUT_USERNAME":
            out.append(f"IUT_USERNAME={user}")
            seen.add(key)
        elif key == "IUT_PASSWORD":
            out.append(f"IUT_PASSWORD={pw}")
            seen.add(key)
        else:
            out.append(ln)
    if "IUT_USERNAME" not in seen:
        out.append(f"IUT_USERNAME={user}")
    if "IUT_PASSWORD" not in seen:
        out.append(f"IUT_PASSWORD={pw}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


class App:
    def __init__(self, tui: TUI, *, base_url: str = BASE_URL, login_func: Optional[Callable] = None,
                 headless: bool = True, prefs_path: str = PREFS_PATH, env_path: Optional[Path] = None,
                 timing: Optional[Timing] = None, settings_path: Optional[Path] = None):
        self.tui, self.base_url, self.login_func, self.headless = tui, base_url, login_func, headless
        self.prefs_path = prefs_path
        self.env_path = env_path or (HERE / ".env")
        self.timing = timing or Timing()
        self.settings_path = settings_path or SETTINGS_PATH
        self.settings = load_settings(self.settings_path)
        self.client: Optional[IUTClient] = None
        self.username = ""
        self.credit: Optional[int] = None
        self.live_log = None

    # ------------------------------------------------------------------ login
    def ask_credentials(self, user: str = "") -> Optional[tuple]:
        u = self.tui.input_box("Login", "Dining site username (student number):", user)
        if not u:
            return None
        p = self.tui.input_box("Login", f"Password for {u}:", "", password=True)
        if not p:
            return None
        return u.strip(), p

    MANUAL_TEXT = ("A browser window has opened.\n\nLog in there (username, password and the captcha) and "
                   "click the login button. This program continues by itself as soon as you are logged in.\n\n"
                   "Waiting up to 5 minutes ...")
    AUTO_TEXT = ("Signing in to the dining site (a hidden browser does this step, it can take 10-20 seconds) ...")

    @property
    def manual(self) -> bool:
        return self.settings.login_mode == "manual"

    def make_client(self, user: str, pw: str) -> IUTClient:
        return IUTClient(self.base_url, username=user or None, password=pw or None, login_func=self.login_func,
                         headless=self.headless, interactive=self.manual, notify=self.notify)

    def notify(self, msg: str) -> None:
        """Called when a person is needed (manual login). Log it and ring the terminal bell."""
        log.warning(msg)
        if self.live_log is not None:
            self.live_log.append(f"{time.strftime('%H:%M:%S')} !! {msg}")
        try:
            sys.stdout.write("\a")
            sys.stdout.flush()
        except Exception:
            pass

    def login_flow(self) -> bool:
        user, pw = os.environ.get("IUT_USERNAME", ""), os.environ.get("IUT_PASSWORD", "")
        typed = False
        while True:
            if not self.manual and (not user or not pw):
                creds = self.ask_credentials(user)
                if creds is None:
                    return False
                (user, pw), typed = creds, True
            client = self.make_client(user, pw)
            _, exc = self.tui.busy("Logging in", self.MANUAL_TEXT if self.manual else self.AUTO_TEXT,
                                   lambda up: client.login())
            if exc is None:
                self.client, self.username = client, (user or "")
                if typed and self.tui.choose("Save login?", [f"Save the username and password to {self.env_path.name} "
                                                             f"so you are not asked next time?"], ("Yes", "No"), 0, 1) == 0:
                    save_env(user, pw, self.env_path)
                self.refresh_credit_async()
                return True
            if self.manual:
                self.tui.message("Login did not finish", [str(exc) if isinstance(exc, IUTError) else
                                                          f"{type(exc).__name__}: {exc}"])
                if self.tui.choose("Login", ["Open the login window again?"], ("Try again", "Quit"), 0, 1) == 1:
                    return False
                continue
            if isinstance(exc, LoginError):
                self.tui.message("Login failed", [str(exc), "", "I do NOT retry automatically: the site counts "
                                                  "failed attempts. If the site now shows a captcha, switch to "
                                                  "manual login from the main menu."])
                if self.tui.choose("Login", ["Enter the login again?"], ("Enter again", "Quit"), 0, 1) == 1:
                    return False
                user, pw = user, ""
                continue
            if self.tui.choose("Cannot log in", [str(exc)], ("Retry", "Quit"), 0, 1) == 1:
                return False

    def relogin_flow(self) -> None:
        _, exc = self.tui.busy("Logging in", self.MANUAL_TEXT if self.manual else self.AUTO_TEXT,
                               lambda up: self.client.login())
        if exc:
            self.tui.message("Login did not finish", [f"{type(exc).__name__}: {exc}"])
        else:
            self.refresh_credit_async()
            self.tui.message("Logged in", ["You are logged in again."])

    def toggle_mode_flow(self) -> None:
        self.settings.login_mode = "auto" if self.manual else "manual"
        save_settings(self.settings, self.settings_path)
        if self.client is not None:
            self.client.interactive = self.manual
        self.tui.message("Login mode", [f"Login mode is now {'MANUAL (you solve the captcha)' if self.manual else 'AUTOMATIC'}.",
                                        "It is used the next time a login is needed.",
                                        "(Use 'Log in again' to switch the current session now.)"])

    def refresh_credit_async(self) -> None:
        def work() -> None:
            try:
                self.credit = self.client.get_credit()
            except Exception as e:                                # noqa: BLE001
                log.debug("credit refresh failed: %s", e)
        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------------ main menu
    def main_menu(self) -> None:
        sel = 0

        def header():
            txt, a = credit_text(self.credit)
            st_ = self.settings
            target, already_open = opening_time(datetime.now(TEHRAN), weekday=st_.open_weekday,
                                                hour=st_.open_hour, minute=st_.open_minute)
            nxt = ("registration window is open now" if already_open else
                   f"next opening: {target:%a %H:%M} Tehran, in {fmt_remaining(target.timestamp() - time.time())}")
            return [(f"Logged in as {self.username or '(manual login)'}", "box"), (txt, a), (nxt, "dim")]

        while True:
            if self.credit is None:
                self.refresh_credit_async()
            items = ["Get & adjust preferences", "Reserve food", "Check connection / credit",
                     "Log in again (opens the browser)" if self.manual else "Log in again",
                     f"Login mode: {'MANUAL (you solve the captcha)' if self.manual else 'AUTOMATIC'}   [switch]",
                     "Quit"]
            i = self.tui.menu("IUT dining", items, header=header, selected=sel,
                              hint="Up/Down select    Enter choose    1-6 shortcut    Esc quit")
            if i is None or i == 5:
                return
            sel = i
            {0: self.prefs_flow, 1: self.reserve_flow, 2: self.check_flow, 3: self.relogin_flow,
             4: self.toggle_mode_flow}[i]()
            self.refresh_credit_async()

    # ------------------------------------------------------------------ check
    def check_flow(self) -> None:
        def work(up):
            return self.client.get_credit(), self.client.get_week(offset=1)
        val, exc = self.tui.busy("Checking", "Reading credit and next week's menu ...", work)
        if exc:
            self.tui.message("Problem", [f"{type(exc).__name__}: {exc}"])
            return
        credit, week = val
        self.credit = credit
        days = [s for s in week.slots if s.options and 0 <= s.info.day_id <= 4]
        states = sorted({s.state_title for s in week.slots if s.options and s.state_title})
        lines = [f"Logged in as {self.username}", credit_text(credit)[0],
                 f"Next week: {week.first_date} -> {week.last_date}", f"Days with a lunch menu (Sat-Wed): {len(days)}"]
        if states:
            lines.append("Site status: " + " / ".join(fa(x) for x in states))
        self.tui.message("Connection OK", lines, wrap_text=False)

    # ------------------------------------------------------------------ preferences
    def prefs_flow(self) -> None:
        val, exc = self.tui.busy("Reading menu", "Fetching next week's lunch menu ...",
                                 lambda up: self.client.get_week(offset=1))
        if exc:
            self.tui.message("Problem", [f"{type(exc).__name__}: {exc}"])
            return
        week = val
        fresh = build_preferences(week)
        if not any(d.options for d in fresh.days):
            self.tui.message("No menu yet", ["Next week's lunch menu is not published yet. Try again later."])
            return
        prefs = fresh
        existing = load_preferences(self.prefs_path)
        if existing and existing.week_first == fresh.week_first:
            i = self.tui.choose("Saved preferences found", [f"You already saved preferences for this week "
                                                           f"({existing.created_at})."],
                                ("Edit saved", "Start from default"), 0, 0)
            if i == 0:
                by_date = {d.info.date: d for d in existing.days}
                for d in fresh.days:
                    if d.info.date in by_date:
                        d.choices = by_date[d.info.date].choices
                prefs.policy = existing.policy
        states = sorted({s.state_title for s in week.slots if s.options and s.state != 0 and s.state_title})
        note = ("site: " + " / ".join(states)) if states else ""
        ed = EditorState(prefs, lambda: self.credit, note)
        while True:
            act = editor(self.tui, ed)
            if act == "add":
                self.add_flow(ed)
            elif act == "help":
                self.tui.message("Keys", EDITOR_HELP, wrap_text=False)
            elif act == "reset_all":
                if self.tui.choose("Reset all", ["Reset every day to the default order?"], ("Reset", "Cancel"), 1, 1) == 0:
                    for d in prefs.days:
                        d.choices = default_choices(d.options)
                    ed.cursor = [0] * len(prefs.days)
                    ed.dirty = True
            elif act == "save":
                save_preferences(prefs, self.prefs_path)
                ed.dirty = False
                self.tui.message("Saved", [f"Preferences for week {prefs.week_first} saved.",
                                           "Next: choose 'Reserve food' from the main menu."])
                return
            elif act == "quit":
                if not ed.dirty:
                    return
                i = self.tui.choose("Unsaved changes", ["Save your changes before leaving?"],
                                    ("Save", "Discard", "Cancel"), 0, 2)
                if i == 0:
                    save_preferences(prefs, self.prefs_path)
                    return
                if i == 1:
                    return

    def add_flow(self, ed: EditorState) -> None:
        d = ed.cur
        if not d.options:
            self.tui.message("Add", ["There is no menu for this day yet."])
            return
        chosen = {c.key for c in d.choices}
        rows = []
        for o in d.options:
            mark = "*" if o.key in chosen else " "
            lab = label_for(o, d.options)
            rows.append(f"{mark} {lab:<13} {fa(clip(o.food_name, 34))}  {o.price:>9,}")
        i = self.tui.menu(f"Add to {day_abbr(d.info.day_id)} {d.info.date}", rows,
                          header=[("* = already in your list. The new item is inserted below the highlighted one.", "dim")],
                          hint="Up/Down select    Enter add    Esc cancel", min_width=64, hotkeys=False)
        if i is None:
            return
        o = d.options[i]
        if o.key in chosen:
            self.tui.message("Add", ["That food is already in the list."])
            return
        from iut_api import Choice
        new = Choice(**{**o.to_dict(), "label": label_for(o, d.options)})
        pos = min(len(d.choices), ed.cursor[ed.day] + 1) if d.choices else 0
        d.choices.insert(pos, new)
        ed.cursor[ed.day] = pos
        ed.dirty = True

    # ------------------------------------------------------------------ reserve
    def reserve_flow(self) -> None:
        prefs = load_preferences(self.prefs_path)
        if prefs is None:
            self.tui.message("No preferences", ["There are no saved preferences yet.",
                                                "Use 'Get & adjust preferences' first."])
            return
        if not any(d.choices for d in prefs.days):
            self.tui.message("Nothing to do", ["Every day is empty (skipped). Edit your preferences first."])
            return
        opts = reserve_setup(self.tui, prefs, lambda: self.credit, self.settings,
                             lambda s_: save_settings(s_, self.settings_path))
        if opts is None:
            return
        cfg_ = self.settings
        target, already_open = opening_time(datetime.now(TEHRAN), weekday=cfg_.open_weekday,
                                            hour=cfg_.open_hour, minute=cfg_.open_minute)
        target_ts = time.time() if (opts["now"] or already_open) else target.timestamp()
        st = LiveState(prefs, target_ts, opts["live"])
        handler = DequeHandler(st.log)
        logging.getLogger("iut").addHandler(handler)
        self.live_log = st.log
        try:
            cfg = EngineConfig(parallel=opts["parallel"], dry_run=not opts["live"], policy=prefs.policy,
                               deadline_seconds=opts["deadline"] * 60)
            th = start_reservation_thread(self.client, prefs, st, cfg, self.timing)
            try:
                live_view(self.tui, st, th)
            except KeyboardInterrupt:
                st.cancelled = True
                st.stop.set()
        finally:
            logging.getLogger("iut").removeHandler(handler)
            self.live_log = None
        if st.cancelled:
            self.tui.message("Cancelled", ["The run was stopped. Check the site for what was reserved so far."])
        elif st.error:
            self.tui.message("Error", [f"{type(st.error).__name__}: {st.error}"])
        else:
            self.tui.message("Result" + ("  (dry run - nothing was sent)" if not opts["live"] else ""),
                             result_lines(st), wrap_text=False)

    # ------------------------------------------------------------------ run
    def run(self) -> None:
        if self.login_flow():
            self.main_menu()


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="IUT dining - terminal UI")
    ap.add_argument("--ascii", action="store_true", help="draw boxes with + - | instead of line characters")
    ap.add_argument("--show-browser", action="store_true", help="show the browser window during login")
    args = ap.parse_args(argv)
    load_env()
    logfile = setup_file_logging()
    try:
        with Terminal(args.ascii) as term:
            App(TUI(term, args.ascii), base_url=os.environ.get("IUT_BASE_URL", BASE_URL),
                headless=not args.show_browser).run()
    except RuntimeError as e:
        print(e)
        return 1
    except KeyboardInterrupt:
        pass
    print(f"Bye. (log: {logfile})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
