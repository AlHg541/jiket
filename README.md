# IUT dining - API client + Monday-18:30 auto-reservation

## Setup (once)
```
pip install -r requirements.txt
playwright install chromium
copy .env.example .env        (Windows)   |   cp .env.example .env   (Linux/Mac)
```
Then open `.env` and put your dining-site **username and password** there. That is the
only place credentials go. They are read locally and sent only to dining.iut.ac.ir.

First run: `python main.py check` - logs in, prints your credit and next week's menu status.

## Use
`python main.py` opens a menu:

| Option | What it does |
|---|---|
| **1** Get & adjust preferences | Reads next week's lunch menu, ranks it with your rules, lets you edit, saves `preferences.json`. Warns if credit < 1,450,000. |
| **2** Reserve food | Logs in immediately (so a typo shows up now, not at 18:29), waits for Monday 18:30 Tehran time, then reserves Sat-Wed lunches in your order. |
| **0** Test login | Same as `check`. |

Shortcuts: `python main.py prefs`, `python main.py reserve`.
Useful flags for `reserve`: `--dry-run` (do everything except send reservations),
`--now` (start immediately), `--at "2026-11-16 18:30:00"` (Tehran time),
`--sequential` (one day at a time), `--deadline 15` (minutes to keep trying).

**Try it safely first:** `python main.py reserve --now --dry-run`.

## Default ranking (per day)
1 asman high - 2 kaj high - 3 mah high - 4 shaher high - 5 kaj low, then mah low -
6 shaher low, then asman low - 7 central self high.
"high" = most expensive normal food of that restaurant that day, "low" = cheapest.
The generic "انتخاب و تسویه در محل" option is a separate "pay" tier: not in the defaults, but you can add it.

### Editor commands (inside a day)
`order 3 1 2` (omitted items are removed) - `up 3` / `down 2` - `del 2 4` - `menu` (everything on that day's menu) -
`add 7` / `add 7 2` - `skip` - `reset` - `done`. At the top level: day number, `policy`, `reset all`, `save`, `quit`.

## How reservation behaves
* Waits with keep-alive pings, does a fresh login 3 min before, pre-warms 45 s before (token, menu, credit, clock check), starts 0.35 s early.
* "Full" (StateCode 12) -> next preference instantly. Not enough credit -> next preference.
* Timeouts, 5xx, HTML pages, broken JSON, lost replies -> asks the server what the day looks like **before** retrying, so nothing is double-booked.
* Existing reservation: replaced only by something you ranked higher (cancel+add in one request). `policy keep` leaves existing ones alone.
* Gives up after `--deadline` minutes; the final result is read back from the server and printed.
* Logs: `logs/reserve-*.log` (every server message). Send me that file if something misbehaves.

## Tests
`python -m unittest discover -s tests` - 33 tests against a mock of the site (failures injected: 503, HTML, lost replies, expired session, sold-out foods...).
