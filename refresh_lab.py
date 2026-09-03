#!/usr/bin/env python3
"""Re-provision a Databricks training lab and repoint Claude Code at the new workspace.

  python refresh_lab.py --login    one-time interactive sign-in (visible browser)
  python refresh_lab.py            full refresh, then patch the Claude Code settings file
  python refresh_lab.py --check    report whether the saved session is still valid

Settings come from config.json; see config.example.json and README.md.
"""

import argparse
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"

DEFAULTS = {
    "lesson_url": "",
    "lesson_match": "Lab Environment",
    "model": "system.ai.claude-opus-5",
    "settings_path": "~/.claude/settings.json",
    "profile_dir": "browser-profile",
    "lab_wait_seconds": 900,
    "cookie_choice": "Reject All",
    "extra_env": {},
}

WORKSPACE_RE = re.compile(r"https://[a-z0-9-]*dbc-[a-z0-9-]+\.cloud\.databricks\.com")
TOKEN_RE = re.compile(r"\bdapi[0-9a-f]{20,64}\b")
SIGNIN_RE = re.compile(r"/learn/signin|login\.html|/saml|/oauth", re.I)


class Failure(Exception):
    """A run failed with a message worth showing the user."""


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def mask(token):
    return f"{token[:8]}...{token[-4:]}" if len(token) > 14 else "***"


def load_config():
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except json.JSONDecodeError as exc:
            raise Failure(f"{CONFIG_PATH.name} is not valid JSON: {exc}")
    if not cfg["lesson_url"]:
        raise Failure(
            "No lesson_url configured.\n"
            "  1. copy config.example.json to config.json\n"
            "  2. set lesson_url to the course lesson that launches your lab"
        )
    cfg["profile_path"] = (HERE / str(cfg["profile_dir"])).resolve()
    cfg["settings_file"] = Path(os.path.expanduser(str(cfg["settings_path"])))
    return cfg


def require_session(cfg):
    """A profile with no cookie store has never been signed in."""
    cookies = cfg["profile_path"] / "Default" / "Network" / "Cookies"
    if not cookies.exists():
        raise Failure(
            f"No saved sign-in found in {cfg['profile_path']}.\n"
            "Run this first:  python refresh_lab.py --login\n"
            "(If you moved or copied this folder, the browser-profile/ directory holds the session.)"
        )


def require_playwright():
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
    except ImportError:
        raise Failure(
            "Playwright is not installed. Run:\n"
            "  pip install -r requirements.txt\n"
            "  python -m playwright install chromium"
        )


def launch(playwright, cfg, headless):
    cfg["profile_path"].mkdir(parents=True, exist_ok=True)
    args = ["--disable-blink-features=AutomationControlled"]
    if headless:
        # The LMS renders an empty page under the old headless shell, so run real
        # Chromium in --headless=new instead.
        args.append("--headless=new")
    try:
        return playwright.chromium.launch_persistent_context(
            user_data_dir=str(cfg["profile_path"]),
            headless=False,
            channel="chromium",
            viewport={"width": 1600, "height": 1000},
            args=args,
        )
    except Exception as exc:
        if "executable doesn't exist" in str(exc).lower():
            raise Failure("Chromium is missing. Run:  python -m playwright install chromium")
        if "profile" in str(exc).lower() or "lock" in str(exc).lower():
            raise Failure(
                "The browser profile is locked - another copy of this script is probably "
                "still running. Close it and retry."
            )
        raise


def settle(page, timeout=45000, pause=4000):
    try:
        page.wait_for_load_state("networkidle", timeout=timeout)
    except Exception:
        pass
    page.wait_for_timeout(pause)


LOGGED_IN_MARKERS = ("user menu", "my courses", "syllabus", "course completed", "retake")


def at_login_screen(page):
    """Negative check, for pages where we have no reliable logged-in marker."""
    if SIGNIN_RE.search(page.url):
        return True
    try:
        if page.locator("input[type=password]").count() > 0:
            return True
        return "continue with sso" in page.locator("body").inner_text().lower()
    except Exception:
        return False


