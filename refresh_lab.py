#!/usr/bin/env python3
"""labrefresh — relaunch a Databricks training lab and repoint Claude Code at it.

  ./labrefresh --login       sign in once, then refresh
  ./labrefresh --login-only  sign in only
  ./labrefresh               refresh, then update ~/.claude/settings.json
  ./labrefresh --check       report whether the saved sign-in is still valid

Settings come from config.json. See config.example.json and README.md.
"""

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
STAMP_PATH = HERE / ".last-refresh"
ATTEMPT_PATH = HERE / ".last-attempt"

DEFAULTS = {
    "lesson_url": "",
    "lesson_match": "Lab Environment",
    "auto_course": True,
    "model": "system.ai.claude-opus-5-5",
    "settings_path": "~/.claude/settings.json",
    "profile_dir": "browser-profile",
    "lab_wait_seconds": 900,
    "cookie_choice": "Reject All",
    "extra_env": {},
}

ENROLLMENTS_URL = "https://partner-academy.databricks.com/learn/mycourses"
CATALOG_ETL_URL = "https://partner-academy.databricks.com/learn/catalog?ctldoc-catalog-0=se-ETL"
ACADEMY_ORIGIN = "https://partner-academy.databricks.com"
# Higher wins. An ETL lab beats a generic one; any open lab beats none.
COURSE_PREFERENCE = (
    ("etl", 50),
    ("data engineering", 40),
    ("spark", 30),
    ("pipeline", 25),
    ("lakeflow", 25),
    ("declarative", 20),
    ("data preparation", 10),
)

# The lab's workspace is a control-plane host (dbc-<id>.cloud.databricks.com). The
# same page also references its data plane (dbc-dp-<digits>.cloud.databricks.com),
# which answers every path with "No workspace found" - so that prefix must not match.
WORKSPACE_RE = re.compile(
    r"https://(?![a-z0-9-]*dbc-dp-)[a-z0-9-]*dbc-[a-z0-9-]+\.cloud\.databricks\.com", re.I
)
TOKEN_RE = re.compile(r"\bdapi[0-9a-f]{20,64}\b")
# Same lifetime as keys the UI mints itself, so fallback keys behave alike.
TOKEN_LIFETIME = 7 * 24 * 3600
# The lab panel's "Databricks Workspace" link: Vocareum's IdP-initiated SAML sign-in.
LAB_SIGNIN_RE = re.compile(r"https://labs\.vocareum\.com/idp/databricks\.php\?id=[^\s\"'<>]+", re.I)
SIGNIN_RE = re.compile(r"/learn/signin|login\.html|/saml|/oauth", re.I)

LOGGED_IN_MARKERS = ("user menu", "my courses", "syllabus", "course completed", "retake")

# Docebo sets this only once the OAuth sign-in completes, which makes it a better
# signal than page text: it survives whatever page SSO redirects to, and it is
# still readable after the user has closed the browser window.
LMS_AUTH_COOKIE = "hydra_access_token"

# These turn up on a workspace host before anyone has signed in (Cloudflare and
# Databricks routing set them on the first request), so they say nothing about
# whether the lab's SAML handshake has finished.
NON_SESSION_COOKIES = {"__cf_bm", "primary_domain", "optanonconsent", "optanonalertboxclosed"}


