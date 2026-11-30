"""
iut_api.py - client for the IUT dining reservation site (https://dining.iut.ac.ir)

What the site does (found by inspecting it with Playwright / DevTools):
  * Login is a standard IdentityServer form (username, password, hidden idsrv.xsrf).
  * After login the API needs the session cookies AND an `X-XSRF-Token` header whose
    value is the hidden <input name="__RequestVerificationToken"> on the main page.
  * GET  /api/v0/Reservation?lastdate=<start of current week>&navigation=<0|7|-7>
        -> list of 7 days; each day has Meals[]; lunch is MealId 2.
  * POST /api/v0/Reservation  with a JSON list of items
        -> list of per-item results ({Row, StateCode, StateMessage, ReserveNumber, ...}).
        Reserve = item with Counts=1 / State=0.  Cancel = item with Counts=0 / State=2.
  * GET  /api/v0/Credit -> your balance (a number).

Only the login step needs a real browser; everything else is plain HTTP (fast).
"""
from __future__ import annotations

import email.utils
import json
import logging
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field, fields
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

log = logging.getLogger("iut.api")

BASE_URL = "https://dining.iut.ac.ir"
LUNCH_MEAL_ID = 2
PRICE_TYPE = 2                 # every reservation the site sent used PriceType 2
CREDIT_WARN_BELOW = 1_450_000  # warn when balance (in the site's units) is below this
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)


# --------------------------------------------------------------------------- errors
class IUTError(Exception):
    """Base error."""


class LoginError(IUTError):
    """Wrong credentials / login page not behaving. NEVER retried automatically
    (the site counts failed attempts)."""


class SessionExpired(IUTError):
    """The session cookie is no longer valid."""


class TransportError(IUTError):
    """Timeouts, 5xx, HTML instead of JSON, truncated JSON ... The request may or
    may not have been applied by the server -> verify before blindly retrying."""


# --------------------------------------------------------------------------- text helpers
_FA_MAP = str.maketrans({
    "\u064a": "\u06cc",   # Arabic yeh  -> Persian yeh
    "\u0643": "\u06a9",   # Arabic kaf  -> Persian keheh
    "\u200c": " ",        # zero width non-joiner -> space
    "\u0640": "",         # tatweel
})


def norm(s: Optional[str]) -> str:
    """Normalise Persian text so comparisons don't depend on Arabic/Persian letter variants."""
    return re.sub(r"\s+", " ", (s or "").translate(_FA_MAP)).strip()


def _has(text: str, token: str) -> bool:
    return norm(token) in norm(text)


GENERIC_PAY_PREFIX = "انتخاب و تسویه در محل"     # "choose & settle at the restaurant"
MSG_REGISTERED = "با موفقیت ثبت شد"              # "successfully registered"
MSG_DELETED = "با موفقیت حذف شد"                 # "successfully deleted"
MSG_NO_CHANGE = "بدون تغییر"                     # "no change"
MSG_QUOTA = "بیشتر از میزان برنامه"              # "more than the amount in the meal program" (= full)
MSG_CREDIT = ("اعتبار", "موجودی")                # credit / balance problems

RESTAURANTS: Dict[str, "re.Pattern[str]"] = {
    "asman": re.compile(r"آسمان"),
    "kaj": re.compile(r"کاج"),
    "mah": re.compile(r"(?:^|\s)ماه(?:$|\s)"),
    "shaher": re.compile(r"شاهر"),
    "central": re.compile(r"سلف مرکزی"),
    "nikan": re.compile(r"نیکان"),
}


def restaurant_of(self_name: str) -> Optional[str]:
    n = norm(self_name)
    for key, rx in RESTAURANTS.items():
        if rx.search(n):
            return key
    return None


def is_generic_pay(food_name: str) -> bool:
    return norm(food_name).startswith(norm(GENERIC_PAY_PREFIX))


def is_takeaway(food_name: str) -> bool:
    return "بیرون بر" in norm(food_name)


# --------------------------------------------------------------------------- models
def _from_dict(cls, d: Dict[str, Any]):
    names = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in d.items() if k in names})