def lms_signed_in(page, attempts=5):
    """Positive check: look for logged-in content, not merely the absence of a login form.

    A blank still-loading SPA is indistinguishable from a logged-in page otherwise,
    which used to make an expired session look valid.
    """
    for _ in range(attempts):
        if SIGNIN_RE.search(page.url):
            return False
        try:
            body = page.locator("body").inner_text().lower()
        except Exception:
            body = ""
        if "continue with sso" in body or page.locator("input[type=password]").count() > 0:
            return False
        if any(marker in body for marker in LOGGED_IN_MARKERS):
            return True
        page.wait_for_timeout(5000)
    return False


def dump(context, cfg, tag):
    out = HERE / "debug"
    out.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%H%M%S")
    for i, page in enumerate(context.pages):
        try:
            page.screenshot(path=str(out / f"{stamp}-{tag}-{i}.png"), full_page=True)
            log(f"  saved debug/{stamp}-{tag}-{i}.png  <- {page.url[:80]}")
        except Exception:
            pass
    log("  note: debug files can contain secrets - delete them once you are done")


def scan(context, regex, timeout, label, as_text=False):
    """Poll every frame of every tab until regex matches."""
    deadline = time.time() + timeout
    reported = 0.0
    while time.time() < deadline:
        for page in list(context.pages):
            for frame in page.frames:
                try:
                    if as_text:
                        raw = frame.evaluate("() => document.body ? document.body.textContent : ''")
                        raw = re.sub(r"\s+", "", raw or "")
                    else:
                        raw = frame.content()
                    found = regex.search(raw)
                except Exception:
                    continue
                if found:
                    return found.group(0)
        if time.time() - reported > 30:
            log(f"  waiting for {label}... {int(deadline - time.time())}s left")
            reported = time.time()
        time.sleep(3)
    return None


def click_any(page, patterns, timeout=8000, required=False, what=""):
    for pattern in patterns:
        rx = re.compile(pattern, re.I)
        for locator in (
            page.get_by_role("button", name=rx),
            page.get_by_role("link", name=rx),
            page.get_by_text(rx),
        ):
            try:
                element = locator.first
                element.wait_for(state="visible", timeout=timeout)
                element.click()
                log(f"  clicked '{pattern}'")
                return True
            except Exception:
                continue
    if required:
        raise Failure(f"Could not find {what or patterns[0]} on the page.")
    return False


def choose_option(page, label, value, required=True):
    rx_label, rx_value = re.compile(label, re.I), re.compile(re.escape(value), re.I)
    try:
        page.get_by_label(rx_label).select_option(label=value, timeout=3000)
        log(f"  set {label} = {value}")
        return True
    except Exception:
        pass
    openers = [
        page.get_by_role("combobox", name=rx_label),
        page.get_by_label(rx_label),
        page.locator(f"//*[contains(text(),'{label}')]/following::*[@role='combobox'][1]"),
    ]
    for opener in openers:
        try:
            opener.first.click(timeout=4000)
        except Exception:
            continue
        for option in (page.get_by_role("option", name=rx_value), page.get_by_text(rx_value)):
            try:
                option.first.click(timeout=4000)
                log(f"  set {label} = {value}")
                return True
            except Exception:
                continue
    if required:
        raise Failure(f"Could not set '{label}' to '{value}'.")
    return False


def open_lesson(context, cfg):
    page = context.pages[0] if context.pages else context.new_page()
    log("opening the lesson page")
    page.goto(cfg["lesson_url"], wait_until="domcontentloaded")
    settle(page)
    if not lms_signed_in(page):
        raise Failure("Session expired. Run:  python refresh_lab.py --login")
    return page


