import logging
import os
import sys
import time
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mock_site as ms                                    # noqa: E402
from engine import (TEHRAN, EngineConfig, ReserveEngine, Status, Timing, credit_warning,  # noqa: E402
                    make_plans, opening_time, run_reservation, site_state)
from iut_api import IUTClient, Outcome, classify_add, ItemResult, norm  # noqa: E402
from prefs import (DayPrefs, apply_command, build_preferences, default_choices, interactive_edit,  # noqa: E402
                   load_preferences, save_preferences, tiered)

logging.getLogger("iut").setLevel(logging.CRITICAL)
PRI = ["asman/high", "kaj/high", "mah/high", "shaher/high", "kaj/low", "mah/low", "shaher/low", "asman/low", "central/high"]
FAST = dict(pass_interval=0.05, backoff_base=0.02, backoff_max=0.1, deadline_seconds=20)


def fid(day, rest, kind):
    return ms.fid(day, rest, kind)


class Base(unittest.TestCase):
    def setUp(self):
        self.site = ms.Site()
        self.srv, self.url = ms.start(self.site)
        self.logins = 0

        def login_func(u, p, **kw):
            self.logins += 1
            self.site.session_valid = True
            return [{"name": "JahangostarSetare", "value": "valid", "domain": "127.0.0.1", "path": "/"}]
        self.client = IUTClient(self.url, username="u", password="p", login_func=login_func, timeout=(1.0, 0.6))
        self.client.login()
        self.week = self.client.get_week(1)
        self.prefs = build_preferences(self.week)

    def tearDown(self):
        self.srv.shutdown()

    def run_engine(self, prefs=None, **cfg):
        c = {**FAST, **cfg}
        plans = make_plans(prefs or self.prefs, self.client.get_week(1, self.week.current_week_start))
        eng = ReserveEngine(self.client, plans, EngineConfig(**c), week_start=self.week.current_week_start)
        eng.run()
        return plans, eng.final_check()


class TestRanking(Base):
    def test_default_order_for_each_day(self):
        for d in self.prefs.days:
            self.assertEqual([c.label for c in d.choices], PRI, d.info.date)

    def test_only_saturday_to_wednesday(self):
        self.assertEqual([d.info.day_id for d in self.prefs.days], [0, 1, 2, 3, 4])

    def test_generic_pay_is_not_in_defaults_but_is_a_tier(self):
        opts = self.prefs.days[0].options
        self.assertIn(("asman", "pay"), tiered(opts))
        self.assertTrue(all("pay" not in c.label for c in self.prefs.days[0].choices))

    def test_missing_restaurant_is_skipped(self):
        day = self.prefs.days[2]
        opts = [o for o in day.options if o.self_id != 5]          # no Asman today
        self.assertEqual([c.label for c in default_choices(opts)], [l for l in PRI if not l.startswith('asman')])

    def test_mah_tiers_use_its_own_prices(self):
        t = tiered(self.prefs.days[0].options)
        self.assertEqual(t[("mah", "high")][0].price, 250000)
        self.assertEqual(t[("mah", "low")][0].price, 50000)

    def test_persian_normalisation(self):
        self.assertEqual(norm("كاج\u200cي"), norm("کاج ی"))


