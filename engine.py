"""
engine.py - waits for Monday 18:30 (Tehran time) and reserves your lunches.

Design goals (the site is overloaded and flaky right when registration opens):
  * One request per attempt, sent as soon as the previous one answered. A "full"
    answer moves to your next preference IMMEDIATELY (no sleeping).
  * Days run in parallel by default (each day is an independent request, like the
    website's own per-day confirm button). `parallel=False` runs them one by one.
  * Every failure type is handled:
        - timeout / 5xx / HTML instead of JSON / truncated JSON / lost reply
              -> the reply may have been lost AFTER the server applied it, so we ask the
                 server what the day looks like now before retrying (never double-books)
        - quota exhausted (StateCode 12)            -> next preference
        - not enough credit                         -> next preference
        - any other refusal                         -> retry twice, then next preference
        - session expired                           -> log in again, continue
  * A reservation you already have is only replaced by something you ranked HIGHER,
    and the old one is cancelled in the same request as the new one is added, so a
    failed attempt never leaves you worse off (we also detect the case where the site
    cancels the old one although the new one failed, and then try to get a new one).
  * After all attempts the server is asked for the final state; that is what we report.
"""
from __future__ import annotations

import logging
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Callable, Dict, List, Optional, Tuple

from iut_api import (CREDIT_WARN_BELOW, Choice, norm, Existing, IUTClient, IUTError, LoginError, Outcome,
                     SessionExpired, SlotInfo, TransportError, Week, add_item, cancel_applied,
                     cancel_item, classify_add)
from prefs import ALLOWED_DAY_IDS, Preferences, build_preferences, fa

log = logging.getLogger("iut.engine")


# --------------------------------------------------------------------------- time
def _tehran_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Asia/Tehran")
    except Exception:                                  # tzdata missing (Windows) -> fixed offset
        return timezone(timedelta(hours=3, minutes=30))


TEHRAN = _tehran_tz()
OPEN_WEEKDAY, OPEN_HOUR, OPEN_MINUTE = 0, 20, 30       # default: Monday 20:30 (Python: Monday == 0); configurable


def opening_time(now: datetime, window_minutes: int = 240, weekday: int = OPEN_WEEKDAY,
                 hour: int = OPEN_HOUR, minute: int = OPEN_MINUTE) -> Tuple[datetime, bool]:
    """Next opening moment (Tehran time). Returns (target, already_open).
    already_open is True when we are within `window_minutes` after that moment."""
    now = now.astimezone(TEHRAN)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    target += timedelta(days=(weekday - now.weekday()) % 7)
    if target <= now:
        if now - target < timedelta(minutes=window_minutes):
            return target, True
        target += timedelta(days=7)
    return target, False


def fmt_remaining(sec: float) -> str:
    sec = max(0, int(sec))
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    return (f"{d}d " if d else "") + f"{h:02d}:{m:02d}:{s:02d}"


# --------------------------------------------------------------------------- plans
class Status(str, Enum):
    PENDING = "pending"
    DONE = "done"          # we hold one of your choices
    KEPT = "kept"          # kept what was already reserved
    FAILED = "failed"
    TIMEOUT = "timeout"
    SKIPPED = "skipped"


@dataclass
class DayPlan:
    info: SlotInfo
    choices: List[Choice]
    existing: Optional[Existing] = None
    status: Status = Status.PENDING
    cands: List[Choice] = field(default_factory=list)
    idx: int = 0
    passes: int = 0
    credit_hits: int = 0          # choices refused for lack of credit in the current pass
    credit_passes: int = 0        # consecutive passes where EVERY choice was refused for lack of credit
    unknown: int = 0
    transport_errors: int = 0
    bugs: int = 0
    attempts: int = 0
    result: Optional[Choice] = None
    reserve_number: str = ""
    note: str = ""

    @property
    def date(self) -> str:
        return self.info.date