@dataclass
class Choice:
    """One food at one restaurant (what we reserve)."""
    food_id: int
    food_name: str
    self_id: int
    self_name: str
    price: int
    yarane: int = 0          # the site's "SobsidPrice"
    label: str = ""          # e.g. "asman/high"

    @property
    def key(self) -> Tuple[int, int]:
        return (self.food_id, self.self_id)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Choice":
        return _from_dict(cls, d)


@dataclass
class Existing:
    """A reservation that already exists on the server."""
    food_id: int
    food_name: str
    self_id: int
    self_name: str
    price: int
    reserve_id: int
    reserve_number: str
    price_type: int = PRICE_TYPE

    @property
    def key(self) -> Tuple[int, int]:
        return (self.food_id, self.self_id)

    @classmethod
    def from_raw(cls, x: Dict[str, Any]) -> "Existing":
        return cls(
            food_id=int(x["FoodId"]), food_name=x.get("FoodName") or "",
            self_id=int(x["SelfId"]), self_name=x.get("SelfName") or "",
            price=int(x.get("Price") or 0), reserve_id=int(x.get("ReserveId") or 0),
            reserve_number=str(x.get("ReserveNumber") or ""),
            price_type=int(x.get("PriceType") or PRICE_TYPE),
        )


@dataclass
class SlotInfo:
    """Identifies one meal on one day (everything needed to build request items)."""
    date: str
    day_id: int
    day_title: str
    meal_row_id: int
    meal_id: int
    meal_name: str
    meal_index: int

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "SlotInfo":
        return _from_dict(cls, d)


@dataclass
class MealSlot:
    info: SlotInfo
    state: int
    state_title: str
    options: List[Choice]
    existing: List[Existing]


@dataclass
class Week:
    first_date: str
    last_date: str
    current_week_start: str   # value to pass as `lastdate` when asking for another week
    slots: List[MealSlot]

    def by_date(self, date: str) -> Optional[MealSlot]:
        for s in self.slots:
            if s.info.date == date:
                return s
        return None


def parse_week(raw: Any, current_week_start: str, meal_id: int = LUNCH_MEAL_ID) -> Week:
    if not isinstance(raw, list) or not raw:
        raise TransportError(f"unexpected week payload: {str(raw)[:120]}")
    slots: List[MealSlot] = []
    for day in raw:
        for idx, meal in enumerate(day.get("Meals") or []):
            if meal.get("MealId") != meal_id:
                continue
            options: List[Choice] = []
            for food in meal.get("FoodMenu") or []:
                for sm in food.get("SelfMenu") or []:
                    options.append(Choice(
                        food_id=int(food["FoodId"]), food_name=food.get("FoodName") or "",
                        self_id=int(sm["SelfId"]), self_name=sm.get("SelfName") or "",
                        price=int(sm.get("ShowPrice") or 0), yarane=int(sm.get("Yarane") or 0),
                    ))
            existing = [Existing.from_raw(x) for x in (meal.get("LastReserved") or [])]
            info = SlotInfo(
                date=day.get("DayDate") or meal.get("Date") or "",
                day_id=int(day.get("DayId") if day.get("DayId") is not None else -1),
                day_title=day.get("DayTitle") or meal.get("DayName") or "",
                meal_row_id=int(meal.get("Id") or 0), meal_id=int(meal["MealId"]),
                meal_name=meal.get("MealName") or "", meal_index=idx,
            )
            slots.append(MealSlot(info, int(meal.get("MealState") or 0),
                                  meal.get("MealStateTitle") or "", options, existing))
    return Week(raw[0].get("DayDate", ""), raw[-1].get("DayDate", ""), current_week_start, slots)


# --------------------------------------------------------------------------- request items / results
def add_item(slot: SlotInfo, c: Choice, row: int = 2) -> Dict[str, Any]:
    """Item that RESERVES `c` (same shape the website's own JS sends)."""
    return {
        "Row": row, "Id": slot.meal_row_id, "Date": slot.date, "MealId": slot.meal_id,
        "FoodId": c.food_id, "FoodName": c.food_name, "SelfId": c.self_id,
        "LastCounts": 0, "Counts": 1, "Price": c.price, "SobsidPrice": c.yarane,
        "PriceType": PRICE_TYPE, "State": 0, "Type": 1, "OP": 1, "OpCategory": 1,
        "Provider": 1, "Saved": 0, "MealName": slot.meal_name, "DayName": slot.day_title,
        "SelfName": c.self_name, "DayIndex": slot.day_id, "MealIndex": slot.meal_index,
    }


