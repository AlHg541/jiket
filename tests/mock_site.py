"""A small fake of dining.iut.ac.ir used to test the client and engine without the real site."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SELFS = {  # key: (SelfId, SelfName)
    "central": (1, "سلف مرکزی (ناهار)"), "nikan": (3, "رستوران مکمل نیکان"),
    "asman": (5, "رستوران مکمل آسمان"), "kaj": (7, "رستوران مکمل کاج"),
    "shaher": (9, "رستوران مکمل شاهر"), "mah": (12, "رستوران مکمل ماه"),
}
DAYS = ["شنبه", "یکشنبه", "دوشنبه", "سه شنبه", "چهارشنبه", "پنج شنبه", "جمعه"]
MSG_FULL = "تعداد انتخاب شده بیشتر از میزان برنامه غذایی می باشد"


def fid(day, rest, kind):  # deterministic food ids
    return day * 100 + list(SELFS).index(rest) * 10 + {"high": 0, "low": 1, "pay": 2}[kind]


def make_week(first_day=23):
    days = []
    for d in range(7):
        date = f"1405/08/{first_day + d:02d}"
        foods = []
        if d <= 4:
            for rest, (sid, sname) in SELFS.items():
                hi, lo = (250000, 50000) if rest == "mah" else (350000, 250000)
                kinds = [("high", hi, f"غذای گران ({rest})"), ("low", lo, f"غذای ارزان ({rest})")]
                if rest != "mah":
                    kinds.append(("pay", 250000, f"انتخاب و تسویه در محل ({rest})"))
                for kind, price, name in kinds:
                    foods.append({"FoodId": fid(d, rest, kind), "FoodName": name, "FoodType": 1, "FoodState": 2,
                                  "SelfMenu": [{"SelfId": sid, "SelfName": sname, "Price": price * 10,
                                                "Yarane": price * 9, "ShowPrice": price, "MaxReserveCount": 40,
                                                "HasDailySale": False}]})
        meal = lambda mid, name, menu: {"Id": 20 + d if mid == 2 else 90 + d, "Date": date, "DayName": DAYS[d],
                                        "MealId": mid, "MealName": name, "MealState": 0, "MealStateTitle": "فعال",
                                        "FoodCountLimit": [], "FoodMenu": menu, "LastReserved": []}
        days.append({"GroupId": 1027, "DayId": d, "DayDate": date, "DayTitle": DAYS[d], "DayState": 0,
                     "DayStateTitle": "فعال", "ActiveDay": False,
                     "Meals": [meal(1, "صبحانه", []), meal(2, "ناهار", foods), meal(3, "شام", [])]})
    return days


class Site:
    def __init__(self, credit=3_000_000):
        self.lock = threading.RLock()
        self.next_week = make_week(23)
        self.cur_week = make_week(16)
        self.credit = credit
        self.full = set()               # (food_id, self_id) that are sold out
        self.session_valid = True
        self.behaviours = []            # consumed one per POST: 503 / html / lost / garbage / slow_apply / empty
        self.open_at = 0.0              # POSTs before this epoch get a "not open" refusal; the menu says 'closed'
        self.state_override = None      # (title, number) to show instead of open/closed
        self.post_times = []
        self.cancel_applies_on_fail = False
        self.reservations = {}          # date -> dict
        self.posts = []                 # log of every POST body
        self.rid = 7_000_000

    # --- helpers
    def food(self, date, food_id):
        for day in self.next_week:
            if day["DayDate"] == date:
                for f in day["Meals"][1]["FoodMenu"]:
                    if f["FoodId"] == food_id:
                        return f
        return None

    def reserve_now(self, date, item):
        self.rid += 1
        self.reservations[date] = {"Id": 2, "FoodId": item["FoodId"], "FoodName": item["FoodName"],
                                   "FoodType": 1, "MealId": 2, "SelfId": item["SelfId"],
                                   "SelfName": item["SelfName"], "Price": item["Price"], "Yarane": 0,
                                   "ReserveState": 2, "PriceType": 2, "Count": 1, "Op": 1,
                                   "ReserveNumber": str(50_000_000 + self.rid), "ReserveId": self.rid}
        self.credit -= item["Price"]
        return self.reservations[date]

    def week_json(self, week, next_week=False):
        out = json.loads(json.dumps(week))
        if next_week:
            if self.state_override:
                title, num = self.state_override
            elif time.time() < self.open_at:
                title, num = "خارج از محدوده برنامه زمانبندی رزرو", 1
            else:
                title, num = "فعال", 0
            for day in out:
                day["Meals"][1]["MealState"], day["Meals"][1]["MealStateTitle"] = num, title
        for day in out:
            r = self.reservations.get(day["DayDate"])
            if r:
                day["Meals"][1]["LastReserved"] = [r]
        return out

    def process(self, items):
        res = []
        by_date = {}
        for it in items:
            by_date.setdefault(it["Date"], []).append(it)
        for date, its in by_date.items():
            add = next((i for i in its if i["Counts"] == 1 and i["State"] == 0), None)
            can = next((i for i in its if i["Counts"] == 0 and i["State"] == 2), None)
            existing = self.reservations.get(date)
            can_res = add_res = None
            if time.time() < self.open_at:
                if add:
                    add_res = self.rej(add, 7, "ثبت رزرو در این زمان امکان پذیر نیست")
                if can:
                    can_res = self.rej(can, 2, "بدون تغییر", op=5)
            elif add and (add["FoodId"], add["SelfId"]) in self.full:
                add_res = self.rej(add, 12, MSG_FULL)
                if can:
                    if self.cancel_applies_on_fail and existing:
                        self.credit += existing["Price"]
                        del self.reservations[date]
                        can_res = self.ok_cancel(can, existing)
                    else:
                        can_res = self.rej(can, 2, "بدون تغییر", op=5)
            elif add and add["Price"] > self.credit + (existing["Price"] if (existing and can) else 0):
                add_res = self.rej(add, 8, "اعتبار شما کافی نمی باشد")
                if can:
                    can_res = self.rej(can, 2, "بدون تغییر", op=5)
            elif add and existing and not can:
                add_res = self.rej(add, 9, "برای این وعده قبلا رزرو انجام شده است")
            else:
                if can and existing:
                    self.credit += existing["Price"]
                    del self.reservations[date]
                    can_res = self.ok_cancel(can, existing)
                if add:
                    r = self.reserve_now(date, add)
                    add_res = {"Row": add["Row"], "ID": r["ReserveId"], "FoodID": add["FoodId"],
                               "SelfID": add["SelfId"], "OP": 1, "StateCode": 0,
                               "StateMessage": "با موفقیت ثبت شد", "ReserveNumber": r["ReserveNumber"]}
            res += [x for x in (can_res, add_res) if x]
        return res

    @staticmethod
    def rej(it, code, msg, op=1):
        return {"Row": it["Row"], "ID": 0, "FoodID": it["FoodId"], "SelfID": it["SelfId"], "OP": op,
                "StateCode": code, "StateMessage": msg, "ReserveNumber": None}

    @staticmethod
    def ok_cancel(it, existing):
        return {"Row": it["Row"], "ID": existing["ReserveId"], "FoodID": it["FoodId"], "SelfID": it["SelfId"],
                "OP": 5, "StateCode": 4, "StateMessage": "با موفقیت حذف شد", "ReserveNumber": ""}


class Handler(BaseHTTPRequestHandler):
    site: Site = None
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", extra=None):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _authed(self):
        return self.site.session_valid and "JahangostarSetare=valid" in (self.headers.get("Cookie") or "")

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/identity/login":
            return self._send(200, "<html>login</html>", "text/html")
        if not self._authed():
            return self._send(302, "", extra={"Location": "/identity/login?signin=x"})
        if u.path == "/":
            return self._send(200, '<html><input name="__RequestVerificationToken" type="hidden" value="TOKEN123" /></html>', "text/html")
        if not self.headers.get("X-XSRF-Token") == "TOKEN123":
            return self._send(403, "forbidden")
        q = parse_qs(u.query, keep_blank_values=True)
        with self.site.lock:
            if u.path == "/api/v0/Credit":
                return self._send(200, str(self.site.credit))
            if u.path == "/api/v0/Reservation":
                nav, last = q.get("navigation", [""])[0], q.get("lastdate", [""])[0]
                if nav == "0":
                    return self._send(200, json.dumps(self.site.week_json(self.site.cur_week), ensure_ascii=False))
                if nav == "7" and last == "1405/08/16":
                    return self._send(200, json.dumps(self.site.week_json(self.site.next_week, True), ensure_ascii=False))
        self._send(404, "nope")

    def do_POST(self):
        if not self._authed():
            return self._send(302, "", extra={"Location": "/identity/login?signin=x"})
        if self.headers.get("X-XSRF-Token") != "TOKEN123":
            return self._send(403, "forbidden")
        items = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
        site = self.site
        with site.lock:
            site.posts.append(items)
            site.post_times.append(time.time())
            beh = site.behaviours.pop(0) if site.behaviours else None
            if beh == "503":
                return self._send(503, "busy")
            if beh == "html":
                return self._send(200, "<html><body>Server Error</body></html>", "text/html")
            result = site.process(items)
        if beh == "lost":
            self.request.close()
            return
        if beh == "garbage":
            return self._send(200, json.dumps(result, ensure_ascii=False)[:20])
        if beh == "slow_apply":
            time.sleep(0.9)
        if beh == "empty":
            return self._send(200, "[]")
        try:
            self._send(200, json.dumps(result, ensure_ascii=False))
        except (BrokenPipeError, ConnectionResetError):
            pass


def start(site):
    Handler.site = site
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"
