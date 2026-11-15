"""
prefs.py - building, editing and storing your food preferences.

Default ranking (your rules), applied separately to every day's lunch:
    1  asman  high price
    2  kaj    high price
    3  mah    high price
    4  shaher high price
    5  kaj low price, then mah low price
    6  shaher low price, then asman low price
    7  central self high price
"high" = the most expensive normal food of that restaurant that day,
"low"  = the cheapest one. The generic "choose & settle at the restaurant"
(انتخاب و تسویه در محل) option is the third kind ("pay"); it is NOT in the
default list, but you can add it by hand in the editor.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple

from iut_api import (Choice, MealSlot, SlotInfo, Week, is_generic_pay, is_takeaway,
                     restaurant_of)

try:                                    # optional: nicer Persian in the console
    import arabic_reshaper
    from bidi.algorithm import get_display

    def fa(s: str) -> str:
        return get_display(arabic_reshaper.reshape(s))
except Exception:                       # pragma: no cover
    def fa(s: str) -> str:
        return s

ALLOWED_DAY_IDS = {0, 1, 2, 3, 4}       # Saturday .. Wednesday
FILE_VERSION = 1

DEFAULT_ORDER: List[List[Tuple[str, str]]] = [
    [("asman", "high")],
    [("kaj", "high")],
    [("mah", "high")],
    [("shaher", "high")],
    [("kaj", "low"), ("mah", "low")],
    [("shaher", "low"), ("asman", "low")],
    [("central", "high")],
]


# --------------------------------------------------------------------------- ranking
def tiered(options: List[Choice]) -> Dict[Tuple[str, str], List[Choice]]:
    """Group a day's options by (restaurant, tier) with tier in high / low / pay."""
    per_rest: Dict[str, List[Choice]] = {}
    for c in options:
        r = restaurant_of(c.self_name)
        if r:
            per_rest.setdefault(r, []).append(c)
    out: Dict[Tuple[str, str], List[Choice]] = {}
    for r, items in per_rest.items():
        normal = [c for c in items if not is_generic_pay(c.food_name) and not is_takeaway(c.food_name)]
        pay = [c for c in items if is_generic_pay(c.food_name)]
        prices = sorted({c.price for c in normal}, reverse=True)
        if prices:
            out[(r, "high")] = [c for c in normal if c.price == prices[0]]
            if len(prices) > 1:
                out[(r, "low")] = [c for c in normal if c.price == prices[-1]]
        if pay:
            out[(r, "pay")] = pay
    return out


def default_choices(options: List[Choice]) -> List[Choice]:
    groups = tiered(options)
    chosen: List[Choice] = []
    seen = set()
    for rank_group in DEFAULT_ORDER:
        for (rest, tier) in rank_group:
            for c in groups.get((rest, tier), []):
                if c.key in seen:
                    continue
                seen.add(c.key)
                chosen.append(Choice(**{**c.to_dict(), "label": f"{rest}/{tier}"}))
    return chosen


def label_for(c: Choice, options: List[Choice]) -> str:
    """Label like 'asman/high' for any option (used when you add things by hand)."""
    for (rest, tier), items in tiered(options).items():
        if any(i.key == c.key for i in items):
            return f"{rest}/{tier}"
    return restaurant_of(c.self_name) or "other"


# --------------------------------------------------------------------------- data
@dataclass
class DayPrefs:
    info: SlotInfo
    choices: List[Choice]
    options: List[Choice]            # the whole menu of that day (for "add")
    existing_text: str = ""          # what is currently reserved, for display only

    def to_dict(self):
        return {"info": self.info.to_dict(), "choices": [c.to_dict() for c in self.choices],
                "options": [c.to_dict() for c in self.options], "existing_text": self.existing_text}

    @classmethod
    def from_dict(cls, d):
        return cls(SlotInfo.from_dict(d["info"]), [Choice.from_dict(c) for c in d["choices"]],
                   [Choice.from_dict(c) for c in d.get("options", [])], d.get("existing_text", ""))


@dataclass
class Preferences:
    week_first: str
    week_last: str
    current_week_start: str
    policy: str = "replace"          # replace | keep   (what to do with reservations that already exist)
    created_at: str = ""
    days: List[DayPrefs] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps({"version": FILE_VERSION, "week_first": self.week_first,
                           "week_last": self.week_last, "current_week_start": self.current_week_start,
                           "policy": self.policy, "created_at": self.created_at,
                           "days": [d.to_dict() for d in self.days]}, ensure_ascii=False, indent=2)

    @classmethod
    def from_json(cls, text: str) -> "Preferences":
        d = json.loads(text)
        return cls(d["week_first"], d["week_last"], d["current_week_start"], d.get("policy", "replace"),
                   d.get("created_at", ""), [DayPrefs.from_dict(x) for x in d["days"]])