def make_plans(prefs: Preferences, week: Optional[Week]) -> List[DayPlan]:
    """Turn saved preferences into plans, refreshing ids/prices/existing from a fresh week."""
    plans: List[DayPlan] = []
    for d in prefs.days:
        info, choices, existing = d.info, list(d.choices), None
        slot = week.by_date(info.date) if week else None
        if slot:
            info = slot.info                                   # fresh meal row id etc.
            if slot.options:                                   # menu visible -> drop vanished foods
                fresh = {c.key: c for c in slot.options}
                kept = []
                for c in choices:
                    f = fresh.get(c.key)
                    if f is None:
                        log.warning("%s: '%s' is no longer on the menu - dropped", info.date, c.food_name)
                        continue
                    kept.append(Choice(**{**f.to_dict(), "label": c.label}))
                choices = kept
            if slot.existing:
                existing = slot.existing[0]
                if len(slot.existing) > 1:
                    log.warning("%s: %d reservations exist, only the first is managed", info.date, len(slot.existing))
        plan = DayPlan(info, choices, existing)
        if not choices:
            plan.status, plan.note = Status.SKIPPED, "no choices for this day"
        plans.append(plan)
    return plans


# --------------------------------------------------------------------------- engine
@dataclass
class EngineConfig:
    deadline_seconds: float = 900.0     # stop trying this long after the start
    parallel: bool = True
    dry_run: bool = False
    policy: str = "replace"             # what to do if a day already has a reservation
    max_unknown_retries: int = 2        # same food, unknown refusal: retry this many times
    max_passes: int = 100000            # full trips through the list for days that have nothing yet
    pass_interval: float = 1.5          # pause when EVERY choice of a day was refused
    backoff_base: float = 0.25
    backoff_max: float = 3.0


