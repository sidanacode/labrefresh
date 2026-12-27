# labrefresh

Training labs (Databricks Academy / Partner Academy labs hosted on Vocareum) expire after a
few hours. If you use the lab's **AI Gateway** as the backend for Claude Code, every expiry
means repeating the same click-path by hand:

> open the course → open the lab lesson → *Retake the lesson* → wait for the workspace URL →
> **AI Gateway** → **Unity Gateway** → the model's page → *cURL* tab → *Generate Access Token*
> → dig the (masked) key out → paste it into `~/.claude/settings.json`

This script does all of that in about a minute and a half, without a browser window in your face.

---

## What you need

- **Python 3.9+**
- A course whose lab you are enrolled in and allowed to relaunch
- A Databricks workspace whose **Unity Gateway** serves your model (e.g. `system.ai.claude-opus-5-5`)

## Setup (once)

From this folder. This creates `.venv`, installs Chromium, copies `config.example.json`
to `config.json` when you don't already have one, and schedules a refresh every 3 hours.
On Mac the schedule checks every 15 minutes whether one is due.

Mac:

```bash
./setup.sh
```

`REFRESH_HOURS=2 ./setup.sh` changes the gap. `./setup.sh --uninstall` removes only the schedule.

Windows, in PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1
```

`$env:REFRESH_HOURS=2; .\setup.ps1` changes the gap. `.\setup.ps1 -Uninstall` removes only the schedule. Python has to be on PATH (`py` or `python`).

With `auto_course` left on, the refresh uses an enrolled course that has a lab. An ETL
lab is preferred. If you are not already in one, it enrolls you in a free ETL course
from the catalog that has a lab. Paid courses are left alone. Set `lesson_url` and
`"auto_course": false` only when you want one specific lesson.

Then sign in once.

Mac: `./labrefresh --login`

Windows: `.\labrefresh.cmd --login`

A browser window opens. Sign in normally — **including any SSO redirect or emailed one-time
code**. A few seconds after you are signed in, the script closes the window, saves the
session, and goes straight on to a full refresh — no second command needed. (Use
`--login-only` if you just want to sign in.) It decides you are done by watching
for the LMS session cookie rather than by reading the page, because SSO can hand you back on
any page and none of them reliably say "signed in". Your session is saved in
`browser-profile/`, so later runs need no password.

> **Closing the browser window once you have signed in is fine** — the cookie has already been
> written, so the script carries on with the refresh. Ctrl+C at the sign-in step works the
> same way.

## Everyday use

Double-click instead of typing a command. The first click sets up if needed, then signs in and refreshes. Later clicks sign in only when the saved session has expired.

- Mac: `Labrefresh.app` in this folder. A shortcut is also on your Desktop. Drag the app to the Dock if you want it there.
- Windows: `Labrefresh.bat`

Mac from a terminal: `./labrefresh`

Windows from a terminal: `.\labrefresh.cmd`

No restart is needed: running Claude Code sessions move to the new lab and keep their
conversation. The one exception is a session started while `settings.json` still had
`CLAUDE_CODE_USE_GATEWAY` (written by older versions of this script). Restart that once.

## Refresh before the lab expires

A success waits 3 hours. A failed attempt is tried again after 20 minutes, not at the
next 15-minute check. An early check
reads two local files and nothing else. Runs you start yourself ignore both times.
Output goes to `debug/refresh.log`. A failed run raises a notification — usually because the
Partner Academy sign-in expired, which still needs a `--login` run. On Windows the task is
named `labrefresh` and runs when you are logged in, including after the machine wakes.

A Claude Code hook is the wrong trigger: it only runs when Claude starts, so a lab can die
during a long session.

## Sharing

Share the git checkout, not a zip of this folder. Each person runs `./setup.sh` or
`.\setup.ps1` and signs in with their own account. These stay on the machine that created
them and are gitignored:

- `config.json` — their lesson URL
- `browser-profile/` — their signed-in session
- `.last-refresh`, `.venv/`, `debug/`

### Other commands

On Windows, use `.\labrefresh.cmd` with the same flags.

| Command | What it does |
| --- | --- |
| `./labrefresh --check` | Says whether your saved sign-in is still valid |
| `./labrefresh --login` | Sign in again after the session expires (observed: within a day), then refresh |
| `./labrefresh --login-only` | Sign in again without refreshing |
| `./labrefresh --dry-run` | Runs everything, prints the config, writes nothing |
| `./labrefresh --headed` | Shows the browser so you can watch it work |
| `./labrefresh --gateway-only https://dbc-xxxx.cloud.databricks.com` | Skips the course; just mints a key for a workspace you already have |
| `./labrefresh --if-older-than 3` | Refreshes only when the last success is older than 3 hours. A failed attempt waits 20 minutes |