class TestReserve(Base):
    def assert_all(self, plans, actual, labels=None):
        for p in plans:
            self.assertEqual(p.status, Status.DONE, (p.date, p.note))
            self.assertIsNotNone(actual[p.date])
            if labels:
                self.assertEqual(p.result.label, labels[p.date], p.date)

    def test_happy_path_parallel(self):
        plans, actual = self.run_engine()
        self.assert_all(plans, actual, {p.date: "asman/high" for p in plans})
        self.assertEqual(self.site.credit, 3_000_000 - 5 * 350000)

    def test_happy_path_sequential(self):
        plans, actual = self.run_engine(parallel=False)
        self.assert_all(plans, actual, {p.date: "asman/high" for p in plans})

    def test_fallback_when_full(self):
        self.site.full |= {(fid(3, "asman", "high"), 5), (fid(3, "kaj", "high"), 7), (fid(3, "mah", "high"), 12)}
        plans, actual = self.run_engine()
        tue = next(p for p in plans if p.info.day_id == 3)
        self.assertEqual(tue.result.label, "shaher/high")
        self.assertEqual(sum(p.result.label == "asman/high" for p in plans), 4)

    def test_everything_full_gives_up_at_deadline(self):
        for day in self.site.next_week:
            for f in day["Meals"][1]["FoodMenu"]:
                self.site.full.add((f["FoodId"], f["SelfMenu"][0]["SelfId"]))
        plans, actual = self.run_engine(deadline_seconds=1.0)
        self.assertTrue(all(p.status == Status.TIMEOUT for p in plans))
        self.assertTrue(all(v is None for v in actual.values()))

    def test_replace_existing_in_one_request(self):
        self.site.reserve_now("1405/08/26", {"FoodId": 1, "FoodName": "old", "SelfId": 12, "SelfName": "x", "Price": 50000})
        self.site.credit = 3_000_000
        plans, actual = self.run_engine()
        tue = next(p for p in plans if p.date == "1405/08/26")
        self.assertEqual(tue.status, Status.DONE)
        self.assertEqual(actual["1405/08/26"].food_id, fid(3, "asman", "high"))
        first = [b for b in self.site.posts if b[-1]["Date"] == "1405/08/26"][0]
        self.assertEqual([i["Counts"] for i in first], [0, 1])          # cancel + add together

    def test_never_downgrade(self):
        keep = fid(3, "kaj", "high")
        self.site.reserve_now("1405/08/26", {"FoodId": keep, "FoodName": "k", "SelfId": 7, "SelfName": "x", "Price": 350000})
        self.site.full.add((fid(3, "asman", "high"), 5))
        plans, actual = self.run_engine()
        tue = next(p for p in plans if p.date == "1405/08/26")
        self.assertEqual(tue.status, Status.KEPT)
        self.assertEqual(actual["1405/08/26"].food_id, keep)

    def test_existing_top_choice_sends_nothing(self):
        self.site.reserve_now("1405/08/26", {"FoodId": fid(3, "asman", "high"), "FoodName": "a", "SelfId": 5, "SelfName": "x", "Price": 350000})
        n = len(self.site.posts)
        plans, _ = self.run_engine()
        self.assertEqual(next(p for p in plans if p.date == "1405/08/26").status, Status.DONE)
        self.assertFalse(any(b[0]["Date"] == "1405/08/26" for b in self.site.posts[n:]))

    def test_policy_keep(self):
        self.site.reserve_now("1405/08/26", {"FoodId": 1, "FoodName": "old", "SelfId": 12, "SelfName": "x", "Price": 50000})
        plans, actual = self.run_engine(policy="keep")
        self.assertEqual(next(p for p in plans if p.date == "1405/08/26").status, Status.KEPT)
        self.assertEqual(actual["1405/08/26"].food_id, 1)

    def test_site_cancels_old_even_though_new_failed(self):
        self.site.cancel_applies_on_fail = True
        self.site.reserve_now("1405/08/26", {"FoodId": 1, "FoodName": "old", "SelfId": 12, "SelfName": "x", "Price": 50000})
        self.site.full.add((fid(3, "asman", "high"), 5))
        plans, actual = self.run_engine()
        tue = next(p for p in plans if p.date == "1405/08/26")
        self.assertEqual(tue.status, Status.DONE)
        self.assertEqual(tue.result.label, "kaj/high")
        self.assertEqual(actual["1405/08/26"].food_id, fid(3, "kaj", "high"))

    def test_not_enough_credit_moves_to_cheaper_choice(self):
        self.site.credit = 100_000       # only the 50k Mah sandwich is affordable
        plans, actual = self.run_engine(parallel=False, deadline_seconds=3)
        self.assertEqual(plans[0].result.label, "mah/low")

    def test_not_enough_credit_for_anything_stops_early(self):
        self.site.credit = 10_000                      # cannot afford even the 50,000 sandwich
        t0 = time.time()
        plans, actual = self.run_engine(deadline_seconds=30)
        self.assertLess(time.time() - t0, 10)           # gave up instead of hammering for 30 s
        self.assertTrue(all(p.status == Status.FAILED and "credit" in p.note for p in plans))
        self.assertTrue(all(p.attempts <= 2 * 9 + 2 for p in plans))
        self.assertTrue(all(v is None for v in actual.values()))

    def test_unknown_refusal_is_retried_then_skipped(self):
        orig = self.site.process
        calls = {"n": 0}

        def flaky(items):
            if items[-1]["FoodId"] == fid(0, "asman", "high"):
                calls["n"] += 1
                return [self.site.rej(items[-1], 99, "پیام ناشناخته")]
            return orig(items)
        self.site.process = flaky
        plans, _ = self.run_engine()
        self.assertEqual(calls["n"], 3)                                   # 1 try + 2 retries
        self.assertEqual(plans[0].result.label, "kaj/high")

    def test_before_opening_keeps_trying_until_it_opens(self):
        self.site.open_at = time.time() + 1.0
        plans, actual = self.run_engine()
        self.assert_all(plans, actual)

    def test_chaos_never_double_books(self):
        self.site.behaviours = ["503", "html", "lost", "garbage", "slow_apply", "empty", "503", "lost", "html", "garbage"] * 2
        plans, actual = self.run_engine(deadline_seconds=30)
        self.assert_all(plans, actual)
        self.assertEqual(len(self.site.reservations), 5)
        spent = 3_000_000 - self.site.credit
        self.assertEqual(spent, sum(r["Price"] for r in self.site.reservations.values()))

    def test_lost_reply_is_detected_by_reading_the_day(self):
        self.site.behaviours = ["lost"]
        plans, actual = self.run_engine(parallel=False)
        self.assertEqual(plans[0].status, Status.DONE)
        self.assertEqual(len([b for b in self.site.posts if b[0]["Date"] == "1405/08/23"]), 1)   # no re-send

    def test_session_expiry_triggers_relogin(self):
        before = self.logins
        self.site.session_valid = False
        plans, actual = self.run_engine()
        self.assertGreater(self.logins, before)
        self.assert_all(plans, actual)

    def test_dry_run_sends_nothing(self):
        n = len(self.site.posts)
        plans, _ = self.run_engine(dry_run=True)
        self.assertEqual(len(self.site.posts), n)
        self.assertTrue(all(p.status == Status.DONE for p in plans))

    def test_skipped_day(self):
        self.prefs.days[1].choices = []
        plans, actual = self.run_engine()
        self.assertEqual(plans[1].status, Status.SKIPPED)
        self.assertIsNone(actual[plans[1].date])


