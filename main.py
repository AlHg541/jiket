#!/usr/bin/env python3
"""
IUT dining automation.

    python main.py            interactive menu
    python main.py prefs      option 1: get + adjust preferences
    python main.py reserve    option 2: wait for Monday 18:30 and reserve
    python main.py check      test login + show credit

Your username/password go in the file  .env  (copy .env.example to .env).
"""
from __future__ import annotations

import argparse
import getpass
import logging
import os
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
PREFS_PATH = str(HERE / "preferences.json")
LOG_DIR = HERE / "logs"

from engine import (TEHRAN, EngineConfig, Status, Timing, credit_warning, fmt_remaining,  # noqa: E402
                    opening_time, run_reservation)
from settings import load_settings  # noqa: E402
from iut_api import BASE_URL, IUTClient, IUTError, LoginError  # noqa: E402
from prefs import (build_preferences, fa, interactive_edit, load_preferences,  # noqa: E402
                   render_all, save_preferences)

log = logging.getLogger("iut")


# --------------------------------------------------------------------------- setup
def load_env() -> None:
    p = HERE / ".env"
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def setup_logging(name: str) -> Path:
    LOG_DIR.mkdir(exist_ok=True)
    path = LOG_DIR / f"{name}-{datetime.now():%Y%m%d-%H%M%S}.log"
    fmt = logging.Formatter("%(asctime)s.%(msecs)03d %(levelname)-7s %(message)s", "%H:%M:%S")
    root = logging.getLogger("iut")
    root.setLevel(logging.DEBUG)
    root.handlers.clear()
    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setFormatter(fmt)
    fh.setLevel(logging.DEBUG)
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    ch.setLevel(logging.INFO)
    root.addHandler(fh)
    root.addHandler(ch)
    return path


def get_credentials() -> tuple[str, str]:
    user = os.environ.get("IUT_USERNAME") or input("Username: ").strip()
    pw = os.environ.get("IUT_PASSWORD") or getpass.getpass("Password: ")
    return user, pw


def make_client(headless: bool = True, manual: bool = False) -> IUTClient:
    if manual:
        print("Manual login: a browser window will open. Log in there and solve the captcha.")
        return IUTClient(BASE_URL, username=os.environ.get("IUT_USERNAME") or None,
                         password=os.environ.get("IUT_PASSWORD") or None, interactive=True,
                         notify=lambda m: print("\a" + m))
    user, pw = get_credentials()
    return IUTClient(BASE_URL, username=user, password=pw, headless=headless)


def login_or_exit(client: IUTClient) -> None:
    print("Logging in (a headless browser is used for this step) ...")
    try:
        client.login()
    except LoginError as e:
        print(f"\nLOGIN FAILED: {e}\nCheck IUT_USERNAME / IUT_PASSWORD in .env. "
              f"I will NOT retry automatically (the site counts failed attempts).")
        sys.exit(1)
    except IUTError as e:
        print(f"\nCould not log in: {e}")
        sys.exit(1)


def show_credit(client: IUTClient) -> None:
    try:
        credit = client.get_credit()
    except IUTError as e:
        print(f"(could not read credit: {e})")
        return
    print(f"Credit: {credit:,}")
    w = credit_warning(credit)
    if w:
        print("\n  !!! " + w + "\n")


def manual_login(args) -> bool:
    return bool(getattr(args, "manual_login", False)) or load_settings().login_mode == "manual"


# --------------------------------------------------------------------------- option 1
def cmd_prefs(args) -> None:
    setup_logging("prefs")
    client = make_client(headless=not args.show_browser, manual=manual_login(args))
    login_or_exit(client)
    show_credit(client)
    print("\nReading next week's menu ...")
    week = client.get_week(offset=1)
    fresh = build_preferences(week)
    if not any(d.options for d in fresh.days):
        print("Next week's lunch menu is not published yet. Try again later.")
        return
    closed = sorted({s.state_title for s in week.slots if s.options and s.state != 0 and s.state_title})
    if closed:
        print("Note: the menu is visible, but the site says: " + " / ".join(fa(x) for x in closed)
              + "\n      (reservation is not open yet - you can still prepare your preferences now)")
    existing = load_preferences(PREFS_PATH)
    prefs = fresh
    if existing and existing.week_first == fresh.week_first:
        ans = input(f"A saved preferences file for this week exists ({existing.created_at}).\n"
                    f"  [e] edit it   [n] start again from the default order   (e/n) > ").strip().lower()
        if ans != "n":
            # keep their ordering, refresh menu/existing info from the server
            by_date = {d.info.date: d for d in existing.days}
            for d in fresh.days:
                old = by_date.get(d.info.date)
                if old:
                    d.choices = old.choices
            prefs.policy = existing.policy
    print()
    if interactive_edit(prefs):
        save_preferences(prefs, PREFS_PATH)
        print(f"\nSaved to {PREFS_PATH}")
        print(render_all(prefs))
    else:
        print("Nothing saved.")


