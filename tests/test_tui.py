import os
import sys
import tempfile
import time
import unittest
from collections import deque
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from engine import Timing  # noqa: E402
from settings import Settings, load_settings, save_settings  # noqa: E402
from iut_api import LoginError  # noqa: E402
from prefs import build_preferences, load_preferences  # noqa: E402
from test_all import Base  # noqa: E402
from tui import App, save_env  # noqa: E402
from tui_core import TUI, Screen, clip, parse_keys, pad, text_width, wrap  # noqa: E402
from tui_screens import EditorState, editor  # noqa: E402


class FakeTerm:
    """Feeds scripted keys to the UI and records every screen that was drawn.
    Script items: a key name, ("until", predicate) to wait, ("see", text) to assert the current screen."""

    def __init__(self, script, rows=30, cols=100):
        self.script, self.rows, self.cols = list(script), rows, cols
        self.frames = deque(maxlen=500)
        self.polls = 0

    def size(self):
        return self.rows, self.cols

    def draw(self, screen):
        self.frames.append(screen.text())

    def sleep(self, s):
        time.sleep(min(s, 0.005))

    def last(self):
        return self.frames[-1] if self.frames else ""

    def saw(self, text):
        return any(text in f for f in self.frames)

    def read_key(self, timeout):
        while self.script:
            item = self.script[0]
            if isinstance(item, tuple):
                kind, arg = item
                if kind == "see":
                    assert arg in self.last(), f"expected {arg!r} on screen:\n{self.last()}"
                    self.script.pop(0)
                    continue
                if arg():                                  # until
                    self.script.pop(0)
                    continue
                self.polls += 1
                if self.polls > 4000:
                    raise TimeoutError("condition never became true. Screen:\n" + self.last())
                time.sleep(0.01)
                return None
            return self.script.pop(0)
        raise AssertionError("key script exhausted. Last screen:\n" + self.last())


class TestPrimitives(unittest.TestCase):
    def test_parse_keys(self):
        self.assertEqual(parse_keys(b"\x1b[A\x1b[B\x1b[C\x1b[D"), ["up", "down", "right", "left"])
        self.assertEqual(parse_keys(b"\x1b"), ["esc"])
        self.assertEqual(parse_keys(b"\r"), ["enter"])
        self.assertEqual(parse_keys(b"ab\x7f"), ["a", "b", "backspace"])
        self.assertEqual(parse_keys(b"\x1b[3~\x1b[Z"), ["delete", "shift-tab"])
        self.assertEqual(parse_keys(b"\x1b[1;5A"), [])                         # unknown sequence swallowed whole
        self.assertEqual(parse_keys("ا".encode()), ["ا"])                      # utf-8 (Persian)
        self.assertEqual(parse_keys(b"x\x1b[Ay"), ["x", "up", "y"])

    def test_widths(self):
        self.assertEqual(text_width("abc"), 3)
        self.assertEqual(text_width("漢字"), 4)
        self.assertEqual(clip("漢字a", 3), "漢")
        self.assertEqual(text_width(pad("ab", 5)), 5)
        self.assertEqual(wrap("aaa bbb ccc", 7), ["aaa bbb", "ccc"])

    def test_screen_and_render(self):
        s = Screen(3, 10)
        s.fill(0, 0, 3, 10, "box")
        s.put(1, 2, "hi", "sel")
        self.assertEqual(s.row_text(1), "  hi")
        rows = s.render_rows()
        self.assertEqual(len(rows), 3)
        self.assertIn("\x1b[0;1;37;44m", rows[1])          # 'sel' = bold white on blue
        s.put(0, 8, "漢字", "box")                          # wide char at the edge is clipped, not wrapped
        self.assertEqual(len(s.row_text(0)), 9)