class TestOrchestration(Base):
    def test_full_run_waits_then_reserves(self):
        out = []
        target = time.time() + 2.5
        self.site.open_at = target
        tm = Timing(keepalive_every=0.5, relogin_lead=2.0, prewarm_lead=1.5, start_early=0.1, gate_poll=0.1,
                    watch_every=0.2, near_window=100)
        before = self.logins
        t0 = time.time()
        plans, actual = run_reservation(self.client, self.prefs, target, EngineConfig(**FAST), tm, out=out.append)
        self.assertGreaterEqual(time.time() - t0, 2.3)
        self.assertEqual(self.logins, before + 1)                    # fresh login before opening
        self.assertTrue(all(a is not None for a in actual.values()))
        self.assertTrue(any("GO" in l for l in out))
        self.assertEqual([x for x in self.site.post_times if x < target - 0.2], [])   # nothing sent while closed

    def test_stale_preferences_fall_back_to_defaults(self):
        self.prefs.week_first = "1405/01/01"
        out = []
        tm = Timing(keepalive_every=5, relogin_lead=0, prewarm_lead=0.5, start_early=0.05)
        plans, actual = run_reservation(self.client, self.prefs, time.time() + 0.8, EngineConfig(**FAST), tm, out=out.append)
        self.assertTrue(any("DEFAULT order" in l for l in out))
        self.assertTrue(all(a is not None for a in actual.values()))

    def test_low_credit_warning_printed(self):
        self.site.credit = 1_000_000
        out = []
        tm = Timing(keepalive_every=5, relogin_lead=0, prewarm_lead=0.5, start_early=0.05)
        run_reservation(self.client, self.prefs, time.time() + 0.8, EngineConfig(**FAST, dry_run=True), tm, out=out.append)
        self.assertTrue(any("WARNING" in l and "credit" in l for l in out))

    def test_manual_login_session_is_not_refreshed_before_the_opening(self):
        c = IUTClient(self.url, interactive=True, login_func=self.client._login_func, timeout=(1.0, 0.6))
        c.login()
        before = self.logins
        target = time.time() + 2.5
        self.site.open_at = target
        tm = Timing(keepalive_every=0.5, relogin_lead=2.0, prewarm_lead=1.5, start_early=0.1, gate_poll=0.1,
                    watch_every=0.2, near_window=100)
        plans, actual = run_reservation(c, self.prefs, target, EngineConfig(**FAST), tm, out=lambda s: None)
        self.assertEqual(self.logins, before)                    # no browser/captcha pop-up at the crunch
        self.assertTrue(all(v is not None for v in actual.values()))

    def test_interactive_client_needs_no_credentials(self):
        c = IUTClient(self.url, interactive=True, login_func=self.client._login_func, timeout=(1.0, 0.6))
        c.login()                                                # no username/password given: fine
        self.assertGreater(c.get_credit(), 0)
        plain = IUTClient(self.url, login_func=self.client._login_func)
        with self.assertRaises(Exception):
            plain.login()                                        # automatic mode still insists on credentials