# --------------------------------------------------------------------------- option 2
def cmd_reserve(args) -> None:
    logfile = setup_logging("reserve")
    prefs = load_preferences(PREFS_PATH)
    if prefs is None:
        print("No preferences yet. Run option 1 first.")
        return
    print(render_all(prefs))
    if not any(d.choices for d in prefs.days):
        print("All days are empty - nothing to reserve.")
        return

    client = make_client(headless=not args.show_browser, manual=manual_login(args))
    login_or_exit(client)                       # fail early on a typo, not at 18:29
    show_credit(client)

    now = datetime.now(TEHRAN)
    if args.now:
        target, already_open = now, True
    elif args.at:
        target = datetime.strptime(args.at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TEHRAN)
        already_open = False
    else:
        st_ = load_settings()
        target, already_open = opening_time(now, weekday=st_.open_weekday, hour=st_.open_hour, minute=st_.open_minute)
    if already_open and not args.now:
        ans = input(f"Registration opened {int((now - target).total_seconds() // 60)} min ago "
                    f"({target:%a %H:%M} Tehran). Start trying NOW? [Y/n] ").strip().lower()
        if ans == "n":
            target = opening_time(now + timedelta(hours=5), weekday=st_.open_weekday, hour=st_.open_hour, minute=st_.open_minute)[0]
            already_open = False
        else:
            target = now
    target_ts = target.timestamp()
    mode = "DRY-RUN (nothing will be sent)" if args.dry_run else "LIVE"
    print(f"\nMode: {mode}   |   days run {'one by one' if args.sequential else 'in parallel'}")
    print(f"Target: {target:%A %Y-%m-%d %H:%M:%S} Tehran time  (in {fmt_remaining(target_ts - time.time())})")
    print("Keep this window open and stop your PC from sleeping. Ctrl+C cancels.\n"
          f"Log file: {logfile}\n")

    cfg = EngineConfig(parallel=not args.sequential, dry_run=args.dry_run, policy=prefs.policy,
                       deadline_seconds=args.deadline * 60)
    stop = threading.Event()
    try:
        plans, actual = run_reservation(client, prefs, target_ts, cfg, Timing(), stop=stop)
    except KeyboardInterrupt:
        stop.set()
        print("\nCancelled.")
        return
    except LoginError as e:
        print(f"\nLogin failed: {e}")
        return
    print_summary(plans, actual)
    try:
        show_credit(client)
    except Exception:
        pass


def print_summary(plans, actual) -> None:
    print("\n================ RESULT ================")
    ok = 0
    for p in plans:
        ex = actual.get(p.date) if actual else None
        if ex:
            line = f"{fa(ex.food_name)} @ {fa(ex.self_name)} (#{ex.reserve_number})"
        elif p.status == Status.DONE and p.result:
            line = f"{fa(p.result.food_name)} @ {fa(p.result.self_name)} (#{p.reserve_number})"
        else:
            line = "-- nothing reserved --"
        good = bool(ex) if actual else p.status in (Status.DONE, Status.KEPT)
        ok += good
        mark = "OK " if good else "!! "
        note = f"   ({p.note})" if p.note else ""
        print(f" {mark}{fa(p.info.day_title):<12} {p.date}  {line}{note}")
    print(f"========== {ok}/{len(plans)} days reserved ==========")
    if not actual:
        print("(could not re-read the final state from the site - check it manually)")


# --------------------------------------------------------------------------- misc
def cmd_check(args) -> None:
    setup_logging("check")
    client = make_client(headless=not args.show_browser, manual=manual_login(args))
    login_or_exit(client)
    print("Login OK.")
    show_credit(client)
    week = client.get_week(offset=1)
    print(f"Next week: {week.first_date} -> {week.last_date}, "
          f"{sum(1 for s in week.slots if s.options)} day(s) with a lunch menu.")


def menu(args) -> None:
    while True:
        print("\n==== IUT dining ====")
        print(" 1) Get & adjust preferences")
        print(" 2) Reserve food (waits for the opening, then goes)")
        print(" 0) Test login / show credit")
        print(" q) Quit")
        c = input("> ").strip().lower()
        if c == "1":
            cmd_prefs(args)
        elif c == "2":
            cmd_reserve(args)
        elif c == "0":
            cmd_check(args)
        elif c in ("q", "quit", "exit"):
            return


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    load_env()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", choices=["prefs", "reserve", "check"])
    ap.add_argument("--now", action="store_true", help="reserve: start immediately, don't wait for the opening time")
    ap.add_argument("--at", metavar="'YYYY-MM-DD HH:MM:SS'", help="reserve: start at this Tehran time instead")
    ap.add_argument("--dry-run", action="store_true", help="reserve: do everything except sending reservations")
    ap.add_argument("--sequential", action="store_true", help="reserve: one day at a time instead of in parallel")
    ap.add_argument("--deadline", type=float, default=15.0, metavar="MIN",
                    help="reserve: give up this many minutes after the start (default 15)")
    ap.add_argument("--show-browser", action="store_true", help="show the browser window during login")
    ap.add_argument("--manual-login", action="store_true", help="log in yourself in a browser window (captcha)")
    args = ap.parse_args()
    try:
        {"prefs": cmd_prefs, "reserve": cmd_reserve, "check": cmd_check, None: menu}[args.command](args)
    except KeyboardInterrupt:
        print("\nBye.")


if __name__ == "__main__":
    main()
