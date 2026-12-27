#!/usr/bin/env python3
"""labrefresh's apiKeyHelper: print the lab key only for the lab's own gateway.

labrefresh copies this file next to your Claude Code settings, beside
labrefresh-key, which holds one "base-url key" pair per line, newest first.
Claude Code runs it as:  python -I -S labrefresh-helper.py <user settings.json>

It prints nothing, so no key is sent, when ANTHROPIC_BASE_URL is not a lab URL
on file, or when a project settings file points Claude Code somewhere else.
The project check is needed because Claude Code runs the helper once before it
applies project settings, and then sends that cached key to their URL.
"""

import json
import os
import sys
from pathlib import Path


def configured_url(path):
    """env.ANTHROPIC_BASE_URL from a settings file, or None when it sets none."""
    try:
        with open(path, encoding="utf-8-sig") as handle:
            return json.load(handle)["env"]["ANTHROPIC_BASE_URL"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def refuse(reason):
    sys.exit(f"labrefresh: {reason}; not sending the lab key.")


def main():
    user_settings = os.path.realpath(sys.argv[1])
    url = os.environ.get("ANTHROPIC_BASE_URL", "")
    store = Path(__file__).resolve().with_name("labrefresh-key")
    pairs = [line.split() for line in store.read_text(encoding="utf-8").splitlines()]
    key = next((pair[1] for pair in pairs if len(pair) == 2 and pair[0] == url), None)
    if key is None:
        refuse("ANTHROPIC_BASE_URL is not a lab gateway on file")

    here = Path.cwd()
    for folder in (here, *here.parents):
        for name in ("settings.json", "settings.local.json"):
            path = folder / ".claude" / name
            if os.path.realpath(path) != user_settings and configured_url(path) not in (None, url):
                refuse(f"{path} points Claude Code at another host")
    sys.stdout.write(key)


if __name__ == "__main__":
    main()