class TestGate(Base):
    """The script follows the SITE's own open/closed status; the clock is only a fallback."""
    TM = dict(keepalive_every=0.2, watch_every=0.2, gate_poll=0.1, near_window=1000, relogin_lead=0,
              prewarm_lead=0.3, start_early=0.05)

    def go(self, target_in, tm=None, cfg=None, **kw):
        out = []
        t0 = time.time()
        plans, actual = run_reservation(self.client, self.prefs, t0 + target_in, cfg or EngineConfig(**FAST),
                                        tm or Timing(**self.TM), out=out.append, **kw)
        return plans, actual, out, time.time() - t0

    def test_site_state_reading(self):
        self.site.open_at = time.time() + 100
        self.assertEqual(site_state(self.client.get_week(1)), "closed")
        self.site.open_at = 0
        self.assertEqual(site_state(self.client.get_week(1)), "open")
        self.site.state_override = ("وضعیت ناشناخته", 7)
        self.assertEqual(site_state(self.client.get_week(1)), "unknown")
        self.assertEqual(site_state(None), "unknown")

    def test_waits_past_the_configured_time_while_the_site_is_closed(self):
        now = time.time()
        self.site.open_at = now + 3.0                           # the site really opens 2 s AFTER the configured time
        plans, actual, out, took = self.go(1.0)
        self.assertGreaterEqual(took, 2.9)
        self.assertEqual([x for x in self.site.post_times if x < self.site.open_at], [])      # nothing sent while closed
        self.assertTrue(all(a is not None for a in actual.values()))
        self.assertTrue(any("still says closed" in l for l in out))

    def test_starts_early_when_the_site_opens_before_the_configured_time(self):
        self.site.open_at = time.time() + 1.0
        plans, actual, out, took = self.go(60.0)                # configured time is a minute away
        self.assertLess(took, 12)
        self.assertTrue(all(a is not None for a in actual.values()))
        self.assertTrue(any("OPEN" in l for l in out))

    def test_unreadable_status_falls_back_to_the_clock(self):
        self.site.state_override = ("وضعیت ناشناخته", 7)
        plans, actual, out, took = self.go(1.2)
        self.assertGreaterEqual(took, 1.0)
        self.assertTrue(all(a is not None for a in actual.values()))

    def test_dry_run_never_waits_for_the_site(self):
        self.site.open_at = time.time() + 1000
        plans, actual, out, took = self.go(0.0, cfg=EngineConfig(**FAST, dry_run=True))
        self.assertLess(took, 10)
        self.assertTrue(all(p.status == Status.DONE for p in plans))
        self.assertEqual(self.site.posts, [])

    def test_gives_up_waiting_after_max_gate_wait(self):
        self.site.open_at = time.time() + 1000
        tm = Timing(**{**self.TM, "max_gate_wait": 1.0})
        plans, actual, out, took = self.go(0.0, tm=tm, cfg=EngineConfig(**{**FAST, "deadline_seconds": 1.0}))
        self.assertLess(took, 15)
        self.assertTrue(any("gave up waiting" in l for l in out))
        self.assertTrue(all(p.status == Status.TIMEOUT for p in plans))

    def test_stop_event_ends_the_wait(self):
        import threading
        self.site.open_at = time.time() + 1000
        stop = threading.Event()
        threading.Timer(0.6, stop.set).start()
        plans, actual, out, took = self.go(0.0, stop=stop)
        self.assertLess(took, 5)
        self.assertEqual(self.site.posts, [])