class TestDialogs(unittest.TestCase):
    def tui(self, script):
        self.term = FakeTerm(script)
        return TUI(self.term)

    def test_menu(self):
        self.assertEqual(self.tui(["down", "down", "enter"]).menu("T", ["a", "b", "c"]), 2)
        self.assertEqual(self.tui(["up", "enter"]).menu("T", ["a", "b", "c"]), 2)            # wraps
        self.assertIsNone(self.tui(["esc"]).menu("T", ["a", "b"]))
        self.assertEqual(self.tui(["2"]).menu("T", ["a", "b", "c"]), 1)
        self.assertEqual(self.tui(["enter"]).menu("T", ["a", "b"], header=[("Credit 5", "warn")]), 0)
        self.assertTrue(self.term.saw("Credit 5"))

    def test_menu_scrolls(self):
        items = [f"item{i}" for i in range(40)]
        self.assertEqual(self.tui(["end", "enter"]).menu("T", items), 39)
        self.assertTrue(self.term.saw("item39"))

    def test_choose(self):
        self.assertEqual(self.tui(["right", "enter"]).choose("T", ["x"], ("Yes", "No")), 1)
        self.assertEqual(self.tui(["n"]).choose("T", ["x"], ("Yes", "No")), 1)
        self.assertEqual(self.tui(["esc"]).choose("T", ["x"], ("Yes", "No"), escape=0), 0)
        self.assertEqual(self.tui(["tab", "shift-tab", "enter"]).choose("T", ["x"], ("A", "B", "C")), 0)

    def test_input(self):
        self.assertEqual(self.tui(list("abc") + ["backspace", "enter"]).input_box("T", "name"), "ab")
        self.assertEqual(self.tui(list("ac") + ["left", "b", "enter"]).input_box("T", "name"), "abc")
        self.assertIsNone(self.tui(["a", "esc"]).input_box("T", "name"))
        self.assertEqual(self.tui(["ا", "enter"]).input_box("T", "name"), "ا")
        t = self.tui(list("secret") + ["enter"])
        self.assertEqual(t.input_box("T", "pw", password=True), "secret")
        self.assertFalse(self.term.saw("secret"))                  # never displayed
        self.assertTrue(self.term.saw("******"))

    def test_busy_returns_value_and_exception(self):
        t = self.tui([])
        self.assertEqual(t.busy("T", "wait", lambda up: (up("half way"), 42)[1]), (42, None))
        val, exc = t.busy("T", "wait", lambda up: 1 / 0)
        self.assertIsNone(val)
        self.assertIsInstance(exc, ZeroDivisionError)


class TestEditor(Base):
    def test_editing_keys(self):
        ed = EditorState(self.prefs, lambda: 770_000)
        term = FakeTerm(["down", "u", "d", "x", "right", "X", "r", "p", "left", "s"])
        self.assertEqual(editor(TUI(term), ed), "save")
        d0 = ed.prefs.days[0]
        self.assertEqual(len(d0.choices), 8)                                   # one removed
        self.assertEqual(d0.choices[0].label, "asman/high")
        self.assertNotIn("kaj/high", [c.label for c in d0.choices][:1])
        self.assertEqual(len(ed.prefs.days[1].choices), 9)                      # skipped, then reset
        self.assertEqual(ed.prefs.policy, "keep")
        self.assertTrue(ed.dirty)
        self.assertTrue(term.saw("Preferences *"))
        self.assertTrue(term.saw("LOW"))                                        # credit warning shown
        self.assertTrue(term.saw("asman/high"))

    def test_move_and_top_and_add_actions(self):
        ed = EditorState(self.prefs)
        term = FakeTerm(["3", "t", "a"])
        self.assertEqual(editor(TUI(term), ed), "add")
        self.assertEqual(ed.prefs.days[0].choices[0].label, "mah/high")
        for key, action in (("R", "reset_all"), ("?", "help"), ("esc", "quit"), ("q", "quit")):
            self.assertEqual(editor(TUI(FakeTerm([key])), EditorState(self.prefs)), action)

    def test_small_terminal_warns(self):
        term = FakeTerm(["esc"], rows=20, cols=70)
        editor(TUI(term), EditorState(self.prefs))
        self.assertTrue(term.saw("enlarge"))