def get_workspace(context, cfg):
    page = open_lesson(context, cfg)

    for label in (cfg["cookie_choice"], "Accept All", "Reject All"):
        if label and click_any(page, [re.escape(label)], timeout=4000):
            break

    # The retake control only renders once the lab lesson is selected in the
    # syllabus. Never click "Retake the course" - that resets course progress.
    log(f"selecting the lab lesson (matching {cfg['lesson_match']!r})")
    picked = False
    for selector in ("dcb-sh-content-title", "[class*=list-item-title]", "li"):
        try:
            page.locator(selector, has_text=cfg["lesson_match"]).first.click(timeout=12000)
            picked = True
            break
        except Exception:
            continue
    if not picked:
        # A late redirect to the sign-in page looks identical to a missing entry.
        if not lms_signed_in(page):
            raise Failure("Session expired. Run:  python refresh_lab.py --login")
        dump(context, cfg, "no-lesson")
        raise Failure(
            f"Could not find a syllabus entry matching {cfg['lesson_match']!r}. "
            "Check lesson_match in config.json."
        )
    page.wait_for_timeout(4000)

    click_any(
        page,
        [r"retake the lesson", r"^retake$", r"start the lesson", r"launch"],
        timeout=15000,
        required=True,
        what="the 'Retake the lesson' button",
    )

    log("waiting for the lab to hand over a workspace URL (a few minutes is normal)")
    url = scan(context, WORKSPACE_RE, int(cfg["lab_wait_seconds"]), "workspace URL")
    if not url:
        dump(context, cfg, "no-workspace")
        raise Failure(
            f"No workspace URL after {cfg['lab_wait_seconds']}s. The lab may be slow; "
            "raise lab_wait_seconds in config.json or retry."
        )
    log(f"workspace: {url}")
    return url.rstrip("/")


def get_token(context, cfg, workspace):
    page = context.new_page()
    page.goto(f"{workspace}/ml/ai-gateway", wait_until="domcontentloaded")
    settle(page, pause=6000)

    if at_login_screen(page):
        dump(context, cfg, "workspace-login")
        raise Failure(
            "The workspace asked for a login. Run --login and, in that browser, open the "
            "workspace URL once so its session is saved too."
        )

    click_any(
        page,
        [r"integrate coding agents", r"agent integrations", r"coding agent"],
        timeout=20000,
        required=True,
        what="the coding-agent integration panel",
    )
    page.wait_for_timeout(2000)

    # Newer gateway UI leads with a one-line installer; the manual form with the
    # API-key button is behind this link. Older UI shows the form directly.
    click_any(page, [r"or setup agent manually", r"set ?up agent manually"], timeout=8000)
    page.wait_for_timeout(2000)

    choose_option(page, "Select an integration", "Claude Code CLI", required=False)
    choose_option(page, "Default Anthropic Model", cfg["model"])
    page.wait_for_timeout(1000)

    click_any(
        page,
        [r"generate api key", r"generate key"],
        timeout=20000,
        required=True,
        what="the 'Generate API Key' button",
    )
    page.wait_for_timeout(3000)

    # The key renders masked; this reveals it into the DOM.
    for _ in range(3):
        try:
            page.locator('[data-testid="read-only-code-block_show-token-button"]').first.click(timeout=8000)
            log("  revealed the key")
            break
        except Exception:
            page.wait_for_timeout(3000)

    # Read text, not HTML: the key is split across syntax-highlighting spans.
    token = scan(context, TOKEN_RE, 90, "API key", as_text=True)
    if not token:
        dump(context, cfg, "no-token")
        raise Failure("The API key never became readable. See the debug/ screenshots.")
    log(f"api key: {mask(token)}")
    return token