class TestSettings(unittest.TestCase):
    def test_parse_and_roundtrip(self):
        from settings import Settings, load_settings, parse_hhmm, save_settings
        self.assertEqual(parse_hhmm("20:30"), (20, 30))
        self.assertEqual(parse_hhmm(" 9.05 "), (9, 5))
        for bad in ("25:00", "20:61", "abc", "20", "20:30:10", ""):
            with self.assertRaises(ValueError):
                parse_hhmm(bad)
        import tempfile
        from pathlib import Path
        p = Path(tempfile.mkdtemp()) / "s.json"
        self.assertEqual(load_settings(p), Settings())                      # missing file -> defaults (Monday 20:30)
        save_settings(Settings(0, 21, 15), p)
        self.assertEqual(load_settings(p), Settings(0, 21, 15))
        p.write_text("not json")
        self.assertEqual(load_settings(p), Settings())                      # corrupt file -> defaults
        p.write_text('{"open_hour": 99}')
        self.assertEqual(load_settings(p), Settings())                      # invalid values -> defaults
        self.assertEqual((Settings().open_hour, Settings().open_minute), (20, 30))
        self.assertEqual(Settings().login_mode, "manual")                        # the site has a captcha now
        p.write_text('{"login_mode": "auto"}')
        self.assertEqual(load_settings(p).login_mode, "auto")
        p.write_text('{"login_mode": "bogus"}')
        self.assertEqual(load_settings(p).login_mode, "manual")


class TestMisc(unittest.TestCase):
    def test_credit_warning_threshold(self):
        self.assertIsNone(credit_warning(1_450_000))
        self.assertIsNotNone(credit_warning(1_449_999))

    def test_opening_time(self):
        def t(y, m, d, hh, mm):
            return datetime(y, m, d, hh, mm, tzinfo=TEHRAN)
        # 2026-11-16 is a Monday. Default opening is Monday 20:30.
        tgt, open_ = opening_time(t(2026, 11, 13, 10, 0))
        self.assertEqual((tgt.weekday(), tgt.hour, tgt.minute, tgt.day, open_), (0, 20, 30, 16, False))
        tgt, open_ = opening_time(t(2026, 11, 16, 9, 0))
        self.assertEqual((tgt.day, open_), (16, False))
        tgt, open_ = opening_time(t(2026, 11, 16, 20, 45))
        self.assertEqual((tgt.day, open_), (16, True))
        tgt, open_ = opening_time(t(2026, 11, 16, 23, 59))
        self.assertEqual((tgt.day, open_), (16, True))                      # still inside the 4 h window
        tgt, open_ = opening_time(t(2026, 11, 17, 8, 0))
        self.assertEqual((tgt.day, open_), (23, False))
        # configurable: the old 18:30 and another weekday
        tgt, open_ = opening_time(t(2026, 11, 16, 18, 45), hour=18, minute=30)
        self.assertEqual((tgt.day, open_), (16, True))
        tgt, open_ = opening_time(t(2026, 11, 16, 23, 59), hour=18, minute=30)
        self.assertEqual((tgt.day, open_), (23, False))
        tgt, _ = opening_time(t(2026, 11, 16, 10, 0), weekday=2, hour=8, minute=0)
        self.assertEqual((tgt.weekday(), tgt.day, tgt.hour), (2, 18, 8))

    def test_classify(self):
        mk = lambda **k: ItemResult(**{"row": 2, "op": 1, "food_id": 1, "self_id": 1, "code": None, "message": "",
                                       "reserve_number": "", "reserve_id": None, **k})
        self.assertEqual(classify_add(mk(code=0, message="با موفقیت ثبت شد", reserve_number="9")), Outcome.SUCCESS)
        self.assertEqual(classify_add(mk(code=12, message=ms.MSG_FULL)), Outcome.FULL)
        self.assertEqual(classify_add(mk(code=None, message="كاربر گرامي اعتبار كافي نيست")), Outcome.NO_CREDIT)
        self.assertEqual(classify_add(mk(code=3, message="???")), Outcome.REJECTED)
        self.assertEqual(classify_add(mk(code=0, message="")), Outcome.REJECTED)   # success needs proof