class AppBase(Base):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.prefs_path = str(Path(self.tmp.name) / "preferences.json")
        self.env_path = Path(self.tmp.name) / ".env"
        os.environ["IUT_USERNAME"], os.environ["IUT_PASSWORD"] = "u", "p"
        self.timing = Timing(keepalive_every=5, relogin_lead=0, prewarm_lead=0.5, start_early=0.05)
        self.mode = "auto"                                   # the older tests exercise the automatic login

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("IUT_USERNAME", None)
        os.environ.pop("IUT_PASSWORD", None)
        super().tearDown()

    def app(self, script):
        self.term = FakeTerm(script)
        save_settings(Settings(login_mode=self.mode), Path(self.tmp.name) / "settings.json")
        return App(TUI(self.term), base_url=self.url, login_func=self.client._login_func,
                   prefs_path=self.prefs_path, env_path=self.env_path, timing=self.timing,
                   settings_path=Path(self.tmp.name) / "settings.json")


class TestFlows(AppBase):
    def test_login_then_check_then_quit(self):
        app = self.app([("see", "IUT dining"), ("until", lambda: app.credit is not None), "3",
                        ("until", lambda: self.term.saw("Connection OK")), ("see", "Days with a lunch menu"),
                        "enter", "6"])
        app.run()
        self.assertEqual(app.username, "u")
        self.assertTrue(self.term.saw("Logged in as u"))

    def test_preferences_flow_edit_and_save(self):
        app = self.app([("until", lambda: app.credit is not None), "1", ("until", lambda: self.term.saw("Preferences")),
                        "down", "u", "s", ("see", "Saved"), "enter", "6"])
        app.run()
        saved = load_preferences(self.prefs_path)
        self.assertEqual(saved.days[0].choices[0].label, "kaj/high")
        self.assertEqual(saved.days[0].choices[1].label, "asman/high")
        self.assertEqual(len(saved.days), 5)

    def test_preferences_flow_unsaved_changes_prompt(self):
        app = self.app([("until", lambda: app.credit is not None), "1", ("until", lambda: self.term.saw("Preferences")),
                        "x", "esc", ("see", "Unsaved changes"), "d", "6"])                 # Discard
        app.run()
        self.assertFalse(os.path.exists(self.prefs_path))

    def test_preferences_flow_add_food_from_menu(self):
        app = self.app([("until", lambda: app.credit is not None), "1", ("until", lambda: self.term.saw("Preferences")),
                        "a", ("see", "Add to Sat"), "down", "down", "down", "enter", "s", "enter", "6"])
        app.run()
        saved = load_preferences(self.prefs_path)
        self.assertEqual(len(saved.days[0].choices), 10)
        self.assertEqual(saved.days[0].choices[1].label.split("/")[0], "nikan")             # last menu item inserted after #1

    def test_saved_preferences_can_be_reloaded(self):
        first = self.app([("until", lambda: first.credit is not None), "1", ("until", lambda: self.term.saw("Preferences")),
                          "t", "down", "down", "t", "s", "enter", "6"])
        first.run()
        before = [c.key for c in load_preferences(self.prefs_path).days[0].choices]
        second = self.app([("until", lambda: second.credit is not None), "1", ("see", "Saved preferences found") if False else
                           ("until", lambda: self.term.saw("Saved preferences found")), "enter",
                           ("until", lambda: self.term.saw("Preferences")), "esc", "6"])
        second.run()
        self.assertEqual(before, [c.key for c in load_preferences(self.prefs_path).days[0].choices])

    def reserve_script(self, app_ref, toggles, extra):
        return [("until", lambda: app_ref[0].credit is not None), "2", ("until", lambda: self.term.saw("Reserve food"))] + \
               toggles + ["enter"] + extra

    def test_reserve_live_end_to_end(self):
        from prefs import save_preferences
        save_preferences(self.prefs, self.prefs_path)
        ref = [None]
        script = self.reserve_script(ref, ["n"], ["s", ("until", lambda: self.term.saw("Status: finished")), "enter",
                                                  ("until", lambda: self.term.saw("days reserved")),
                                                  ("see", "5/5 days reserved"), "enter", "6"])
        ref[0] = app = self.app(script)
        app.run()
        self.assertEqual(len(self.site.reservations), 5)
        self.assertTrue(self.term.saw("LIVE"))

    def test_reserve_dry_run_sends_nothing(self):
        from prefs import save_preferences
        save_preferences(self.prefs, self.prefs_path)
        ref = [None]
        script = self.reserve_script(ref, ["n", "d"], [("until", lambda: self.term.saw("Status: finished")), "enter",
                                                       ("until", lambda: self.term.saw("dry run")), "enter", "6"])
        ref[0] = app = self.app(script)
        n = len(self.site.posts)
        app.run()
        self.assertEqual(len(self.site.posts), n)
        self.assertEqual(self.site.reservations, {})

    def test_reserve_confirm_can_be_declined(self):
        from prefs import save_preferences
        save_preferences(self.prefs, self.prefs_path)
        ref = [None]
        script = self.reserve_script(ref, ["n"], [("see", "Start the LIVE reservation"), "b", "esc", "6"])
        ref[0] = app = self.app(script)
        app.run()
        self.assertEqual(self.site.posts, [])

    def test_reserve_without_preferences_explains(self):
        app = self.app([("until", lambda: app.credit is not None), "2", ("see", "No preferences"), "enter", "6"])
        app.run()

    def test_reserve_cancel_while_waiting(self):
        from prefs import save_preferences
        save_preferences(self.prefs, self.prefs_path)
        self.timing = Timing(keepalive_every=5, relogin_lead=0, prewarm_lead=0.5, start_early=0.05)
        ref = [None]
        # no 'n': the site is closed, so the run waits for it -> we cancel from the live screen
        self.site.open_at = time.time() + 1000
        script = self.reserve_script(ref, [], ["s", ("until", lambda: self.term.saw("waiting for registration")),
                                               "esc", ("see", "Stop the reservation run?"), "s",
                                               ("until", lambda: self.term.saw("Status: cancelled")), "enter",
                                               ("until", lambda: self.term.saw("Cancelled")), "enter", "6"])
        ref[0] = app = self.app(script)
        app.run()
        self.assertEqual(self.site.posts, [])

    def test_opening_time_can_be_changed_and_is_saved(self):
        from prefs import save_preferences
        import json
        save_preferences(self.prefs, self.prefs_path)
        ref = [None]
        script = self.reserve_script_noenter(ref) + ["t", ("see", "Opening time")] + ["backspace"] * 5 + list("21:15") + \
                 ["enter", ("see", "Reserve food"), "esc", "6"]
        ref[0] = app = self.app(script)
        app.run()
        saved = json.loads((Path(self.tmp.name) / "settings.json").read_text())
        self.assertEqual((saved["open_hour"], saved["open_minute"]), (21, 15))

    def test_invalid_opening_time_is_rejected(self):
        from prefs import save_preferences
        save_preferences(self.prefs, self.prefs_path)
        ref = [None]
        script = self.reserve_script_noenter(ref) + ["t"] + ["backspace"] * 5 + list("99:99") + \
                 ["enter", ("see", "Hours are 0-23"), "enter", "esc", "6"]
        ref[0] = app = self.app(script)
        app.run()
        saved = load_settings(Path(self.tmp.name) / "settings.json")
        self.assertEqual((saved.open_hour, saved.open_minute), (20, 30))        # unchanged

    def reserve_script_noenter(self, app_ref):
        return [("until", lambda: app_ref[0].credit is not None), "2", ("until", lambda: self.term.saw("Reserve food"))]