def verify(workspace, token, model):
    """Prove the key works before we rely on it."""
    url = f"{workspace}/ai-gateway/anthropic/v1/messages"
    body = json.dumps(
        {"model": model, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
    ).encode()
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "content-type": "application/json",
            "anthropic-version": "2023-06-01",
            "x-databricks-use-coding-agent-mode": "true",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            log(f"verified: gateway answered HTTP {response.status}")
            return True
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            log(f"verify FAILED: gateway rejected the key (HTTP {exc.code})")
            return False
        # Any other status still proves the key authenticated.
        log(f"verified: key accepted (gateway returned HTTP {exc.code})")
        return True
    except Exception as exc:
        log(f"could not verify (network issue: {exc}) - continuing")
        return True


def patch_settings(cfg, workspace, token, dry_run):
    target = cfg["settings_file"]
    settings = {}
    if target.exists():
        try:
            settings = json.loads(target.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise Failure(f"{target} is not valid JSON ({exc}); fix or move it first.")

    env = settings.setdefault("env", {})
    env.update(
        {
            "ANTHROPIC_MODEL": cfg["model"],
            "ANTHROPIC_BASE_URL": f"{workspace}/ai-gateway/anthropic",
            "ANTHROPIC_AUTH_TOKEN": token,
            "ANTHROPIC_CUSTOM_HEADERS": "x-databricks-use-coding-agent-mode: true",
            "CLAUDE_CODE_USE_GATEWAY": "1",
        }
    )
    env.update(cfg.get("extra_env") or {})
    body = json.dumps(settings, indent=4) + "\n"

    if dry_run:
        log("--dry-run: nothing written. Would have written:")
        print(body.replace(token, mask(token)))
        return

    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        shutil.copy2(target, target.with_suffix(".json.bak"))
    temp = target.with_suffix(".json.tmp")
    temp.write_text(body, encoding="utf-8")
    os.replace(temp, target)
    log(f"updated {target}")


def cmd_login(cfg):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        context = launch(playwright, cfg, headless=False)
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(cfg["lesson_url"], wait_until="domcontentloaded")
        print(
            "\n" + "=" * 72
            + "\n  Sign in in the browser window that just opened."
            "\n  Finish any MFA / one-time-code step there."
            "\n  If a lab is already running, open its workspace URL in a tab too."
            "\n  This exits on its own once it detects you are signed in.\n"
            + "=" * 72 + "\n",
            flush=True,
        )
        deadline, streak = time.time() + 900, 0
        ok = False
        while time.time() < deadline:
            try:
                if not context.pages or all(p.is_closed() for p in context.pages):
                    break
                streak = streak + 1 if lms_signed_in(page, attempts=1) else 0
                if streak >= 2:
                    ok = True
                    break
            except Exception:
                streak = 0
            time.sleep(3)
        try:
            context.close()
        except Exception:
            pass
        log("session saved" if ok else "no completed sign-in detected - try again")
        return 0 if ok else 1


def cmd_check(cfg):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        context = launch(playwright, cfg, headless=True)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(cfg["lesson_url"], wait_until="domcontentloaded")
            settle(page)
            ok = lms_signed_in(page)
            log("session is valid" if ok else "session is EXPIRED - run --login")
            return 0 if ok else 1
        finally:
            context.close()


def run_once(cfg, args):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        context = launch(playwright, cfg, headless=not args.headed)
        context.on("page", lambda pg: log(f"  new tab opened"))
        try:
            workspace = args.gateway_only or get_workspace(context, cfg)
            workspace = workspace.rstrip("/")
            token = get_token(context, cfg, workspace)
        finally:
            try:
                context.close()
            except Exception:
                pass
    return workspace, token


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--login", action="store_true", help="one-time interactive sign-in")
    parser.add_argument("--check", action="store_true", help="report whether the session is still valid")
    parser.add_argument("--gateway-only", metavar="URL", help="skip the LMS; use this workspace")
    parser.add_argument("--dry-run", action="store_true", help="do not write the settings file")
    parser.add_argument("--headed", action="store_true", help="show the browser window")
    parser.add_argument("--retries", type=int, default=2, help="retry a failed run this many times")
    parser.add_argument("--no-verify", action="store_true", help="skip the live key test")
    args = parser.parse_args()

    try:
        require_playwright()
        cfg = load_config()

        if args.login:
            return cmd_login(cfg)
        require_session(cfg)
        if args.check:
            return cmd_check(cfg)

        last = None
        for attempt in range(1, args.retries + 2):
            try:
                workspace, token = run_once(cfg, args)
                break
            except Failure as exc:
                last = exc
                if "Session expired" in str(exc) or attempt > args.retries:
                    raise
                log(f"attempt {attempt} failed ({exc}); retrying")
                time.sleep(10)
        else:
            raise last

        if not args.no_verify and not args.dry_run:
            if not verify(workspace, token, cfg["model"]):
                raise Failure("The new key was rejected by the gateway; settings left unchanged.")

        patch_settings(cfg, workspace, token, args.dry_run)
        log("done - restart Claude Code so it picks up the new key")
        return 0

    except Failure as exc:
        print(f"\nERROR: {exc}\n", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