class Failure(Exception):
    """A run failed with a message worth showing the user."""


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def apple_id():
    """The iCloud account on this Mac. An iMessage to it shows on the iPhone."""
    try:
        out = subprocess.check_output(
            ["defaults", "read", "MobileMeAccounts"], text=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    match = re.search(r'AccountID = "([^"]+)"', out)
    return match.group(1) if match else ""


def ping_iphone(message):
    """Text this Mac's Apple ID. Messages delivers it to the signed-in iPhone."""
    if sys.platform != "darwin":
        return False
    target = apple_id()
    if not target:
        return False
    safe = message.replace("\\", " ").replace('"', "'")[:180]
    script = (
        'tell application "Messages"\n'
        "activate\n"
        "set targetService to first service whose service type = iMessage\n"
        f'set targetBuddy to participant "{target}" of targetService\n'
        f'send "labrefresh: {safe}" to targetBuddy\n'
        "end tell"
    )
    try:
        result = subprocess.run(
            ["osascript", "-e", script], capture_output=True, text=True, timeout=20
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        log("  could not text the iPhone. Open Messages and sign in with this Mac's Apple ID.")
        return False
    log(f"  texted {target}")
    return True


def notify(message):
    """Surface a scheduled run. Interactive terminals already show the log."""
    if sys.stdout.isatty():
        return
    safe = message.replace("\\", " ").replace('"', "'")[:180]
    if sys.platform == "darwin":
        subprocess.run(
            ["osascript", "-e", f'display notification "{safe}" with title "labrefresh"'],
            check=False,
        )
        return
    if sys.platform != "win32":
        return
    text = safe.replace("'", "''")
    script = (
        f"$m = '{text}'; "
        "try { "
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
        "$t = [Windows.UI.Notifications.ToastTemplateType]::ToastText02; "
        "$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent($t); "
        "$n = $x.GetElementsByTagName('text'); "
        "$n.Item(0).AppendChild($x.CreateTextNode('labrefresh')) | Out-Null; "
        "$n.Item(1).AppendChild($x.CreateTextNode($m)) | Out-Null; "
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($x); "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('labrefresh').Show($toast) "
        "} catch {}"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        check=False,
    )


def utcnow():
    return datetime.now(timezone.utc)


def stamp_age_hours(path):
    try:
        raw = path.read_text(encoding="utf-8").strip()
        done = datetime.fromisoformat(raw)
    except (OSError, ValueError):
        return None
    if done.tzinfo is None:
        done = done.replace(tzinfo=timezone.utc)
    return (utcnow() - done).total_seconds() / 3600


def write_stamp(path):
    write_atomic(path, utcnow().isoformat(), 0o644)


def not_due(hours):
    """Why a scheduled run should do nothing yet, or None.

    A success waits the full interval. A failed attempt only waits 20 minutes,
    so the next check can try again inside the same lab window.
    """
    success = stamp_age_hours(STAMP_PATH)
    if success is not None and abs(success) < hours:
        return f"last refresh was {success:.1f}h ago; nothing to do"
    attempt = stamp_age_hours(ATTEMPT_PATH)
    if attempt is not None and abs(attempt) < 0.33:
        return f"last attempt was {attempt:.1f}h ago; nothing to do"
    return None


def mask(token):
    return f"{token[:8]}...{token[-4:]}" if len(token) > 14 else "***"


def load_config():
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except json.JSONDecodeError as exc:
            raise Failure(f"{CONFIG_PATH.name} is not valid JSON: {exc}")
    cfg["auto_course"] = bool(cfg.get("auto_course", True))
    if _placeholder_lesson(cfg["lesson_url"]):
        cfg["lesson_url"] = ""
    if not cfg["lesson_url"] and not cfg["auto_course"]:
        raise Failure(
            "No lesson_url configured.\n"
            "Leave auto_course true to pick an enrolled lab, or set lesson_url yourself."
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
            "Run this first:  ./labrefresh --login\n"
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


def poll(check, timeout, interval=0.5, label=None):
    """Call check() until it returns something truthy. Returns that, or None."""
    deadline = time.time() + timeout
    announced = time.time()
    while True:
        try:
            result = check()
        except Exception:
            result = None
        if result:
            return result
        left = deadline - time.time()
        if left <= 0:
            return None
        if label and time.time() - announced > 20:
            log(f"  waiting for {label}... {int(left)}s left")
            announced = time.time()
        time.sleep(min(interval, max(left, 0.05)))


def text_of(target, timeout=1500):
    """Visible text of a page or frame; '' if it cannot be read right now."""
    try:
        return target.locator("body").inner_text(timeout=timeout) or ""
    except Exception:
        return ""


def all_text(page):
    """Visible text of a page and its iframes - the LMS renders lessons in one."""
    try:
        frames = page.frames[1:7]
    except Exception:
        frames = []
    return "\n".join([text_of(page)] + [text_of(frame, 600) for frame in frames])


def click_any(page, patterns, timeout=8000, required=False, what=""):
    """Click the first of several possible controls.

    Every candidate is retried inside one shared deadline, so a missing control
    costs `timeout` in total rather than `timeout` per candidate.
    """
    def attempt():
        for pattern in patterns:
            rx = re.compile(pattern, re.I)
            for locator in (
                page.get_by_role("button", name=rx),
                page.get_by_role("link", name=rx),
                page.get_by_text(rx),
            ):
                try:
                    element = locator.first
                    element.wait_for(state="visible", timeout=400)
                    element.click(timeout=2000)
                    return pattern
                except Exception:
                    continue
        return None

    hit = poll(attempt, timeout / 1000, interval=0.3)
    if hit:
        log(f"  clicked '{hit}'")
        return True
    if required:
        raise Failure(f"Could not find {what or patterns[0]} on the page.")
    return False


def clear_debug():
    """Drop the last run's screenshots: they go stale, pile up, and can hold keys."""
    for old in (HERE / "debug").glob("*.png"):
        try:
            old.unlink()
        except OSError:
            pass


def dump(context, tag):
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


def lms_state(page):
    """'in', 'out', or 'unknown' from one cheap look at the page."""
    try:
        if page.is_closed():
            return "unknown"
        text = all_text(page).lower()
        if any(marker in text for marker in LOGGED_IN_MARKERS):
            # A positive marker outranks both a leftover SSO widget elsewhere in the
            # DOM and a sign-in-shaped URL: SSO hands us back on an /oauth callback
            # path that is already signed in.
            return "in"
        if SIGNIN_RE.search(page.url):
            return "out"
        if "continue with sso" in text or page.locator("input[type=password]:visible").count():
            return "out"
    except Exception:
        pass
    return "unknown"


def wait_lms_state(page, timeout=45, label="the lesson page"):
    def decided():
        state = lms_state(page)
        return state if state != "unknown" else None

    return poll(decided, timeout, label=label) or "unknown"


def _placeholder_lesson(url):
    text = str(url or "")
    return not text or "your-course" in text or "/courses/0000/" in text


def _academy_url(href):
    href = (href or "").split("?")[0]
    if href.startswith("http"):
        return href
    if href.startswith("/"):
        return ACADEMY_ORIGIN + href
    return ""


def _course_score(title, lesson):
    blob = f"{title} {lesson}".lower()
    return sum(weight for word, weight in COURSE_PREFERENCE if word in blob)


def _remember_lesson(cfg):
    """Keep the chosen lesson so the next run can show it, and fall back to it."""
    data = {}
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data = {}
    data["lesson_url"] = cfg["lesson_url"]
    data["lesson_match"] = cfg["lesson_match"]
    data["auto_course"] = True
    temp = CONFIG_PATH.with_suffix(".json.tmp")
    temp.write_text(json.dumps(data, indent=4) + "\n", encoding="utf-8")
    os.replace(temp, CONFIG_PATH)


def _course_state(page):
    """'blocked', 'lab', 'none', or None while the syllabus is still loading.

    The academy shell appears before the syllabus, so a non-empty page is not
    enough to decide that the course has no lab.
    """
    text = all_text(page)
    if not text.strip():
        return None
    low = text.lower()
    if "course not available" in low or "you cannot access this course" in low:
        return "blocked"
    if "lab environment" in low:
        return "lab"
    if "course syllabus" in low or "\nsyllabus\n" in f"\n{low}\n" or " lessons" in low:
        return "none"
    return None


def _open_lab_lesson(page):
    """Click the Lab Environment syllabus row and return its lesson URL.

    The row's parent also contains 'Accessing Vocareum Labs', so the click has to
    land on the short title itself. Only a URL with lab-environment is a lab.
    """
    state = poll(lambda: _course_state(page), 12, interval=0.4)
    if state != "lab":
        return None
    title = ""
    try:
        title = page.evaluate(
            """() => {
                const nodes = [...document.querySelectorAll('a, span, div, p, li, h1, h2, h3, h4')];
                const hits = nodes.map(e => (e.innerText || '').replace(/\\s+/g, ' ').trim())
                    .filter(t => /lab environment/i.test(t) && t.length < 140);
                hits.sort((a, b) => a.length - b.length);
                return hits[0] || '';
            }"""
        )
    except Exception:
        title = ""
    if not title:
        return None
    try:
        page.get_by_text(title, exact=True).first.click(timeout=4000)
    except Exception:
        return None
    deadline = time.time() + 8
    while time.time() < deadline:
        url = (page.url or "").split("?")[0]
        if re.search(r"/lessons/\d+", url) and "lab-environment" in url:
            return url
        time.sleep(0.3)
    return None


def _enrolled_labs(page):
    page.goto(ENROLLMENTS_URL, wait_until="domcontentloaded")
    if wait_lms_state(page, timeout=30) == "out":
        raise Failure("Session expired. Run:  ./labrefresh --login")

    def listed():
        try:
            rows = page.evaluate(
                """() => [...document.querySelectorAll('a')].map(e => ({
                    t: (e.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 160),
                    h: e.getAttribute('href') || ''
                })).filter(x => /\\/learn\\/course\\/\\d+\\//.test(x.h))"""
            )
        except Exception:
            return None
        seen, hrefs = [], set()
        for row in rows or []:
            if row["h"] in hrefs:
                continue
            hrefs.add(row["h"])
            low = row["t"].lower()
            if "locked" in low or "under maintenance" in low:
                continue
            seen.append(row)
        return seen or None

    courses = poll(listed, 25, interval=0.5, label="your enrollments") or []
    found = []
    for course in courses[:20]:
        match = re.search(r"/learn/course/(\d+)/([^/?#]+)", course["h"])
        if not match:
            continue
        title = course["t"] or match.group(2)
        lessons_url = f"{ACADEMY_ORIGIN}/learn/courses/{match.group(1)}/{match.group(2)}/lessons"
        try:
            page.goto(lessons_url, wait_until="domcontentloaded")
        except Exception:
            log(f"  skip {title[:60]} (page did not load)")
            continue
        url = _open_lab_lesson(page)
        if not url:
            log(f"  skip {title[:60]}")
            continue
        lesson = "Lab Environment"
        found.append((_course_score(title, lesson), title, lesson, url))
        log(f"  enrolled lab: {title[:70]}")
    return found


def _catalog_candidates(page):
    page.goto(CATALOG_ETL_URL, wait_until="domcontentloaded")

    def cards():
        try:
            rows = page.evaluate(
                """() => [...document.querySelectorAll("[id$='-card-title']")].map(a => {
                    const root = a.closest('ui-card') || a.parentElement;
                    return {
                        id: a.id,
                        title: (a.innerText || '').trim(),
                        card: ((root && root.innerText) || '').replace(/\\s+/g, ' ').trim().slice(0, 280)
                    };
                }).filter(x => x.id && x.title)"""
            )
        except Exception:
            return None
        return rows or None

    rows = poll(cards, 25, interval=0.5, label="the course catalog") or []
    picked = []
    for row in rows:
        title = row["title"].strip()
        blob = row["card"]
        low = blob.lower()
        if "free" not in low or "e-learning" not in low or "ilt" in low:
            continue
        if not re.search(r"\bEN\b", blob):
            continue
        if re.search(r" - (french|japanese|korean|spanish|portuguese|mandarin|chinese)\b", title, re.I):
            continue
        picked.append(row)
    picked.sort(key=lambda row: _course_score(row["title"], row["card"]), reverse=True)
    return picked


def _enroll_free_course(page):
    """Enroll when the course is free and its syllabus has a lab. Returns the lesson URL."""
    if "/learn/courses/" not in (page.url or ""):
        return None
    state = poll(lambda: _course_state(page), 18, interval=0.4)
    if state != "lab":
        return None
    text = all_text(page).lower()
    if "free" not in text:
        log("  skip (not a free course)")
        return None
    button = page.get_by_role("button", name=re.compile(r"^enroll$", re.I))
    if button.count():
        log("  enrolling")
        button.first.click(timeout=5000)
        click_any(page, [r"^enroll$", r"^confirm$", r"^yes$", r"^ok$"], timeout=4000)
        deadline = time.time() + 12
        while time.time() < deadline:
            if page.get_by_role("button", name=re.compile(r"^enroll$", re.I)).count() == 0:
                break
            time.sleep(0.4)
    return _open_lab_lesson(page)


def _enroll_from_catalog(page):
    """Enroll in the best free ETL course that has a lab. Empty if none does."""
    found = []
    for row in _catalog_candidates(page)[:6]:
        log(f"  catalog: {row['title'][:70]}")
        page.goto(CATALOG_ETL_URL, wait_until="domcontentloaded")
        if not poll(lambda: page.locator(f"#{row['id']}").count() > 0, 12):
            log("  could not open that course")
            continue
        opened = False
        try:
            page.locator(f"#{row['id']}").click(timeout=5000)
            opened = bool(poll(lambda: "/learn/courses/" in (page.url or ""), 6))
            if not opened:
                page.evaluate(
                    """(id) => {
                        const el = document.getElementById(id);
                        const card = el && (el.closest('ui-card') || el);
                        if (card) card.click();
                    }""",
                    row["id"],
                )
                opened = bool(poll(lambda: "/learn/courses/" in (page.url or ""), 6))
        except Exception:
            opened = False
        if not opened:
            log("  could not open that course")
            continue
        url = _enroll_free_course(page)
        if not url:
            log("  no lab lesson there")
            continue
        found.append((_course_score(row["title"], "Lab Environment") + 5, row["title"], "Lab Environment", url))
        break
    return found


def choose_eligible_course(context, cfg):
    """Pick a course this account can open that has a lab, enrolling in one if needed.

    An enrolled ETL lab wins. Otherwise a free ETL course from the catalog is
    enrolled. Any other enrolled lab is the fallback. Paid courses are not enrolled.
    """
    page = context.pages[0] if context.pages else context.new_page()
    log("looking for a course with a lab")
    found = _enrolled_labs(page)
    best = max((item[0] for item in found), default=-1)
    if best < 25:
        log("looking for a free ETL course to enroll in")
        try:
            found.extend(_enroll_from_catalog(page))
        except Exception as exc:
            if type(exc).__name__ == "TargetClosedError":
                if not found:
                    raise Failure("The browser closed before a course could be chosen.")
                log("  catalog search stopped because the browser closed; using an enrolled lab")
            elif found:
                log(f"  catalog search stopped ({type(exc).__name__}); using an enrolled lab")
            else:
                raise

    if not found:
        if cfg.get("lesson_url"):
            log("  no eligible lab found; keeping the lesson already in config.json")
            return
        raise Failure(
            "No free course with a lab was available to enroll in, and none of your "
            "enrollments has one. Set lesson_url and auto_course false to pin a lesson."
        )

    found.sort(key=lambda item: item[0], reverse=True)
    _score, title, lesson, url = found[0]
    cfg["lesson_url"] = url
    cfg["lesson_match"] = cfg.get("lesson_match") or "Lab Environment"
    _remember_lesson(cfg)
    log(f"chose {title[:70]}")
    log(f"  {url}")


def open_lesson(context, cfg):
    page = context.pages[0] if context.pages else context.new_page()
    log("opening the lesson page")
    page.goto(cfg["lesson_url"], wait_until="domcontentloaded")
    state = wait_lms_state(page)
    if state == "out":
        raise Failure("Session expired. Run:  ./labrefresh --login")
    if state == "unknown":
        raise Failure(
            "The lesson page never finished loading. Check your network, or run "
            "--headed to watch it."
        )
    return page


def dismiss_menu(page):
    """The left nav stays open and swallows clicks meant for the lesson."""
    try:
        page.evaluate(
            """() => {
                const menu = document.querySelector('app-layout-menu');
                if (menu) menu.style.pointerEvents = 'none';
            }"""
        )
    except Exception:
        pass


# Controls that start a new lab. "Resume training" is not one of them: on a
# completed lesson it only reveals the completion step, where Retake appears.
LAB_LAUNCH = [r"retake the lesson", r"^retake$", r"start the lesson", r"^launch$"]


def click_button(page, pattern, timeout=6):
    """Click a visible button whose name matches. Do not wait for a navigation."""
    rx = re.compile(pattern, re.I)
    loc = page.get_by_role("button", name=rx)
    deadline = time.time() + timeout
    while time.time() < deadline:
        dismiss_menu(page)
        try:
            if loc.count() and loc.first.is_visible():
                loc.first.click(timeout=2500, force=True, no_wait_after=True)
                return True
        except Exception:
            pass
        time.sleep(0.4)
    return False


def launch_lab(page):
    """Start a new lab.

    A finished lesson only shows Resume training. That click reveals
    Retake the lesson, and Retake is what opens Vocareum. Start the lesson
    and Launch are the same step on a lesson that has not been taken yet.
    """
    dismiss_menu(page)
    for pattern in LAB_LAUNCH:
        if click_button(page, pattern, timeout=3):
            log(f"  clicked '{pattern}'")
            return True
    if click_button(page, r"resume training", timeout=4):
        log("  clicked 'resume training'")
        for pattern in LAB_LAUNCH:
            if click_button(page, pattern, timeout=8):
                log(f"  clicked '{pattern}'")
                return True
    return False


def select_lab_lesson(page, match):
    """Click the syllabus title itself, not a parent row that also lists other lessons.

    The title lives in a shadow tree, so this uses Playwright's text search, which
    sees that tree, and picks the shortest visible match.
    """
    loc = page.get_by_text(re.compile(re.escape(match), re.I))
    try:
        count = min(loc.count(), 12)
    except Exception:
        return False
    best = None
    best_len = 10**9
    for i in range(count):
        item = loc.nth(i)
        try:
            if not item.is_visible():
                continue
            text = " ".join(item.inner_text(timeout=400).split())
        except Exception:
            continue
        if match.lower() in text.lower() and len(text) < best_len and len(text) < 180:
            best, best_len = item, len(text)
    if best is None:
        return False
    dismiss_menu(page)
    try:
        best.click(timeout=2000, force=True)
        return True
    except Exception:
        return False


def find_workspace(context):
    """The lab exposes its workspace host as an iframe URL, and as text on the panel."""
    for page in list(context.pages):
        for frame in page.frames:
            found = WORKSPACE_RE.search(frame.url or "")
            if found:
                return found.group(0)
    for page in list(context.pages):
        for frame in page.frames:
            try:
                found = WORKSPACE_RE.search(frame.content())
            except Exception:
                continue
            if found:
                return found.group(0)
    return None


def get_workspace(context, cfg):
    # A saved lab lesson is relaunched directly. Searching the catalog on every
    # run is what made scheduled refreshes stall and fail.
    saved = cfg.get("lesson_url") or ""
    if cfg.get("auto_course", True) and "lab-environment" not in saved:
        choose_eligible_course(context, cfg)
    page = open_lesson(context, cfg)

    labels = [cfg["cookie_choice"], "Reject All", "Accept All"]
    click_any(page, [re.escape(label) for label in dict.fromkeys(labels) if label], timeout=2500)

    # The retake control only renders once the lab lesson is selected in the
    # syllabus. Never click "Retake the course" - that resets course progress.
    log(f"selecting the lab lesson (matching {cfg['lesson_match']!r})")
    for _ in range(2):
        if launch_lab(page):
            break
        if not poll(lambda: select_lab_lesson(page, cfg["lesson_match"]), 30, interval=0.3):
            # A late redirect to the sign-in page looks identical to a missing entry.
            if lms_state(page) == "out":
                raise Failure("Session expired. Run:  ./labrefresh --login")
            dump(context, "no-lesson")
            raise Failure(
                f"Could not find a syllabus entry matching {cfg['lesson_match']!r}. "
                "Check lesson_match in config.json."
            )
        # The button shows within ~2s of a click that registered; a click that
        # landed before the page was interactive is cheaper to redo than to wait out.
        if launch_lab(page):
            break
        log("  no 'Retake the lesson' button yet; selecting the lesson again")
    else:
        dump(context, "no-retake")
        raise Failure("Could not find the 'Retake the lesson' button on the page.")

    log("waiting for the lab to hand over a workspace URL (a few minutes is normal)")
    url = poll(lambda: find_workspace(context), int(cfg["lab_wait_seconds"]), interval=1,
               label="the workspace URL")
    if not url:
        dump(context, "no-workspace")
        raise Failure(
            f"No workspace URL after {cfg['lab_wait_seconds']}s. The lab may be slow; "
            "raise lab_wait_seconds in config.json or retry."
        )
    log(f"workspace: {url}")
    return url.rstrip("/")


def find_lab_signin(context):
    """The href of the lab panel's "Databricks Workspace" link, or None."""
    for page in list(context.pages):
        for frame in page.frames:
            found = LAB_SIGNIN_RE.search(frame.url or "")
            if not found:
                try:
                    found = LAB_SIGNIN_RE.search(frame.evaluate(
                        "() => document.querySelector('a[href*=\"/idp/databricks.php\"]')?.href || ''"
                    ))
                except Exception:
                    continue
            if found:
                return found.group(0)
    return None


def session_cookies(context, workspace):
    host = urlsplit(workspace).hostname
    return {
        (c.get("name"), c.get("value"))
        for c in context.cookies([workspace])
        if (c.get("name") or "").lower() not in NON_SESSION_COOKIES
        and (c.get("domain") or "").lstrip(".") == host
    }


def sign_in_to_workspace(context, page, workspace):
    """Sign in to the lab's workspace the way its "Databricks Workspace" link does.

    The lab panel also signs in inside its own iframe, but that iframe is
    cross-site, so its cookies never reach a top-level tab (and headless Chromium
    blocks them outright). Opening the same IdP-initiated SAML link top-level
    makes the session cookie first-party. Starting from the workspace's own
    login page instead does not work: Vocareum answers that SP-initiated request
    with "No workspace found".
    """
    link = poll(lambda: find_lab_signin(context), 30, label="the lab's workspace link")
    if not link:
        dump(context, "no-signin-link")
        raise Failure("The lab panel never showed its 'Databricks Workspace' link. Retry.")

    # The profile keeps DBAUTH from earlier labs on this same host, so only a
    # cookie that changes from here on proves this sign-in worked.
    stale = session_cookies(context, workspace)
    log("signing in to the workspace through the lab")
    try:
        page.goto(link, wait_until="domcontentloaded")
    except Exception:
        pass  # the IdP page auto-posts onward and can interrupt its own load
    if not poll(lambda: session_cookies(context, workspace) - stale, 90, label="the workspace sign-in"):
        dump(context, "no-workspace-session")
        raise Failure(
            "The lab never signed in to its workspace, so the gateway would just show a "
            "login page. Retry, or run --headed to watch the lab start."
        )
    log("  signed in to the workspace")


def model_page_url(workspace, model):
    """Unity Gateway's page for one model: system.ai.claude-opus-5-5 ->
    <workspace>/explore/model-services/system/ai/claude-opus-5-5"""
    parts = model.split(".")
    if len(parts) != 3 or not all(parts):
        raise Failure(
            f"model {model!r} is not a Unity Catalog name like 'system.ai.claude-opus-5-5'. "
            "Copy it from the model's page in Unity Gateway (the copy icon next to its name)."
        )
    return f"{workspace}/explore/model-services/" + "/".join(quote(p, safe="") for p in parts)


def open_model_page(context, page, workspace, model):
    """Open the model's Unity Gateway page. Returns the page, or None if it loaded
    but not as expected (the token API fallback can still work then)."""
    page.goto(model_page_url(workspace, model), wait_until="domcontentloaded")
    host = urlsplit(workspace).hostname
    short = model.split(".")[-1].lower()

    def state():
        text = text_of(page, 2000).lower()
        # Checked ahead of the URL, because Databricks serves this *as* login.html.
        if "no workspace found" in text and urlsplit(page.url).hostname == host:
            return "missing"
        if "login.html" in (page.url or ""):
            return "login"
        if "continue with sso" in text or ("log in" in text and "continue" in text):
            return "login"
        if "use model" in text and short in text:
            return "ready"
        return None

    seen = poll(state, 60, label="the model's Unity Gateway page")
    if seen == "ready":
        return page
    if seen == "missing":
        dump(context, "no-workspace-host")
        raise Failure(
            f"{workspace} is not a workspace - Databricks answered 'No workspace "
            "found'. The lab's workspace URL was misread (its data-plane host looks "
            "almost identical), so nothing was changed. Retry."
        )
    if seen == "login":
        dump(context, "workspace-login")
        raise Failure(
            "The workspace showed its login page instead of Unity Gateway. With "
            "--gateway-only that means its session expired: run without it."
        )
    log("  the model page did not show 'Use model'; falling back to the token API")
    return None


def token_from_body(body):
    try:
        value = json.loads(body).get("token_value") or ""
    except Exception:
        value = ""
    found = TOKEN_RE.search(value) or TOKEN_RE.search(body or "")
    return found.group(0) if found else None


def mint_via_api(page, headers):
    """Mint a key the way the page's own button does: POST /ajax-api/2.0/token/create.

    The web UI authenticates that call with its session cookie plus the
    x-csrf-token header it sends on every request, which we copied off the wire.
    """
    if not headers.get("x-csrf-token"):
        return None
    try:
        status, body = page.evaluate(
            """async ([headers, body]) => {
                const r = await fetch('/ajax-api/2.0/token/create', {
                    method: 'POST', credentials: 'include',
                    headers: Object.assign({'Content-Type': 'application/json'}, headers),
                    body: JSON.stringify(body)});
                return [r.status, await r.text()];
            }""",
            [headers, {"comment": "Claude Code (refresh_lab.py)", "lifetime_seconds": TOKEN_LIFETIME}],
        )
    except Exception as exc:
        log(f"  token API call failed: {exc}")
        return None
    if status != 200:
        log(f"  token API answered HTTP {status}")
        return None
    return token_from_body(body)


def mint_via_clipboard(context, page, workspace):
    """Last resort: the snippet's copy button puts the unmasked key on the
    clipboard. This overwrites whatever was on your real clipboard."""
    try:
        context.grant_permissions(["clipboard-read", "clipboard-write"], origin=workspace)
        page.locator('[data-testid="read-only-code-block_custom-action-button"], '
                     '[data-testid*="copy-button"]').first.click(timeout=3000)
        page.wait_for_timeout(600)
        found = TOKEN_RE.search(page.evaluate("() => navigator.clipboard.readText()") or "")
        return found.group(0) if found else None
    except Exception:
        return None


def find_token(page):
    # Read text, not HTML: the key is split across syntax-highlighting spans.
    for frame in list(page.frames):
        found = TOKEN_RE.search(re.sub(r"\s+", "", text_of(frame, 2000)))
        if found:
            return found.group(0)
    # Fallback for when the reveal button could not be clicked: the value is
    # sometimes in the DOM while the UI still renders it as bullets. Dropping the
    # tags rejoins a key split across highlighting spans.
    for frame in list(page.frames):
        try:
            markup = re.sub(r"<[^>]+>|\s+", "", frame.content())
        except Exception:
            continue
        found = TOKEN_RE.search(markup)
        if found:
            return found.group(0)
    return None


def get_token(context, cfg, page, workspace):
    """Mint a personal access token from the model's Unity Gateway page.

    The page's cURL tab has a "Generate Access Token" button that calls
    /ajax-api/2.0/token/create and splices the key into the snippet - masked,
    with no reveal button. So the key is read from that call's response rather
    than from the screen. Fallbacks: the same API called directly, then the
    snippet's copy button.
    """
    host = urlsplit(workspace).hostname
    captured, headers = [], {}

    def on_request(request):
        if urlsplit(request.url).hostname == host:
            for name in ("x-csrf-token", "x-databricks-org-id"):
                value = request.headers.get(name)
                if value:
                    headers[name] = value

    def on_response(response):
        if "/2.0/token/create" in response.url and response.request.method == "POST":
            try:
                token = token_from_body(response.text())
            except Exception:
                token = None
            if token:
                captured.append(token)

    context.on("request", on_request)
    context.on("response", on_response)
    try:
        ready = open_model_page(context, page, workspace, cfg["model"])
        token = None
        if ready:
            # The Coding agents tab now only offers the OAuth-based `ug` CLI; the
            # key button lives on the cURL (and Python) tabs.
            for tab in (r"^curl$", r"^python$"):
                try:
                    page.get_by_role("tab", name=re.compile(tab, re.I)).first.click(timeout=8000)
                except Exception:
                    continue
                if click_any(page, [r"generate access token", r"generate (api )?key",
                                    r"generate token"], timeout=8000):
                    token = poll(lambda: captured[-1] if captured else find_token(page), 30,
                                 label="the new access token")
                    break
            if token:
                log("  read the key from the token-create response")
        if not token:
            poll(lambda: headers.get("x-csrf-token"), 15)
            token = mint_via_api(page, headers)
            if token:
                log("  minted the key through the workspace token API")
        if not token and ready:
            token = mint_via_clipboard(context, page, workspace)
            if token:
                log("  read the key from the snippet's copy button")
    finally:
        for event, handler in (("request", on_request), ("response", on_response)):
            try:
                context.remove_listener(event, handler)
            except Exception:
                pass

    if not token:
        dump(context, "no-token")
        raise Failure(
            "Could not get an access token from Unity Gateway. Run with --headed to "
            "watch, and see the debug/ screenshots."
        )
    log(f"api key: {mask(token)}")
    return token


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would resend the key headers to wherever a redirect points."""

    def redirect_request(self, *args, **kwargs):
        return None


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
            # Claude Code sends an apiKeyHelper's output in both headers.
            "x-api-key": token,
            "content-type": "application/json",
            "anthropic-version": "2023-06-01",
            "x-databricks-use-coding-agent-mode": "true",
        },
    )
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=60) as response:
            log(f"verified: gateway answered HTTP {response.status}")
            return True
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 401, 403) or 300 <= exc.code < 400:
            log(f"verify FAILED: gateway rejected the key (HTTP {exc.code})")
            return False
        # Any other status (429, 5xx) still proves the key authenticated.
        log(f"verified: key accepted (gateway returned HTTP {exc.code})")
        return True
    except Exception as exc:
        log(f"could not verify (network issue: {exc}) - continuing")
        return True


def helper_paths(cfg):
    """(helper script, key store), both next to the settings file."""
    folder = cfg["settings_file"].parent
    return folder / "labrefresh-helper.py", folder / "labrefresh-key"


def helper_command(cfg):
    """The apiKeyHelper line. Claude Code runs it with /bin/sh, or cmd on Windows."""
    script, _ = helper_paths(cfg)
    if sys.platform == "win32":
        python = getattr(sys, "_base_executable", None) or sys.executable
        return f'"{python}" -I -S "{script}" "{cfg["settings_file"]}"'
    # The system Python outlives venv rebuilds and Homebrew upgrades.
    python = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
    return shlex.join([python, "-I", "-S", str(script), str(cfg["settings_file"])])


def write_atomic(path, text, mode=0o600):
    """Replace path in one step, so a failed write leaves the old file intact."""
    temp = path.with_name(path.name + ".tmp")
    temp.unlink(missing_ok=True)
    try:
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def key_store_text(path, url, token):
    """The new pair first, plus the previous one for sessions that have not reloaded.

    Each key stays bound to its own URL, so the file is safe to read at any point
    between this write and the settings write.
    """
    try:
        old = path.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        old = []
    previous = [line for line in old if len(line.split()) == 2 and line.split()[0] != url]
    return "".join(f"{line}\n" for line in [f"{url} {token}", *previous[:1]])


def patch_settings(cfg, workspace, token, dry_run):
    """Point Claude Code at the new lab so that running sessions follow along.

    The key goes through apiKeyHelper, which Claude Code re-runs after a 401 or
    403. A key in env.ANTHROPIC_AUTH_TOKEN is not re-read that way, and
    CLAUDE_CODE_USE_GATEWAY pins the URL and key a session started with.
    """
    target = cfg["settings_file"]
    settings = {}
    if target.exists():
        try:
            settings = json.loads(target.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise Failure(f"{target} is not valid JSON ({exc}); fix or move it first.")

    script, store = helper_paths(cfg)
    existing = settings.get("apiKeyHelper")
    if existing and existing != helper_command(cfg) and str(script) not in existing:
        raise Failure(f"{target} already has a different apiKeyHelper; remove it to use labrefresh.")
    settings["apiKeyHelper"] = helper_command(cfg)

    url = f"{workspace}/ai-gateway/anthropic"
    env = settings.setdefault("env", {})
    # Gateway mode sent Anthropic no telemetry; keep it that way unless you chose otherwise.
    env.setdefault("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    env["ANTHROPIC_MODEL"] = cfg["model"]
    env["ANTHROPIC_CUSTOM_HEADERS"] = "x-databricks-use-coding-agent-mode: true"
    env.update(cfg.get("extra_env") or {})
    # Set after extra_env: the key is only ever bound to the lab's own gateway.
    env["ANTHROPIC_BASE_URL"] = url
    # Blank, not removed: a token exported in a shell would otherwise outrank the helper.
    env["ANTHROPIC_AUTH_TOKEN"] = ""
    env.pop("CLAUDE_CODE_USE_GATEWAY", None)
    body = json.dumps(settings, indent=4) + "\n"

    if dry_run:
        log("--dry-run: nothing written. Would have written:")
        print(body.replace(token, mask(token)))
        return

    target.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(script, (HERE / "key_helper.py").read_text(encoding="utf-8"))
    # Key before settings: a session that sees the new URL must already find its key.
    write_atomic(store, key_store_text(store, url, token))
    mode = 0o644
    if target.exists():
        mode = target.stat().st_mode & 0o777
        backup = target.with_suffix(".json.bak")
        shutil.copy2(target, backup)
        backup.chmod(0o600)  # older settings files held the key itself
    write_atomic(target, body, mode)
    log(f"updated {target}")


def cmd_login(cfg):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        context = launch(playwright, cfg, headless=False)
        page = context.pages[0] if context.pages else context.new_page()
        try:
            page.goto(cfg["lesson_url"] or ENROLLMENTS_URL, wait_until="domcontentloaded")
        except Exception:
            pass
        print(
            "\n" + "=" * 72
            + "\n  Sign in in the browser window that just opened."
            "\n  Finish any MFA / one-time-code step there."
            "\n  This exits on its own a few seconds after it sees you are signed in."
            "\n  (Ctrl+C also works - your session is saved either way.)\n"
            + "=" * 72 + "\n",
            flush=True,
        )

        def open_pages():
            return [p for p in context.pages if not p.is_closed()]

        def cookie_names():
            try:
                return {c.get("name") for c in context.cookies()}
            except Exception:
                return set()

        # Whatever is already in the jar belongs to the old session, so only a
        # cookie that turns up later proves *this* sign-in went through.
        before, seen_cookie = cookie_names(), False

        def signed_in():
            nonlocal seen_cookie
            if LMS_AUTH_COOKIE in cookie_names() - before:
                seen_cookie = True  # sticky: outlives the browser window
            states = [lms_state(p) for p in open_pages()]
            if "in" in states:
                return True
            if "out" in states:
                return False  # a sign-in form is still on screen
            # SSO can land on any page, and none of the markers are guaranteed
            # there - the cookie is what actually settles it.
            return seen_cookie

        deadline, streak, ok, announced = time.time() + 900, 0, False, time.time()
        try:
            while time.time() < deadline:
                streak = streak + 1 if signed_in() else 0
                if streak >= 2:
                    ok = True
                    break
                if not open_pages():
                    # Closing the window is how most people finish, so decide from
                    # the cookie instead of calling it a failure.
                    log("the browser window was closed")
                    ok = seen_cookie
                    break
                if time.time() - announced > 30:
                    at = open_pages()[0].url[:70] if open_pages() else "no window"
                    log(f"still waiting for sign-in... {int(deadline - time.time())}s "
                        f"left [cookie={'yes' if seen_cookie else 'no'}] {at}")
                    announced = time.time()
                time.sleep(1.5)
        except KeyboardInterrupt:
            log("interrupted - checking whether the sign-in completed")
            ok = signed_in()
        finally:
            # Closing flushes the session to browser-profile/.
            try:
                context.close()
            except Exception:
                pass

    if ok:
        log("signed in - session saved")
        return 0
    log("no completed sign-in detected - run --check to confirm, or try --login again")
    return 1


def cmd_check(cfg):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        context = launch(playwright, cfg, headless=True)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(cfg["lesson_url"] or ENROLLMENTS_URL, wait_until="domcontentloaded")
            ok = wait_lms_state(page, timeout=30) == "in"
            log("session is valid" if ok else "session is EXPIRED - run --login")
            return 0 if ok else 1
        finally:
            context.close()


def run_once(cfg, args):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        context = launch(playwright, cfg, headless=not args.headed)
        try:
            if args.gateway_only:
                workspace = args.gateway_only.rstrip("/")
                page = context.new_page()
            else:
                workspace = get_workspace(context, cfg)
                page = context.new_page()
                sign_in_to_workspace(context, page, workspace)
            token = get_token(context, cfg, page, workspace)
        finally:
            try:
                context.close()
            except Exception:
                pass
    return workspace, token


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--login", action="store_true",
                        help="interactive sign-in, then run the refresh straight away")
    parser.add_argument("--login-only", action="store_true",
                        help="interactive sign-in only; do not refresh afterwards")
    parser.add_argument("--check", action="store_true", help="report whether the session is still valid")
    parser.add_argument("--gateway-only", metavar="URL", help="skip the LMS; use this workspace")
    parser.add_argument("--dry-run", action="store_true", help="do not write the settings file")
    parser.add_argument("--headed", action="store_true", help="show the browser window")
    parser.add_argument("--retries", type=int, default=2, help="retry a failed run this many times")
    parser.add_argument("--no-verify", action="store_true", help="skip the live key test")
    parser.add_argument(
        "--if-older-than",
        type=float,
        metavar="HOURS",
        help="for the scheduler: do nothing when the last success or attempt is newer than this",
    )
    args = parser.parse_args()

    try:
        if args.if_older_than is not None:
            reason = not_due(args.if_older_than)
            if reason:
                log(reason)
                return 0
        # Recorded before any browser or network work. If it cannot be written,
        # stop here rather than let every scheduled check try again.
        if not (args.check or args.dry_run or args.login_only):
            try:
                write_stamp(ATTEMPT_PATH)
            except OSError as exc:
                print(f"\nERROR: cannot write {ATTEMPT_PATH}: {exc}\n", file=sys.stderr)
                return 1
        require_playwright()
        cfg = load_config()

        if args.login or args.login_only:
            # cmd_login closes its browser before returning, which flushes the
            # session to browser-profile/ - so the refresh below can reuse it.
            status = cmd_login(cfg)
            if status != 0 or args.login_only:
                return status
            log("starting the refresh with the new session")
            time.sleep(3)  # let the closed browser release its profile lock
        require_session(cfg)
        if args.check:
            return cmd_check(cfg)

        clear_debug()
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

        try:
            patch_settings(cfg, workspace, token, args.dry_run)
            if not args.dry_run:
                write_stamp(STAMP_PATH)
        except OSError as exc:
            raise Failure(f"Could not save the new key: {exc}")
        log("done - running Claude Code sessions pick up the new key")
        notify("Lab key refreshed.")
        return 0

    except Failure as exc:
        print(f"\nERROR: {exc}\n", file=sys.stderr)
        text = str(exc)
        notify(text[:180])
        if any(word in text.lower() for word in ("sign in", "sign-in", "session expired", "--login")):
            ping_iphone("Sign in on your Mac. The lab session expired.")
        return 1
    except Exception as exc:
        if type(exc).__name__ == "TargetClosedError":
            print("\nERROR: The browser closed before the lab was ready.\n", file=sys.stderr)
            return 1
        raise
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