class TestManualLogin(AppBase):
    """Login with a captcha: a person logs in in a visible browser window."""

    def setUp(self):
        super().setUp()
        self.mode = "manual"
        for k in ("IUT_USERNAME", "IUT_PASSWORD"):
            os.environ.pop(k, None)                          # manual login needs no credentials at all

    def settings_file(self):
        return load_settings(Path(self.tmp.name) / "settings.json")

    def test_needs_no_credentials_and_explains_what_to_do(self):
        app = self.app([])
        self.assertTrue(app.login_flow())
        self.assertTrue(app.client.interactive)
        self.assertTrue(self.term.saw("A browser window has opened"))
        self.assertTrue(self.term.saw("captcha"))

    def test_failure_offers_to_try_again(self):
        calls = {"n": 0}
        real = self.client._login_func

        def flaky(u, p, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise LoginError("The login window was closed before the login finished.")
            return real(u, p, **kw)
        app = self.app([("until", lambda: self.term.saw("Login did not finish")), "enter",
                        ("see", "Open the login window again?"), "t"])
        app.login_func = flaky
        self.assertTrue(app.login_flow())
        self.assertEqual(calls["n"], 2)

    def test_failure_can_quit(self):
        def closed(u, p, **kw):
            raise LoginError("The login window was closed before the login finished.")
        app = self.app([("until", lambda: self.term.saw("Login did not finish")), "enter", "q"])
        app.login_func = closed
        self.assertFalse(app.login_flow())

    def test_menu_can_switch_login_mode(self):
        app = self.app([("until", lambda: app.credit is not None), ("see", "MANUAL"), "5", ("see", "AUTOMATIC"), "enter",
                        ("see", "AUTOMATIC"), "6"])
        app.run()
        self.assertEqual(self.settings_file().login_mode, "auto")

    def test_menu_can_log_in_again(self):
        before = self.logins
        app = self.app([("until", lambda: app.credit is not None), "4", ("until", lambda: self.term.saw("logged in again")),
                        "enter", "6"])
        app.run()
        self.assertEqual(self.logins, before + 2)                # the app's own first login + 'log in again'

    def test_person_is_asked_when_the_session_dies_during_a_run(self):
        from prefs import save_preferences
        save_preferences(self.prefs, self.prefs_path)
        ref, notes = [None], []
        script = [("until", lambda: ref[0].credit is not None), "2", ("until", lambda: self.term.saw("Reserve food")),
                  "n", "enter", "s", ("until", lambda: self.term.saw("Status: finished")), "enter",
                  ("until", lambda: self.term.saw("days reserved")), "enter", "6"]
        ref[0] = app = self.app(script)
        orig = app.notify
        app.notify = lambda m: (notes.append(m), orig(m))
        self.site.session_valid = False                       # the session dies right after login
        app.run()
        self.assertTrue(any("browser window" in n for n in notes))
        self.assertEqual(len(self.site.reservations), 5)       # and the run still completed after logging in again


class TestLoginFlows(AppBase):
    def test_wrong_password_shows_error_and_quits(self):
        def bad(u, p, **kw):
            raise LoginError("Login did not complete (wrong username/password, or the site is down).")
        app = self.app([("see", "Logging in") if False else ("until", lambda: self.term.saw("Login failed")),
                        "enter", ("see", "Enter the login again?"), "q"])
        app.login_func = bad
        self.assertFalse(app.login_flow())

    def test_asks_for_credentials_and_offers_to_save(self):
        os.environ.pop("IUT_USERNAME"), os.environ.pop("IUT_PASSWORD")
        app = self.app(list("u1") + ["enter"] + list("pw") + ["enter", ("until", lambda: self.term.saw("Save login?")), "y"])
        self.assertTrue(app.login_flow())
        self.assertEqual(app.username, "u1")
        text = self.env_path.read_text()
        self.assertIn("IUT_USERNAME=u1", text)
        self.assertIn("IUT_PASSWORD=pw", text)

    def test_escape_at_credentials_quits(self):
        os.environ.pop("IUT_USERNAME"), os.environ.pop("IUT_PASSWORD")
        self.assertFalse(self.app(["esc"]).login_flow())

    def test_save_env_keeps_other_lines(self):
        p = Path(self.tmp.name) / "x.env"
        p.write_text("# comment\nIUT_USERNAME=old\nOTHER=1\n")
        save_env("new", "pw", p)
        self.assertEqual(p.read_text(), "# comment\nIUT_USERNAME=new\nOTHER=1\nIUT_PASSWORD=pw\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
