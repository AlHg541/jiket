# IUT dining - terminal UI (100% vibe coded)

```
py tui.py            (or double-click run.bat; Windows Terminal looks best)
```

No new packages: same requirements as before (`requests`, `playwright`, `tzdata`, and optionally
`arabic-reshaper` + `python-bidi` for correct Persian text). The login uses the Edge/Chrome already on your PC.

## Login (the site now has a captcha)

**Manual login (default):** when you start, a browser window (your Edge/Chrome) opens on the site's login page.
Log in there yourself - username, password, captcha, login button. The program continues by itself the moment you
are logged in, takes over that session, and the window closes. No password is needed in `.env` for this mode
(if you have one it is only typed into the form for convenience; nothing is submitted for you).

- Do this a few minutes before the opening, then leave the program running: it checks the site every 20-30 s,
  which also keeps your session alive. It never opens a login window right before the opening on its own.
- If the session dies later, the program rings the terminal bell, writes a line in the log and opens the window
  again - you need to be at the PC for that.
- Main menu: **Log in again** (new browser login now) and **Login mode** (switch to AUTOMATIC, where the script types
  your password from `.env` in a hidden browser - only works while the site has no captcha). The choice is saved in
  `settings.json`. Wrong passwords are never retried automatically in automatic mode.
- Plain command line: `py main.py --manual-login`.

## Screens

- **Main menu** - login, credit (red warning below 1,450,000), time until the next opening.
  1. **Get & adjust preferences** - reads next week's menu, ranks it with your rules, opens the editor.
  2. **Reserve food** - setup screen, then a live screen with a countdown, per-day status and a log.
  3. **Check connection / credit**.
  4. **Log in again** 5. **Login mode** (manual/automatic) 6. **Quit**

## Preferences editor

| Key                | Action                                                                  |
| ------------------ | ----------------------------------------------------------------------- |
| Up / Down          | select a choice                                                         |
| Left / Right / Tab | change day                                                              |
| u / d              | move the choice up / down                                               |
| t                  | move to top                                                             |
| x or Delete        | remove the choice                                                       |
| X                  | skip the whole day                                                      |
| a                  | add a food from that day's menu (inserted below the highlighted one)    |
| r / R              | reset this day / all days to the default order                          |
| p                  | existing reservations: REPLACE (only by something ranked higher) / KEEP |
| s                  | save                                                                    |
| ?                  | help                                                                    |
| Esc or q           | back (asks if there are unsaved changes)                                |

Default order: asman high, kaj high, mah high, shaher high, kaj low, mah low, shaher low, asman low, central self high.

## Reserve screen

`d` LIVE / DRY RUN (dry run sends nothing) - `t` change the opening time (saved in `settings.json`, default
**Monday 20:30 Tehran time**) - `n` start immediately instead of waiting -
`p` days in parallel / one by one - `[` `]` time limit - Enter starts (LIVE asks for confirmation) - Esc goes back.
On the live screen Esc cancels. Keep the window open and the PC awake; the log is also in `logs/tui-*.log`.

**Try it first:** Reserve food -> press `n` and `d` (immediately + dry run) -> Enter.

## How the start time works

The clock is only a guide. While waiting, the script reads the site's own status for next week's meals
("outside the reservation schedule range" -> "active") and:

- starts **early** if the site opens before the configured time,
- keeps **waiting past** the configured time while the site still says it is closed (up to 3 hours), instead of
  sending requests that would be refused,
- falls back to the clock if the status cannot be understood. A dry run never waits for the site.
  So a wrong opening time costs you nothing as long as the program is running and your PC is awake.

## Notes

- Terminal at least 80x24. If the boxes look broken use `py tui.py --ascii`.
- With little credit, days can compete for it when run in parallel; use "one by one" (`p`) so earlier days get the money first.
- A day whose every choice fails for lack of credit is given up on quickly instead of retrying for the whole time limit.
- The plain command-line version still works: `py main.py`.
- Tests: `python -m unittest discover -s tests` (83 tests: fake terminal, mock site, a fake login page with a captcha).