def save_preferences(prefs: Preferences, path: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(prefs.to_json())
    os.replace(tmp, path)               # atomic: never leaves a half-written file


def load_preferences(path: str) -> Optional[Preferences]:
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return Preferences.from_json(f.read())


def describe_existing(slot: MealSlot) -> str:
    if not slot.existing:
        return ""
    return ", ".join(f"{e.food_name} @ {e.self_name} ({e.price:,})" for e in slot.existing)


def build_preferences(week: Week, policy: str = "replace") -> Preferences:
    days: List[DayPrefs] = []
    for slot in week.slots:
        if slot.info.day_id not in ALLOWED_DAY_IDS:
            continue
        days.append(DayPrefs(slot.info, default_choices(slot.options), list(slot.options),
                             describe_existing(slot)))
    days.sort(key=lambda d: d.info.day_id)
    return Preferences(week.first_date, week.last_date, week.current_week_start, policy,
                       datetime.now().isoformat(timespec="seconds"), days)


# --------------------------------------------------------------------------- editing
HELP_DAY = """\
  order 3 1 2   new order (use the numbers shown). Anything you leave out is REMOVED.
  up 3 / down 2 move one item one step
  del 2 4       remove items
  menu          show everything on that day's menu
  add 7         add menu item 7 at the end        add 7 2   insert it at position 2
  skip          reserve nothing on this day
  reset         back to the default order
  done          back to the day list"""

HELP_TOP = """\
  1-5           edit that day
  show          show all days again
  policy        toggle what to do if a day already has a reservation (replace / keep)
  reset all     default order for every day
  save          save and quit            quit   quit WITHOUT saving
  help          this text"""


def fmt_choice(i: int, c: Choice) -> str:
    return f"  {i:>2}. [{c.label or '-':<14}] {fa(c.food_name)}  --  {fa(c.self_name)}  --  {c.price:,}"


def render_day(d: DayPrefs, n: int) -> str:
    head = f"Day {n}: {fa(d.info.day_title)} {d.info.date}"
    if d.existing_text:
        head += f"    (currently reserved: {fa(d.existing_text)})"
    if not d.options:
        return head + "\n   (no lunch menu published yet)"
    if not d.choices:
        return head + "\n   (nothing will be reserved)"
    return head + "\n" + "\n".join(fmt_choice(i, c) for i, c in enumerate(d.choices, 1))


def render_all(p: Preferences) -> str:
    out = [f"Week {p.week_first} -> {p.week_last}   |   existing reservations: {p.policy.upper()}", ""]
    out += [render_day(d, i) + "\n" for i, d in enumerate(p.days, 1)]
    return "\n".join(out)


def _nums(tokens: List[str], upper: int) -> List[int]:
    nums = []
    for t in tokens:
        if not t.isdigit() or not (1 <= int(t) <= upper):
            raise ValueError(f"'{t}' is not a number between 1 and {upper}")
        nums.append(int(t))
    return nums


def apply_command(day: DayPrefs, line: str) -> str:
    """Apply one editing command to a day. Returns a short message; raises ValueError on bad input."""
    parts = line.strip().split()
    if not parts:
        return ""
    cmd, args = parts[0].lower(), parts[1:]
    n = len(day.choices)
    if cmd == "order":
        nums = _nums(args, n)
        if not nums:
            raise ValueError("give the new order, e.g.  order 2 1 3")
        seen, new = set(), []
        for k in nums:
            if k not in seen:
                seen.add(k)
                new.append(day.choices[k - 1])
        day.choices = new
        return "reordered"
    if cmd in ("up", "down"):
        (k,) = _nums(args[:1], n)
        j = k - 2 if cmd == "up" else k
        if not (0 <= j < n):
            return "already at the end"
        day.choices[k - 1], day.choices[j] = day.choices[j], day.choices[k - 1]
        return "moved"
    if cmd in ("del", "rm", "remove"):
        drop = set(_nums(args, n))
        day.choices = [c for i, c in enumerate(day.choices, 1) if i not in drop]
        return "removed"
    if cmd == "skip":
        day.choices = []
        return "this day will be skipped"
    if cmd == "menu":
        return "\n".join(fmt_choice(i, Choice(**{**c.to_dict(), "label": label_for(c, day.options)}))
                         for i, c in enumerate(day.options, 1)) or "(empty menu)"
    if cmd == "add":
        if not args:
            raise ValueError("usage: add <menu number> [position]   (see 'menu')")
        (k,) = _nums(args[:1], len(day.options))
        c = day.options[k - 1]
        if any(x.key == c.key for x in day.choices):
            return "already in your list"
        c = Choice(**{**c.to_dict(), "label": label_for(c, day.options)})
        pos = _nums(args[1:2], len(day.choices) + 1)[0] - 1 if len(args) > 1 else len(day.choices)
        day.choices.insert(pos, c)
        return "added"
    if cmd == "reset":
        day.choices = default_choices(day.options)
        return "reset to default"
    raise ValueError(f"unknown command '{cmd}'")


def interactive_edit(p: Preferences, input_fn: Callable[[str], str] = input,
                     out: Callable[[str], None] = print) -> bool:
    """Console editor. Returns True if the user chose to save."""
    out(render_all(p))
    out(HELP_TOP)
    while True:
        line = input_fn("\nedit> ").strip()
        low = line.lower()
        if low in ("", "show"):
            out(render_all(p))
        elif low == "help":
            out(HELP_TOP)
        elif low == "save":
            return True
        elif low in ("quit", "q", "exit"):
            return False
        elif low == "policy":
            p.policy = "keep" if p.policy == "replace" else "replace"
            out(f"existing reservations: {p.policy.upper()}")
        elif low == "reset all":
            for d in p.days:
                d.choices = default_choices(d.options)
            out("all days reset")
        elif low.isdigit() and 1 <= int(low) <= len(p.days):
            _edit_day(p.days[int(low) - 1], int(low), input_fn, out)
        else:
            out("? type a day number, 'show', 'policy', 'save' or 'help'")


def _edit_day(d: DayPrefs, n: int, input_fn, out) -> None:
    out(render_day(d, n))
    out(HELP_DAY)
    while True:
        line = input_fn(f"day {n}> ").strip()
        if line.lower() in ("done", "d", "back", ""):
            return
        if line.lower() == "help":
            out(HELP_DAY)
            continue
        try:
            msg = apply_command(d, line)
        except ValueError as e:
            out(f"  ! {e}")
            continue
        if msg:
            out(f"  {msg}")
        if line.split()[0].lower() != "menu":
            out(render_day(d, n))
