# Databricks lab refresh

Training labs (Databricks Academy / Partner Academy labs hosted on Vocareum) expire after a
few hours. If you use the lab's **AI Gateway** as the backend for Claude Code, every expiry
means repeating the same click-path by hand:

> open the course → open the lab lesson → *Retake the lesson* → wait for the workspace URL →
> **AI Gateway** → *Integrate coding agents* → pick Claude Code CLI + a model → *Generate API
> Key* → paste the key into `~/.claude/settings.json`

This script does all of that in about two minutes, without a browser window in your face.

---

## What you need

- **Python 3.9+**
- A course whose lab you are enrolled in and allowed to relaunch
- A Databricks workspace that exposes **AI Gateway → Integrate coding agents**

## Setup (once)

```bash
pip install -r requirements.txt
python -m playwright install chromium
```

Copy the example config and edit it:

```bash
cp config.example.json config.json
```

Set **`lesson_url`** to the lesson that launches your lab. Open that lesson in your normal
browser and copy the address bar; it looks like:

```
https://partner-academy.databricks.com/learn/courses/3851/some-course/lessons/56277/some-lab-lesson
```

Then sign in once:

```bash
python refresh_lab.py --login
```

A browser window opens. Sign in normally — **including any SSO redirect or emailed one-time
code**. The script exits by itself a few seconds later. It decides you are done by watching
for the LMS session cookie rather than by reading the page, because SSO can hand you back on
any page and none of them reliably say "signed in". Your session is saved in
`browser-profile/`, so later runs need no password.

> **Closing the browser window once you have signed in is fine** — the cookie has already been
> written, so the script reports success and exits. Ctrl+C works the same way.

## Everyday use

```bash
python refresh_lab.py
```

Then **restart Claude Code** — it reads `settings.json` at startup and will not pick up a new
key mid-session.

### Other commands

| Command | What it does |
| --- | --- |
| `python refresh_lab.py --check` | Says whether your saved sign-in is still valid |
| `python refresh_lab.py --login` | Sign in again after the session expires (observed: within a day) |
| `python refresh_lab.py --dry-run` | Runs everything, prints the config, writes nothing |
| `python refresh_lab.py --headed` | Shows the browser so you can watch it work |
| `python refresh_lab.py --gateway-only https://dbc-xxxx.cloud.databricks.com` | Skips the course; just mints a key for a workspace you already have |

## Configuration

| Key | Meaning |
| --- | --- |
| `lesson_url` | **Required.** The lesson that launches the lab. |
| `lesson_match` | Text identifying the lab lesson in the syllabus list. Default `"Lab Environment"`. Change it if your lesson is named differently. |
| `model` | Model to select in the gateway, e.g. `system.ai.claude-opus-5-5`. Must appear in that dropdown. |
| `settings_path` | File to update. Default `~/.claude/settings.json`. |
| `profile_dir` | Where the browser session is stored. |
| `lab_wait_seconds` | How long to wait for the workspace URL. Raise it if your lab is slow. |
| `cookie_choice` | Which cookie-banner button to click, `"Reject All"` or `"Accept All"`. |
| `extra_env` | Extra environment keys merged into the settings file. |

The script only replaces the keys it manages (`ANTHROPIC_MODEL`, `ANTHROPIC_BASE_URL`,
`ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_CUSTOM_HEADERS`, `CLAUDE_CODE_USE_GATEWAY`) plus anything in
`extra_env`. Your other settings are preserved, and the previous file is kept as
`settings.json.bak`.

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
6. Waits for the lab to finish signing in to that workspace. The lab does this with a SAML
   handshake inside the Vocareum panel's iframe, which sets a session cookie scoped to the
   lab's hostname. The hostname is readable on the page several seconds *before* the handshake
   completes, and anything that navigates in between is served `login.html` — so this waits for
   the cookie rather than for the URL.
7. Opens `<workspace>/ml/ai-gateway`, opens the integration panel, selects Claude Code CLI and
   your model, clicks **Generate API Key**, then clicks the reveal button (the key is shown
   masked) and reads it.
8. Sends one tiny request to the gateway to prove the key works.
9. Writes the settings file atomically, keeping a `.bak` of the old one.

Sign-in is deliberately *not* automated: SSO plus an emailed one-time code cannot be scripted
safely, and no password is ever stored. You sign in by hand, and the saved cookies cover every
run until the LMS expires them — in practice under a day, so expect to re-run `--login` often.

## Security

- **`browser-profile/` is a credential.** It holds your signed-in session. Never commit,
  copy, or share it. Anyone with that folder is you, on those sites.
- **`debug/` can contain live API keys.** The script writes screenshots there only when a step
  fails. Delete them once you have fixed the problem.
- The API key is masked in all normal output, and in `--dry-run` output.
- Everything stays on your machine; nothing is uploaded anywhere.

Both folders are already in `.gitignore`.

## Troubleshooting

**`ERROR: Session expired. Run: python refresh_lab.py --login`**
Expected. The LMS session has been seen to expire overnight, so treat `--login` as a routine
step rather than a rare one. `--check` tells you in ~15s whether you need it.

**`ERROR: No saved sign-in found in ...`**
This folder has no `browser-profile/` yet — you either haven't run `--login`, or you copied the
script without the profile. Run `--login`.

**`Could not find a syllabus entry matching 'Lab Environment'`**
Your lab lesson has a different name. Set `lesson_match` to a distinctive part of its title as
shown in the syllabus.

**`Could not find the 'Generate API Key' button`**
The gateway UI changed, or the workspace does not offer coding-agent integration. Run with
`--headed` to watch, and check `debug/`.

**`The lab never signed in to its workspace`**
The lab started but its workspace SSO handshake never finished, so the gateway would only show
a login page. Retry, or run `--headed` to watch the lab start. Signing in by hand does not help
here: the workspace session cookie is scoped to the lab's hostname, and every relaunch gets a
new hostname.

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

**Claude Code still uses the old key**
Restart it. Environment variables from `settings.json` are read once at startup.

## Notes and limits

- Every run mints a **new** Databricks personal access token. Old ones stay until they expire
  or you delete them in the workspace UI.
- Built against the Partner Academy (Docebo) + Vocareum + Databricks AI Gateway flow as of
  September 2026. These are third-party UIs; if one is redesigned, selectors may need updating.
- Only relaunch labs you are entitled to use, and follow your training provider's terms.