class TestPrefsEditing(Base):
    def day(self):
        return self.prefs.days[0]

    def test_commands(self):
        d = self.day()
        apply_command(d, "order 2 1")
        self.assertEqual([c.label for c in d.choices], ["kaj/high", "asman/high"])
        apply_command(d, "reset")
        apply_command(d, "up 3")
        self.assertEqual(d.choices[1].label, "mah/high")
        apply_command(d, "down 1")
        self.assertEqual(d.choices[0].label, "mah/high")
        apply_command(d, "del 1 2")
        self.assertEqual(len(d.choices), 7)
        apply_command(d, "reset")
        apply_command(d, "skip")
        self.assertEqual(d.choices, [])
        apply_command(d, "reset")
        n = next(i for i, o in enumerate(d.options, 1) if o.food_id == fid(0, "asman", "pay"))
        apply_command(d, f"add {n} 1")
        self.assertEqual(d.choices[0].label, "asman/pay")
        self.assertEqual(apply_command(d, f"add {n}"), "already in your list")

    def test_bad_input(self):
        for bad in ("order 99", "del x", "add", "frobnicate"):
            with self.assertRaises(ValueError):
                apply_command(self.day(), bad)

    def test_interactive_session_and_file_roundtrip(self):
        script = iter(["1", "order 2 1", "done", "policy", "save"])
        out = []
        saved = interactive_edit(self.prefs, input_fn=lambda _: next(script), out=out.append)
        self.assertTrue(saved)
        self.assertEqual(self.prefs.policy, "keep")
        self.assertEqual(self.prefs.days[0].choices[0].label, "kaj/high")
        self.assertEqual(len(self.prefs.days[0].choices), 2)
        path = os.path.join(os.path.dirname(__file__), "_tmp_prefs.json")
        try:
            save_preferences(self.prefs, path)
            back = load_preferences(path)
            self.assertEqual([c.key for c in back.days[0].choices], [c.key for c in self.prefs.days[0].choices])
            self.assertEqual(back.policy, "keep")
        finally:
            os.path.exists(path) and os.remove(path)

    def test_quit_does_not_save(self):
        script = iter(["quit"])
        self.assertFalse(interactive_edit(self.prefs, input_fn=lambda _: next(script), out=lambda s: None))


class TestRealMenu(unittest.TestCase):
    """Snapshot of the real menu of week 1405/08/23 (fetched from the site, Nikan rows removed)."""

    @staticmethod
    def load():
        from iut_api import parse_week
        days = ["شنبه", "یکشنبه", "دوشنبه", "سه شنبه", "چهارشنبه", "پنج شنبه", "جمعه"]
        by_day = {}
        path = os.path.join(os.path.dirname(__file__), "real_menu_1405_08_23.txt")
        for line in open(path, encoding="utf-8"):
            d, date, mrow, fid_, fname, sid, sname, price, yar = line.rstrip("\n").split("|")
            e = by_day.setdefault(int(d), {"mrow": int(mrow), "foods": {}})
            e["foods"].setdefault(int(fid_), {"FoodId": int(fid_), "FoodName": fname, "SelfMenu": []})["SelfMenu"].append(
                {"SelfId": int(sid), "SelfName": sname, "ShowPrice": int(price), "Yarane": int(yar)})
        raw = []
        for d in range(7):
            info = by_day.get(d)
            lunch = {"Id": info["mrow"] if info else 0, "MealId": 2, "MealName": "ناهار", "MealState": 0,
                     "FoodMenu": list(info["foods"].values()) if info else [], "LastReserved": []}
            raw.append({"DayId": d, "DayDate": f"1405/08/{23 + d}", "DayTitle": days[d],
                        "Meals": [{"MealId": 1, "FoodMenu": [], "LastReserved": []}, lunch]})
        return parse_week(raw, "1405/08/16")

    def test_real_defaults(self):
        prefs = build_preferences(self.load())
        self.assertEqual([d.info.day_id for d in prefs.days], [0, 1, 2, 3, 4])
        labels = [[c.label for c in d.choices] for d in prefs.days]
        full = PRI
        no_asman_low = [l for l in PRI if l != "asman/low"]     # Saturday and Wednesday: Asman has only one normal food
        self.assertEqual(labels, [no_asman_low, full, full, full, no_asman_low])
        names = [d.choices[0].food_name for d in prefs.days]
        self.assertEqual(names, ["چلو مرغ (آسمان)", "چلو کباب کوبیده (آسمان) - تسویه در محل",
                                 "چلو جوجه کباب (آسمان) - تسویه در محل",
                                 "چلو کباب کوبیده (آسمان) - تسویه در محل", "چلو مرغ (آسمان)"])
        self.assertEqual(prefs.days[3].choices[-1].food_name, "چلو خورشت سبزی")       # central self last
        self.assertTrue(all(c.price == 250000 for d in prefs.days for c in d.choices if c.label == "mah/high"))
        self.assertTrue(all("انتخاب و تسویه" not in c.food_name for d in prefs.days for c in d.choices))


if __name__ == "__main__":
    unittest.main(verbosity=2)
