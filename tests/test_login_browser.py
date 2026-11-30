"""Tests browser_login() against a local fake IdentityServer-style login page (needs a Chromium/Edge/Chrome)."""
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import iut_api  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as _p:
        _b = iut_api._launch_browser(_p, True)
        _b.close()
    HAVE_BROWSER = True
except Exception:
    HAVE_BROWSER = False

BUTTONS = {
    "button_no_type": '<button class="btn btn-block">ورود</button>',               # default submit, no type attribute
    "input_button_js": '<input type="button" value="ورود" onclick="document.forms[0].submit()">',
    "link_js": '<a href="#" onclick="document.forms[0].submit();return false">ورود</a>',
    "classic_submit": '<button type="submit">Sign in</button>',
}


CAPTCHA_SCRIPT = """<script>
setInterval(function () {
  var u = document.getElementById('username').value, p = document.getElementById('password').value;
  fetch('/poll?u=' + encodeURIComponent(u) + '&plen=' + p.length).then(function (r) { return r.json(); })
    .then(function (j) { if (j.ok) { location.href = '/home'; } });
}, 250);
</script>"""


class Fake(BaseHTTPRequestHandler):
    variant = "button_no_type"
    solved = False                 # flipped by a test to simulate the person finishing the captcha
    seen = None

    def log_message(self, *a):
        pass

    def _html(self, body, code=200, extra=None):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def page(self, err=""):
        if self.variant == "captcha":
            return ('<html><body dir="rtl"><form method="post" action="/identity/login">'
                    '<input id="username" name="username"><input id="password" name="password" type="password">'
                    '<input id="captcha" name="captcha"><button>ورود</button></form>' + CAPTCHA_SCRIPT + '</body></html>')
        return (f'<html><body dir="rtl"><form method="post" action="/identity/login"><div>{err}</div>'
                f'<input id="username" name="username"><input id="password" name="password" type="password">'
                f'{BUTTONS[self.variant]}</form></body></html>')

    def do_GET(self):
        if self.path.startswith("/poll"):
            from urllib.parse import urlparse
            q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
            Fake.seen = (q.get("u", [""])[0], int(q.get("plen", ["0"])[0]))
            extra = {"Set-Cookie": "JahangostarSetare=valid; Path=/"} if Fake.solved else {}
            data = (b'{"ok": true}' if Fake.solved else b'{"ok": false}')
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path.startswith("/identity/login"):
            return self._html(self.page())
        if self.path.startswith("/home") or self.path == "/#!/UserIndex":
            return self._html("<html>welcome</html>")
        if "JahangostarSetare=valid" in (self.headers.get("Cookie") or ""):
            return self._html("<html>welcome</html>")
        self._html("", 302, {"Location": "/identity/login?signin=abc"})

    def do_POST(self):
        form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        if form.get("username") == ["u1"] and form.get("password") == ["right"]:
            return self._html("", 302, {"Location": "/home", "Set-Cookie": "JahangostarSetare=valid; Path=/"})
        self._html(self.page("wrong"))


@unittest.skipUnless(HAVE_BROWSER, "no browser available")
class TestBrowserLogin(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_each_button_style(self):
        for name in BUTTONS:
            with self.subTest(button=name):
                Fake.variant = name
                cookies = iut_api.browser_login("u1", "right", base_url=self.url, timeout_ms=15000)
                self.assertTrue(any(c["name"] == "JahangostarSetare" for c in cookies))

    def test_wrong_password_is_a_login_error_and_debug_file_has_no_password(self):
        Fake.variant = "button_no_type"
        with self.assertRaises(iut_api.LoginError) as cm:
            iut_api.browser_login("u1", "SECRET-WRONG-PW", base_url=self.url, timeout_ms=4000)
        self.assertIn("login-debug.txt", str(cm.exception))
        path = str(cm.exception).split("saved to ")[1].strip()
        text = open(path, encoding="utf-8").read()
        self.assertNotIn("SECRET-WRONG-PW", text)
        self.assertIn("password", text)

    def test_interactive_login_waits_for_the_person_to_solve_the_captcha(self):
        Fake.variant, Fake.solved, Fake.seen = "captcha", False, None
        threading.Timer(2.0, lambda: setattr(Fake, "solved", True)).start()      # the "person" finishes after 2 s
        t0 = __import__("time").time()
        cookies = iut_api.interactive_login("u1", "right", base_url=self.url, headless=True, timeout_ms=30000)
        self.assertGreaterEqual(__import__("time").time() - t0, 1.5)              # it really waited
        self.assertTrue(any(c["name"] == "JahangostarSetare" for c in cookies))
        self.assertEqual(Fake.seen, ("u1", len("right")))                         # the form was pre-filled for convenience

    def test_interactive_login_without_credentials_leaves_the_form_empty(self):
        Fake.variant, Fake.solved, Fake.seen = "captcha", False, None
        threading.Timer(1.2, lambda: setattr(Fake, "solved", True)).start()
        cookies = iut_api.interactive_login(None, None, base_url=self.url, headless=True, timeout_ms=30000)
        self.assertTrue(cookies)
        self.assertEqual(Fake.seen, ("", 0))

    def test_interactive_login_times_out_cleanly(self):
        Fake.variant, Fake.solved, Fake.seen = "captcha", False, None
        with self.assertRaises(iut_api.LoginError) as cm:
            iut_api.interactive_login("u1", "right", base_url=self.url, headless=True, timeout_ms=2500)
        self.assertIn("not completed", str(cm.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