## Configuration

| Key | Meaning |
| --- | --- |
| `auto_course` | When true (the default), pick a course with a lab. Enrolls in a free ETL course when you are not already in one. |
| `lesson_url` | Used when `auto_course` is false, and as a fallback if no enrolled lab is found. The chosen lesson is written back here. |
| `lesson_match` | Text identifying the lab lesson in the syllabus list. Default `"Lab Environment"`. Change it if your lesson is named differently. |
| `model` | Full Unity Catalog name of the model, e.g. `system.ai.claude-opus-5-5` (the copy icon next to the name on its Unity Gateway page). It also picks the page: `<workspace>/explore/model-services/system/ai/claude-opus-5-5`. |
| `settings_path` | File to update. Default `~/.claude/settings.json`. |
| `profile_dir` | Where the browser session is stored. |
| `lab_wait_seconds` | How long to wait for the workspace URL. Raise it if your lab is slow. |
| `cookie_choice` | Which cookie-banner button to click, `"Reject All"` or `"Accept All"`. |
| `extra_env` | Extra environment keys merged into the settings file. |

The script only replaces the keys it manages (`apiKeyHelper`, and in `env`:
`ANTHROPIC_MODEL`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_CUSTOM_HEADERS`, a blank
`ANTHROPIC_AUTH_TOKEN`, and `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` when you have not set
it) plus anything in `extra_env`, and removes
`CLAUDE_CODE_USE_GATEWAY`. It stops if you already have a different `apiKeyHelper`.
Your other settings are preserved, and the previous file is kept as `settings.json.bak`.

The key itself is stored with its gateway URL in `labrefresh-key` next to the settings
file, readable only by you. Claude Code gets it through
[`apiKeyHelper`](https://code.claude.com/docs/en/settings-reference#apikeyhelper), which
it re-runs every five minutes and after a `401` or `403`. The helper is a copy of
`key_helper.py` placed beside the key. It releases the key only when `ANTHROPIC_BASE_URL` is
that gateway and no project settings file above the working folder points elsewhere. That
guards against sending the key to the wrong host by accident. It cannot stop a project you
trust, which can run commands as you.

## How it works

1. Starts Chromium with your saved profile, so it is already signed in.
2. Opens the lesson, dismisses the cookie banner.
3. Clicks the lab lesson **in the syllabus** — the *Retake the lesson* button does not exist
   until that lesson is selected.
4. Clicks **Retake the lesson**, which opens the lab provider in a new tab.
5. Scans every open tab for a `https://dbc-....cloud.databricks.com` address, so it continues
   the moment the lab is ready instead of sleeping a fixed time. The lab page also references
   its **data plane** (`dbc-dp-<digits>.cloud.databricks.com`), which looks almost identical
   but is not a workspace — the pattern excludes that prefix deliberately.
6. Signs in to that workspace by opening the lab panel's **Databricks Workspace** link
   (`labs.vocareum.com/idp/databricks.php?id=...`) in its own tab, and waits for the
   workspace to set a *new* session cookie. The lab also signs in inside its panel iframe, but
   that iframe is cross-site, so its cookie never reaches a normal tab (headless Chromium
   blocks it outright). And the profile keeps an old `DBAUTH` cookie from earlier labs on the
   same host, which is why only a cookie that changes during this run counts.
7. Opens the model's Unity Gateway page
   (`<workspace>/explore/model-services/system/ai/<model>`), switches to the **cURL** tab and
   clicks **Generate Access Token**. The UI only ever shows that key masked (`dapi•••dd16`, no
   reveal button), so the script reads it from the response of the page's own
   `POST /ajax-api/2.0/token/create` call instead of from the screen. (The *Coding agents* tab
   is skipped: it now only offers the OAuth-based `ug` CLI, which needs no key.)
   If the button cannot be found, the script makes that same API call itself, authenticated
   with the browser session and the page's CSRF header; as a last resort it uses the snippet's
   copy button and reads the clipboard (this overwrites your clipboard).
8. Sends one tiny request to the gateway to prove the key works.
9. Writes the key file, then the settings file, both atomically, keeping a `.bak` of the
   old settings.

Sign-in is deliberately *not* automated: SSO plus an emailed one-time code cannot be scripted
safely, and no password is ever stored. You sign in by hand, and the saved cookies cover every
run until the LMS expires them — in practice under a day, so expect to re-run `--login` often.

## Security

- **`browser-profile/` is a credential.** It holds your signed-in session. Never commit,
  copy, or share it. Anyone with that folder is you, on those sites.
- **`debug/` can contain live API keys.** The script writes screenshots there only when a step
  fails, and clears the previous run's screenshots when a new refresh starts. Delete them
  yourself once you have fixed the problem.
- The API key is masked in all normal output, and in `--dry-run` output.
- `labrefresh-key` (next to your settings file) holds the live API key and the previous one.
- Everything stays on your machine; nothing is uploaded anywhere.

Both folders are already in `.gitignore`.

## Troubleshooting

**`ERROR: Session expired. Run: ./labrefresh --login`**
Expected. The LMS session has been seen to expire overnight, so treat `--login` as a routine
step rather than a rare one. `--check` tells you in ~15s whether you need it.

**`ERROR: No saved sign-in found in ...`**
This folder has no `browser-profile/` yet — you either haven't run `--login`, or you copied the
script without the profile. Run `--login`.

**`Could not find a syllabus entry matching 'Lab Environment'`**
Your lab lesson has a different name. Set `lesson_match` to a distinctive part of its title as
shown in the syllabus.

**`Could not get an access token from Unity Gateway`**
The button, the token API, and the copy button all failed. Check that `model` is the exact
name shown on the model's page, then run with `--headed` to watch, and check `debug/`.
A `token API answered HTTP 403` line means the workspace forbids personal access tokens.

**`The lab never signed in to its workspace`**
Opening the lab's **Databricks Workspace** link did not produce a new workspace session, so the
gateway would only show a login page. Retry, or run `--headed` to watch. Clicking *Continue
with SSO* on the workspace login page does not help: Vocareum answers a sign-in started from
the workspace side with "No workspace found" — it only accepts the sign-in started from the lab
panel's link.

**`The workspace showed its login page instead of Unity Gateway`**
With `--gateway-only`, the saved workspace session has expired — run without
`--gateway-only` so the lab signs you in again. Without it, retry.

**`No workspace URL after ...s`**
The lab was still provisioning. Raise `lab_wait_seconds`, or just run it again.

**`... is not a workspace - Databricks answered 'No workspace found'`**
The workspace URL was misread — almost always the lab's data-plane host
(`dbc-dp-<digits>.cloud.databricks.com`) being picked up instead of the workspace itself. The
run stops before touching your settings, so just retry. If it repeats, `WORKSPACE_RE` in
`refresh_lab.py` needs widening for whatever new host shape the lab is using.

**The page seems blank / nothing is found**
Some LMS pages render nothing under Playwright's old headless shell. This script already
avoids that by running real Chromium in `--headless=new` mode — if you modify the launch
options, keep that.

**Claude Code still uses the old key** (`403 API tokens are disabled for user`)
If the session started while `settings.json` had `CLAUDE_CODE_USE_GATEWAY`, restart it once.
Otherwise the lab has probably been relaunched or has expired before a new key was written:
run a refresh, then send the message again.

## Notes and limits

- Every run mints a **new** Databricks personal access token. Old ones stay until they expire
  or you delete them in the workspace UI.
- Built against the Partner Academy (Docebo) + Vocareum + Databricks Unity Gateway flow as of
  November 2026. Keys minted this way last 7 days. These are third-party UIs; if one is redesigned, selectors may need updating.
- Only relaunch labs you are entitled to use, and follow your training provider's terms.