def cancel_item(slot: SlotInfo, ex: Existing, row: int = 1) -> Dict[str, Any]:
    """Item that CANCELS an existing reservation."""
    return {
        "Row": row, "Id": slot.meal_row_id, "Date": slot.date, "MealId": slot.meal_id,
        "FoodId": ex.food_id, "FoodName": ex.food_name, "SelfId": ex.self_id,
        "SelfName": ex.self_name, "Counts": 0, "LastCounts": 1, "Price": ex.price,
        "PriceType": ex.price_type, "State": 2, "Type": 1, "TypeTitle": "غذا", "OP": 1,
        "OPTitle": "رزرو غذا اینترنتی", "ReserveNumber": ex.reserve_number,
        "ReserveId": ex.reserve_id, "Provider": 1, "Saved": 0, "MealName": slot.meal_name,
        "DayName": slot.day_title, "DayIndex": slot.day_id, "MealIndex": slot.meal_index,
    }


@dataclass
class ItemResult:
    row: int
    op: Optional[int]
    food_id: Optional[int]
    self_id: Optional[int]
    code: Optional[int]
    message: str
    reserve_number: str
    reserve_id: Optional[int]

    @classmethod
    def from_raw(cls, x: Dict[str, Any]) -> "ItemResult":
        def _i(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                return None
        return cls(row=_i(x.get("Row")) or 0, op=_i(x.get("OP")), food_id=_i(x.get("FoodID")),
                   self_id=_i(x.get("SelfID")), code=_i(x.get("StateCode")),
                   message=str(x.get("StateMessage") or ""),
                   reserve_number=str(x.get("ReserveNumber") or ""), reserve_id=_i(x.get("ID")))


class Outcome(str, Enum):
    SUCCESS = "success"
    FULL = "full"            # quota exhausted -> go to next preference immediately
    NO_CREDIT = "no_credit"  # not enough balance -> go to next preference
    REJECTED = "rejected"    # some other refusal (unknown message) -> retry a little, then move on


def classify_add(r: ItemResult) -> Outcome:
    msg = norm(r.message)
    if r.code == 0 and (r.reserve_number or _has(msg, MSG_REGISTERED)):
        return Outcome.SUCCESS
    if r.reserve_number and _has(msg, MSG_REGISTERED):
        return Outcome.SUCCESS
    if r.code == 12 or _has(msg, MSG_QUOTA):
        return Outcome.FULL
    if any(_has(msg, t) for t in MSG_CREDIT):
        return Outcome.NO_CREDIT
    return Outcome.REJECTED


def cancel_applied(r: Optional[ItemResult]) -> bool:
    return bool(r and (r.code == 4 or _has(r.message, MSG_DELETED)))


# --------------------------------------------------------------------------- login (needs a browser)
def _launch_browser(pw, headless: bool):
    """Prefer the Edge/Chrome already installed on the PC (no extra download).
    Override with env IUT_BROWSER=msedge | chrome | chromium (chromium = Playwright's own build)."""
    pref = os.environ.get("IUT_BROWSER", "").strip().lower()
    order = [pref] if pref else ["msedge", "chrome", "chromium"]
    last: Optional[Exception] = None
    for name in order:
        try:
            if name == "chromium":
                return pw.chromium.launch(headless=headless)
            return pw.chromium.launch(headless=headless, channel=name)
        except Exception as e:                      # not installed -> try the next one
            last = e
            log.debug("browser %s not usable: %s", name, str(e)[:120])
    raise IUTError("No usable browser found. Install Microsoft Edge or Google Chrome, or run: "
                   "python -m playwright install chromium") from last


_SUBMIT_SELECTOR = ('button[type="submit"], input[type="submit"], button:has-text("ورود"), '
                    'input[value*="ورود"], a:has-text("ورود"), button.btn-primary, .btn-primary')


def _dump_login_debug(page) -> str:
    """Write a list of the login page's inputs/buttons (NO field values) to logs/login-debug.txt."""
    try:
        info = page.evaluate("""() => [...document.querySelectorAll('input,button,a,form,select')].map(e => ({
            tag: e.tagName, type: e.type || '', id: e.id || '', name: e.name || '',
            cls: ((e.className && e.className.toString()) || '').slice(0, 60),
            text: (e.tagName === 'INPUT' ? (['submit', 'button'].includes(e.type) ? e.value : '')
                                         : (e.innerText || '')).trim().slice(0, 30),
            visible: !!(e.offsetWidth || e.offsetHeight)}))""")
        d = Path(__file__).resolve().parent / "logs"
        d.mkdir(exist_ok=True)
        p = d / "login-debug.txt"
        p.write_text(f"url: {page.url}\n" + "\n".join(str(x) for x in info), encoding="utf-8")
        return str(p)
    except Exception:
        return ""


def _submit_login(page, PWTimeout) -> None:
    """Click the login button however it is built; fall back to pressing Enter in the password box."""
    try:
        page.locator(_SUBMIT_SELECTOR).first.click(timeout=6000)
    except PWTimeout:
        log.info("no login button matched - pressing Enter instead")
        page.press("#password", "Enter")


def browser_login(username: str, password: str, *, base_url: str = BASE_URL,
                  headless: bool = True, timeout_ms: int = 45_000) -> List[Dict[str, Any]]:
    """Log in with a real (headless) Chromium via Playwright and return the cookies.

    This is the only step that needs a browser: the login is an IdentityServer
    flow that ends in an auto-submitted form, which a browser handles for free.
    """
    try:
        from playwright.sync_api import TimeoutError as PWTimeout
        from playwright.sync_api import sync_playwright
    except ImportError as e:  # pragma: no cover
        raise IUTError("Playwright is not installed: python -m pip install playwright") from e

    with sync_playwright() as pw:
        browser = _launch_browser(pw, headless)
        try:
            ctx = browser.new_context(locale="fa-IR")
            page = ctx.new_page()
            page.set_default_timeout(timeout_ms)
            try:
                page.goto(base_url + "/", wait_until="domcontentloaded")
                page.wait_for_selector("#username")
            except PWTimeout as e:
                raise TransportError(f"login page did not load: {e}") from e
            page.fill("#username", username)
            page.fill("#password", password)
            _submit_login(page, PWTimeout)
            try:
                page.wait_for_url(lambda u: "/identity/" not in u, timeout=timeout_ms)
            except PWTimeout:
                dbg = _dump_login_debug(page)
                raise LoginError("Login did not complete (wrong username/password, or the site is down)."
                                 + (f" Page details saved to {dbg}" if dbg else ""))
            # wait for the session cookie to appear (the OIDC callback may still be running)
            deadline = time.time() + 20
            cookies: List[Dict[str, Any]] = []
            while time.time() < deadline:
                cookies = ctx.cookies()
                if any(c["name"] == "JahangostarSetare" for c in cookies):
                    break
                time.sleep(0.3)
            else:
                raise LoginError("Logged in but no session cookie was issued.")
            return cookies
        finally:
            browser.close()


def interactive_login(username: Optional[str] = None, password: Optional[str] = None, *,
                      base_url: str = BASE_URL, headless: bool = False,
                      timeout_ms: int = 300_000) -> List[Dict[str, Any]]:
    """Open a VISIBLE browser on the login page; the human logs in (solving the captcha) and this
    function returns the session cookies as soon as the login has completed.

    If username/password are given they are typed into the form for convenience, but nothing is
    submitted - the person clicks the login button themselves."""
    try:
        from playwright.sync_api import TimeoutError as PWTimeout
        from playwright.sync_api import sync_playwright
    except ImportError as e:  # pragma: no cover
        raise IUTError("Playwright is not installed: python -m pip install playwright") from e

    with sync_playwright() as pw:
        browser = _launch_browser(pw, headless)
        try:
            ctx = browser.new_context(locale="fa-IR")
            page = ctx.new_page()
            page.set_default_timeout(30_000)
            try:
                page.goto(base_url + "/", wait_until="domcontentloaded")
                page.wait_for_selector("#username", timeout=20_000)
                if username:
                    page.fill("#username", username)
                if password:
                    page.fill("#password", password)
            except PWTimeout:
                pass                                   # let the person continue by hand
            deadline = time.time() + timeout_ms / 1000
            while time.time() < deadline:
                try:
                    if page.is_closed():
                        raise LoginError("The login window was closed before the login finished.")
                    cookies = ctx.cookies()
                    done = any(c["name"] == "JahangostarSetare" for c in cookies) and "/identity/" not in page.url
                except LoginError:
                    raise
                except Exception:                      # window closed / navigating
                    raise LoginError("The login window was closed before the login finished.")
                if done:
                    time.sleep(0.6)                    # let the redirect chain settle
                    return ctx.cookies()
                time.sleep(0.4)
            raise LoginError(f"The login was not completed within {max(1, timeout_ms // 60000)} minutes.")
        finally:
            try:
                browser.close()
            except Exception:
                pass


# --------------------------------------------------------------------------- client
_TOKEN_TAG = re.compile(r"<input[^>]*name=[\"']__RequestVerificationToken[\"'][^>]*>", re.I)
_VALUE_ATTR = re.compile(r"value=[\"']([^\"']+)[\"']", re.I)


class IUTClient:
    def __init__(self, base_url: str = BASE_URL, *, username: Optional[str] = None,
                 password: Optional[str] = None, login_func: Optional[Callable[..., list]] = None,
                 timeout: Tuple[float, float] = (5.0, 20.0), headless: bool = True,
                 interactive: bool = False, notify: Optional[Callable[[str], None]] = None):
        self.base_url = base_url.rstrip("/")
        self.username, self.password = username, password
        self.interactive = interactive          # a person logs in (captcha) in a visible browser
        self.notify = notify                    # called when a person is needed to log in again
        self._login_func = login_func or (interactive_login if interactive else browser_login)
        self.timeout = timeout
        self.headless = headless
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": USER_AGENT, "Accept": "application/json, text/plain, */*",
            "Referer": self.base_url + "/", "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.8",
        })
        self.token: Optional[str] = None
        self._generation = 0
        self._login_lock = threading.RLock()
        self._token_lock = threading.Lock()

    # ---- session -----------------------------------------------------------
    def _install_cookies(self, cookies: List[Dict[str, Any]]) -> None:
        self.s.cookies.clear()
        host = urlparse(self.base_url).hostname or ""
        for c in cookies:
            self.s.cookies.set(c["name"], c["value"], domain=c.get("domain") or host, path=c.get("path") or "/")

    def login(self) -> None:
        """Full login (browser) + fetch the XSRF token. Raises LoginError on bad credentials."""
        if not self.interactive and (not self.username or not self.password):
            raise LoginError("No username/password configured.")
        with self._login_lock:
            log.info("logging in (%s) ...", "manual, with captcha" if self.interactive else self.username)
            if self.interactive and self.notify:
                self.notify("A browser window is opening: please log in there and solve the captcha.")
            cookies = self._login_func(self.username, self.password, base_url=self.base_url,
                                       headless=False if self.interactive else self.headless)
            self._install_cookies(cookies)
            self.refresh_token()
            self._generation += 1
            log.info("login ok")

    def use_cookies(self, cookies: List[Dict[str, Any]]) -> None:
        """Adopt an existing browser session (cookies from Playwright)."""
        self._install_cookies(cookies)
        self.refresh_token()
        self._generation += 1

    def refresh_token(self) -> str:
        """The X-XSRF-Token value lives in a hidden input on the main page."""
        with self._token_lock:
            try:
                r = self.s.get(self.base_url + "/", timeout=self.timeout)
            except requests.exceptions.RequestException as e:
                raise TransportError(f"{type(e).__name__}: {e}") from e
            if "/identity/" in urlparse(r.url).path:
                raise SessionExpired("redirected to the login page")
            if r.status_code >= 500:
                raise TransportError(f"HTTP {r.status_code} on /")
            tag = _TOKEN_TAG.search(r.text)
            m = _VALUE_ATTR.search(tag.group(0)) if tag else None
            if not m:
                raise TransportError("XSRF token not found on the main page")
            self.token = m.group(1)
            self.s.headers["X-XSRF-Token"] = self.token
            return self.token

    def _on_session_expired(self, seen_generation: int) -> None:
        with self._login_lock:
            if self._generation != seen_generation:
                return                      # another thread already logged in again
            if not self.username and not self.interactive:
                raise SessionExpired("session expired and no credentials to log in again")
            log.warning("session expired -> logging in again")
            self.login()

    # ---- low level ---------------------------------------------------------
    @staticmethod
    def _looks_like_login(r: requests.Response) -> bool:
        return "/identity/" in urlparse(r.url).path

    def _request(self, method: str, path: str, *, params=None, data=None, headers=None,
                 timeout=None, _retry_auth: bool = True) -> requests.Response:
        gen = self._generation
        try:
            r = self.s.request(method, self.base_url + path, params=params, data=data,
                               headers=headers, timeout=timeout or self.timeout)
        except requests.exceptions.RequestException as e:
            raise TransportError(f"{type(e).__name__}: {e}") from e
        if r.status_code == 401 or self._looks_like_login(r):
            if not _retry_auth:
                raise SessionExpired(f"{method} {path}")
            self._on_session_expired(gen)
            return self._request(method, path, params=params, data=data, headers=headers,
                                 timeout=timeout, _retry_auth=False)
        if r.status_code in (400, 403) and _retry_auth:
            try:
                self.refresh_token()            # token may have rotated
            except SessionExpired:
                self._on_session_expired(gen)
            return self._request(method, path, params=params, data=data, headers=headers,
                                 timeout=timeout, _retry_auth=False)
        if r.status_code >= 500 or r.status_code in (408, 425, 429):
            raise TransportError(f"HTTP {r.status_code}")
        if r.status_code >= 400:
            raise IUTError(f"HTTP {r.status_code}: {r.text[:150]!r}")
        return r

    @staticmethod
    def _json(r: requests.Response) -> Any:
        try:
            return r.json()
        except ValueError:
            raise TransportError(f"non-JSON reply ({r.headers.get('content-type')}): {r.text[:100]!r}")

    # ---- high level --------------------------------------------------------
    def get_credit(self) -> int:
        data = self._json(self._request("GET", "/api/v0/Credit"))
        if isinstance(data, (int, float)):
            return int(data)
        if isinstance(data, dict):
            for v in data.values():
                if isinstance(v, (int, float)):
                    return int(v)
        if isinstance(data, str) and re.fullmatch(r"-?[\d,]+", data.strip()):
            return int(data.replace(",", ""))
        raise TransportError(f"unexpected credit payload: {str(data)[:80]}")

    def keepalive(self) -> int:
        return self.get_credit()

    def get_week(self, offset: int = 1, current_week_start: Optional[str] = None,
                 timeout: Optional[Tuple[float, float]] = None) -> Week:
        """offset 0 = current week, 1 = next week, -1 = previous week.
        If `current_week_start` is known, only one request is made."""
        if current_week_start is None:
            cur = self._json(self._request("GET", "/api/v0/Reservation",
                                           params={"lastdate": "", "navigation": 0}, timeout=timeout))
            if not isinstance(cur, list) or not cur:
                raise TransportError("empty current-week payload")
            current_week_start = cur[0]["DayDate"]
            if offset == 0:
                return parse_week(cur, current_week_start)
        raw = self._json(self._request(
            "GET", "/api/v0/Reservation",
            params={"lastdate": current_week_start if offset else "", "navigation": 7 * offset},
            timeout=timeout))
        return parse_week(raw, current_week_start)

    def post_reservations(self, items: List[Dict[str, Any]]) -> List[ItemResult]:
        body = json.dumps(items, ensure_ascii=False).encode("utf-8")
        r = self._request("POST", "/api/v0/Reservation", data=body,
                          headers={"Content-Type": "application/json;charset=UTF-8"})
        data = self._json(r)
        if not isinstance(data, list):
            raise TransportError(f"unexpected reply: {str(data)[:120]}")
        return [ItemResult.from_raw(x) for x in data if isinstance(x, dict)]

    def clock_skew(self) -> Optional[float]:
        """Seconds the server clock is ahead of ours (HTTP Date has 1 s resolution)."""
        try:
            t0 = time.time()
            r = self.s.get(self.base_url + "/", timeout=self.timeout)
            t1 = time.time()
            d = r.headers.get("Date")
            if not d:
                return None
            server = email.utils.parsedate_to_datetime(d).timestamp()
            return server - (t0 + t1) / 2
        except Exception:
            return None