class ReserveEngine:
    def __init__(self, client: IUTClient, plans: List[DayPlan], cfg: EngineConfig, *,
                 week_start: Optional[str] = None, stop: Optional[threading.Event] = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.client, self.plans, self.cfg = client, plans, cfg
        self.week_start = week_start
        self.stop = stop or threading.Event()
        self.clock, self.sleep = clock, sleep
        self.t_end = 0.0

    # ---- helpers ------------------------------------------------------------
    def _pause(self, seconds: float) -> None:
        """Interruptible, jittered sleep."""
        seconds *= 0.6 + 0.8 * random.random()
        end = self.clock() + seconds
        while not self.stop.is_set() and self.clock() < end:
            self.sleep(min(0.1, max(0.0, end - self.clock())))

    def _tag(self, p: DayPlan) -> str:
        return f"{p.date}"

    def _mark_done(self, p: DayPlan, cand: Choice, number: str, how: str = "") -> None:
        p.status, p.result, p.reserve_number = Status.DONE, cand, number
        p.note = how
        log.info("[%s] RESERVED #%s %s @ %s (%s)%s", self._tag(p), number, cand.food_name,
                 cand.self_name, cand.label or "-", f" [{how}]" if how else "")

    # ---- preparation --------------------------------------------------------
    def _prepare(self) -> None:
        for p in self.plans:
            if p.status != Status.PENDING:
                continue
            ex, keys = p.existing, [c.key for c in p.choices]
            if ex is None:
                p.cands = list(p.choices)
                continue
            if ex.key in keys and keys.index(ex.key) == 0:
                p.status, p.result, p.reserve_number = Status.DONE, p.choices[0], ex.reserve_number
                p.note = "already holds your first choice"
                log.info("[%s] already reserved: %s", self._tag(p), ex.food_name)
            elif self.cfg.policy == "keep":
                p.status, p.note = Status.KEPT, "kept existing reservation (policy: keep)"
            elif ex.key in keys:
                p.cands = p.choices[:keys.index(ex.key)]       # only try to UPGRADE, never downgrade
            else:
                p.cands = list(p.choices)

    # ---- one attempt ----------------------------------------------------------
    def _verify(self, p: DayPlan) -> Optional[bool]:
        """Ask the server what the day looks like. True: we hold one of the candidates."""
        try:
            week = self.client.get_week(1, current_week_start=self.week_start, timeout=(3.0, 8.0))
        except IUTError as e:
            log.debug("[%s] verify failed: %s", self._tag(p), e)
            return None
        slot = week.by_date(p.date)
        if slot is None:
            return None
        p.existing = slot.existing[0] if slot.existing else None
        ex = p.existing
        if ex:
            for c in p.cands:
                if c.key == ex.key:
                    self._mark_done(p, c, ex.reserve_number, "confirmed by re-reading the day")
                    return True
        return False

    def _advance(self, p: DayPlan) -> None:
        p.idx += 1
        p.unknown = 0
        if p.idx < len(p.cands):
            return
        p.idx = 0
        p.passes += 1
        credit_only = p.credit_hits >= len(p.cands)
        p.credit_hits = 0
        if p.existing is not None:
            p.status, p.note = Status.KEPT, "no better choice available; kept existing reservation"
        elif credit_only:
            p.credit_passes += 1
            if p.credit_passes >= 2:
                p.status, p.note = Status.FAILED, "not enough credit for any of your choices"
                log.warning("[%s] not enough credit for any choice - giving up on this day", self._tag(p))
            else:
                self._pause(self.cfg.pass_interval)
        elif p.passes >= self.cfg.max_passes:
            p.status, p.note = Status.FAILED, "every choice refused"
        else:
            log.info("[%s] every choice refused - going around again", self._tag(p))
            self._pause(self.cfg.pass_interval)

    def _step(self, p: DayPlan) -> None:
        cand = p.cands[p.idx]
        p.attempts += 1
        had_cancel = p.existing is not None and self.cfg.policy == "replace"
        items = ([cancel_item(p.info, p.existing, row=1)] if had_cancel else []) + [add_item(p.info, cand, row=2)]
        if self.cfg.dry_run:
            log.info("[%s] DRY-RUN would %s%s @ %s", self._tag(p),
                     "cancel existing and reserve " if had_cancel else "reserve ", cand.food_name, cand.self_name)
            p.status, p.result, p.note = Status.DONE, cand, "dry-run (nothing sent)"
            return
        log.info("[%s] try #%d: %s @ %s (%s)", self._tag(p), p.attempts, cand.food_name, cand.self_name, cand.label)
        try:
            results = self.client.post_reservations(items)
        except LoginError:
            raise
        except (TransportError, SessionExpired) as e:
            self._on_transport_error(p, e)
            return
        except IUTError as e:                         # e.g. HTTP 4xx we could not fix
            log.warning("[%s] refused: %s", self._tag(p), e)
            p.unknown += 1
            if p.unknown > self.cfg.max_unknown_retries:
                self._advance(p)
            else:
                self._pause(self.cfg.backoff_base)
            return
        p.transport_errors = 0
        self._on_results(p, cand, results, had_cancel)

    def _on_transport_error(self, p: DayPlan, err: Exception) -> None:
        p.transport_errors += 1
        log.warning("[%s] request problem (%s) - checking what the server has", self._tag(p), err)
        if self._verify(p) is True:
            return
        n = min(p.transport_errors, 8)
        self._pause(min(self.cfg.backoff_base * 2 ** (n - 1), self.cfg.backoff_max))

    def _on_results(self, p: DayPlan, cand: Choice, results, had_cancel: bool) -> None:
        add = next((r for r in results if r.row == 2), None) \
            or next((r for r in results if r.op == 1 and r.food_id == cand.food_id), None)
        if add is None and not had_cancel and len(results) == 1:
            add = results[0]
        can = next((r for r in results if r.row == 1), None) if had_cancel else None
        outcome = classify_add(add) if add else None
        if had_cancel and cancel_applied(can) and outcome != Outcome.SUCCESS:
            log.warning("[%s] the site cancelled your old reservation although the new one did not go through"
                        " - the day is empty now, I will keep trying", self._tag(p))
            p.existing = None
        if add is None:
            log.warning("[%s] reply had no result for our item: %s", self._tag(p), results)
            self._on_transport_error(p, TransportError("incomplete reply"))
            return
        log.info("[%s] server: code=%s %r", self._tag(p), add.code, add.message)
        if outcome == Outcome.SUCCESS:
            self._mark_done(p, cand, add.reserve_number)
            p.existing = Existing(cand.food_id, cand.food_name, cand.self_id, cand.self_name, cand.price,
                                  add.reserve_id or 0, add.reserve_number)
        elif outcome in (Outcome.FULL, Outcome.NO_CREDIT):
            if outcome == Outcome.NO_CREDIT:
                p.credit_hits += 1
                log.warning("[%s] not enough credit for %s", self._tag(p), cand.food_name)
            else:
                p.credit_passes = 0
            self._advance(p)
        else:
            p.unknown += 1
            if p.unknown > self.cfg.max_unknown_retries:
                log.warning("[%s] refused with an unknown message, moving on: %r", self._tag(p), add.message)
                self._advance(p)
            else:
                self._pause(self.cfg.backoff_base)

    # ---- running --------------------------------------------------------------
    def _step_safe(self, p: DayPlan) -> None:
        try:
            self._step(p)
        except LoginError as e:
            log.error("login failed during the run: %s", e)
            self.stop.set()
            p.status, p.note = Status.FAILED, f"login failed: {e}"
        except Exception:                                     # a bug must never kill the other days
            p.bugs += 1
            log.exception("[%s] unexpected error", self._tag(p))
            if p.bugs >= 20:
                p.status, p.note = Status.FAILED, "too many internal errors"
            self._pause(0.5)

    def _run_plan(self, p: DayPlan) -> None:
        while p.status == Status.PENDING and not self.stop.is_set() and self.clock() < self.t_end:
            self._step_safe(p)

    def run(self) -> List[DayPlan]:
        self._prepare()
        self.t_end = self.clock() + self.cfg.deadline_seconds
        pending = [p for p in self.plans if p.status == Status.PENDING]
        try:
            if self.cfg.parallel and len(pending) > 1:
                with ThreadPoolExecutor(max_workers=len(pending)) as ex:
                    list(ex.map(self._run_plan, pending))
            else:
                while not self.stop.is_set() and self.clock() < self.t_end:
                    todo = [p for p in pending if p.status == Status.PENDING]
                    if not todo:
                        break
                    for p in todo:
                        if self.stop.is_set():
                            break
                        self._step_safe(p)
        except KeyboardInterrupt:
            self.stop.set()
            raise
        for p in self.plans:
            if p.status == Status.PENDING:
                p.status = Status.TIMEOUT
                p.note = "stopped before getting any of your choices"
        return self.plans

    # ---- final truth ----------------------------------------------------------
    def final_check(self, tries: int = 4) -> Dict[str, Optional[Existing]]:
        """Re-read the week from the server and correct our bookkeeping with what is really there."""
        week = None
        for i in range(tries):
            try:
                week = self.client.get_week(1, current_week_start=self.week_start)
                break
            except IUTError as e:
                log.warning("final check attempt %d failed: %s", i + 1, e)
                time.sleep(0.5 * (i + 1))
        actual: Dict[str, Optional[Existing]] = {}
        if week is None:
            return actual
        for p in self.plans:
            slot = week.by_date(p.date)
            ex = slot.existing[0] if slot and slot.existing else None
            actual[p.date] = ex
            if ex and any(c.key == ex.key for c in p.choices) and p.status != Status.DONE:
                c = next(c for c in p.choices if c.key == ex.key)
                if p.status in (Status.FAILED, Status.TIMEOUT, Status.PENDING):
                    self._mark_done(p, c, ex.reserve_number, "found on final check")
        return actual


# --------------------------------------------------------------------------- orchestration
CLOSED_TOKEN = norm("خارج از محدوده")     # "outside the reservation schedule range" (seen before registration opens)
OPEN_TITLE = norm("فعال")                  # "active"


def site_state(week: Optional[Week]) -> str:
    """What the SITE says about the days we reserve: 'open', 'closed' or 'unknown'."""
    if not week:
        return "unknown"
    titles = [norm(s.state_title) for s in week.slots if s.options and s.info.day_id in ALLOWED_DAY_IDS]
    if not titles:
        return "unknown"
    if any(t == OPEN_TITLE for t in titles):
        return "open"
    if all(CLOSED_TOKEN in t for t in titles):
        return "closed"
    return "unknown"


@dataclass
class Timing:
    keepalive_every: float = 30.0      # while waiting: look at the site this often (also keeps the session alive)
    watch_every: float = 20.0
    gate_poll: float = 1.0             # near / after the opening time: look at the site this often
    near_window: float = 180.0
    max_gate_wait: float = 10800.0     # never wait more than 3 h past the opening time for the site to say "open"
    relogin_lead: float = 180.0        # fresh login this long before the opening
    prewarm_lead: float = 45.0         # refresh token / read the week / check credit
    start_early: float = 0.35          # begin slightly before 18:30:00 (retries cover "not open yet")
    menu_poll: float = 0.7


def credit_warning(credit: Optional[int]) -> Optional[str]:
    if credit is not None and credit < CREDIT_WARN_BELOW:
        return (f"WARNING: your credit is {credit:,} which is below {CREDIT_WARN_BELOW:,} - "
                f"you may not be able to reserve the whole week. Top up first!")
    return None


def run_reservation(client: IUTClient, prefs: Preferences, target_ts: float, cfg: EngineConfig,
                    timing: Timing = Timing(), *, now: Callable[[], float] = time.time,
                    sleep: Callable[[float], None] = time.sleep, out: Callable[[str], None] = print,
                    stop: Optional[threading.Event] = None,
                    on_plans: Optional[Callable[[List[DayPlan]], None]] = None
                    ) -> Tuple[List[DayPlan], Dict[str, Optional[Existing]]]:
    """Wait for registration to open, then reserve.

    The clock (`target_ts`) is only a guide. The script also reads the site's own status
    ("outside the reservation schedule range" -> "active") and
      * starts EARLY if the site opens before the configured time,
      * keeps WAITING past the configured time while the site still says it is closed
        (up to `timing.max_gate_wait`), instead of firing requests that are refused,
      * falls back to the clock when the status cannot be understood.
    A dry run never waits for the site."""
    stop = stop or threading.Event()
    start_remaining = target_ts - now()
    relogged = start_remaining <= timing.relogin_lead or getattr(client, "interactive", False)   # no captcha pop-up at the crunch
    next_watch = now()                      # look at the site right away
    last_print = 0.0
    state = "unknown"
    opened_early = False

    def look(timeout=(3.0, 8.0)) -> Tuple[str, Optional[Week]]:
        try:
            w = client.get_week(1, current_week_start=prefs.current_week_start, timeout=timeout)
        except IUTError as e:
            log.debug("site check failed: %s", e)
            return "unknown", None
        return site_state(w), w

    # ---- phase 1: wait (watch the site, log in fresh shortly before) ----------
    while not stop.is_set():
        rem = target_ts - now()
        if rem <= timing.prewarm_lead:
            break
        if rem <= timing.relogin_lead and not relogged:
            relogged = True
            try:
                client.login()
            except LoginError:
                raise
            except IUTError as e:
                log.warning("fresh login failed (%s) - keeping the old session", e)
        elif now() >= next_watch:
            next_watch = now() + timing.keepalive_every
            new_state, _ = look()
            if new_state != state:
                log.info("site status: %s", new_state)
                state = new_state
            if state == "open" and not cfg.dry_run:
                out("  the site is already OPEN - starting now")
                opened_early = True
                break
        if now() - last_print >= (1.0 if rem < 120 else 30.0):
            last_print = now()
            out(f"  waiting for registration to open: {fmt_remaining(rem)}   (site: {state})")
        next_event = (rem - timing.relogin_lead) if (not relogged and rem > timing.relogin_lead) \
            else (rem - timing.prewarm_lead)
        sleep(max(0.01, min(1.0, next_event, max(0.01, next_watch - now()))))
    if stop.is_set():
        return [], {}

    # ---- phase 2: pre-warm ----------------------------------------------------
    out("  pre-warming: checking session, menu, credit ...")
    week: Optional[Week] = None
    for _ in range(3):
        try:
            client.refresh_token()
            week = client.get_week(1, current_week_start=prefs.current_week_start)
            break
        except IUTError as e:
            log.warning("pre-warm problem: %s", e)
            sleep(0.5)
    if week:
        states = sorted({sl.state_title for sl in week.slots if sl.options and sl.state_title})
        if states:
            out('  site status for that week: ' + ' / '.join(fa(x) for x in states))
        state = site_state(week)
    credit = None
    try:
        credit = client.get_credit()
        out(f"  credit: {credit:,}")
    except IUTError as e:
        log.warning("could not read credit: %s", e)
    w = credit_warning(credit)
    if w:
        out("  " + w)
        log.warning(w)
    skew = client.clock_skew()
    if skew is not None and abs(skew) > 3:
        out(f"  WARNING: your clock differs from the server's by about {skew:+.0f}s - sync your PC clock!")

    def plans_from(week_: Optional[Week]) -> List[DayPlan]:
        if week_ and week_.slots and week_.first_date != prefs.week_first and any(s.options for s in week_.slots):
            out(f"  WARNING: saved preferences are for the week of {prefs.week_first}, but the week being "
                f"opened starts {week_.first_date}. Using the DEFAULT order for it.")
            return make_plans(build_preferences(week_, prefs.policy), week_)
        return make_plans(prefs, week_)

    plans = plans_from(week)
    if on_plans:
        on_plans(plans)
    menu_visible = bool(week and any(s.options for s in week.slots))
    if not menu_visible:
        out("  note: next week's menu is not visible yet; I will keep polling for it once the time comes.")

    # ---- phase 3: gate - go when the SITE says open (the clock is only the fallback) ---------
    latest = week
    last_poll, last_print = 0.0, 0.0
    passed_notice = False
    give_up_at = target_ts + timing.max_gate_wait
    while not stop.is_set() and not opened_early:
        t = now()
        if state == "open" and not cfg.dry_run:
            out("  the site says OPEN")
            break
        near = abs(target_ts - t) < timing.near_window or t > target_ts
        if t - last_poll >= (timing.gate_poll if near else timing.watch_every):
            last_poll = t
            new_state, w2 = look((2.0, 4.0))
            if w2 is not None:
                latest = w2
            if new_state != state:
                log.info("site status: %s", new_state)
                out(f"  site status: {new_state}")
                state = new_state
            if state == "open" and not cfg.dry_run:
                out("  the site says OPEN")
                break
        if cfg.dry_run and t >= target_ts - timing.start_early:
            break                                                   # a dry run never waits for the site
        if t >= target_ts - timing.start_early and state != "closed":
            break                                                   # clock says go and the site does not object
        if t >= give_up_at:
            out("  gave up waiting for the site to open; trying anyway")
            break
        if t - last_print >= 5 or (t >= target_ts and not passed_notice):
            last_print = t
            passed_notice = passed_notice or t >= target_ts
            if t < target_ts:
                out(f"  waiting for registration to open: {fmt_remaining(target_ts - t)}   (site: {state})")
            else:
                out(f"  waiting for registration to open: configured time passed {fmt_remaining(t - target_ts)} ago, "
                    f"site still says {state}")
        sleep(0.1 if near else 0.5)
    if stop.is_set():
        return plans, {}

    # ---- phase 4: go ----------------------------------------------------------------
    out("  >>> GO <<<")
    t0 = time.monotonic()
    if not menu_visible:
        while not stop.is_set() and time.monotonic() - t0 < cfg.deadline_seconds:
            try:
                week = client.get_week(1, current_week_start=prefs.current_week_start)
            except IUTError:
                week = None
            if week and any(s.options for s in week.slots):
                latest = week
                break
            sleep(timing.menu_poll)
    if latest is not None and any(sl.options for sl in latest.slots):
        plans = plans_from(latest)                                  # freshest ids / existing reservations
        if on_plans:
            on_plans(plans)
    engine = ReserveEngine(client, plans, cfg, week_start=prefs.current_week_start, stop=stop)
    engine.run()
    actual = engine.final_check()
    return plans, actual
