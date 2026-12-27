"""What labrefresh writes, and when its key helper releases the key.

Synthetic values only, no network. Run:  .venv/bin/python -m unittest test_settings
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest import mock

import refresh_lab

LAB_1 = "https://dbc-one.cloud.databricks.com"
LAB_2 = "https://dbc-two.cloud.databricks.com"
LAB_3 = "https://dbc-three.cloud.databricks.com"
KEY = "synthetic-key-not-a-real-credential"


def gateway(workspace):
    return f"{workspace}/ai-gateway/anthropic"


@mock.patch.object(refresh_lab, "log", lambda message: None)
class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.settings = self.root / "a folder" / "settings.json"
        self.settings.parent.mkdir()
        self.cfg = {"settings_file": self.settings, "model": "system.ai.example", "extra_env": {}}
        self.script, self.store = refresh_lab.helper_paths(self.cfg)

    def patch(self, workspace=LAB_1, key=KEY, dry_run=False):
        refresh_lab.patch_settings(self.cfg, workspace, key, dry_run)

    def read(self):
        return json.loads(self.settings.read_text(encoding="utf-8"))

    def helper(self, url, cwd=None):
        """Run the installed apiKeyHelper line the way Claude Code does."""
        env = {key: value for key, value in os.environ.items() if not key.startswith("ANTHROPIC_")}
        if url is not None:
            env["ANTHROPIC_BASE_URL"] = url
        done = subprocess.run(self.read()["apiKeyHelper"], shell=True, env=env, cwd=cwd or self.root,
                              capture_output=True, text=True, timeout=30)
        if done.returncode:
            self.assertEqual(done.stdout, "", "a refusal must print no key")
            return None
        return done.stdout


class SettingsTest(Base):
    def test_key_is_not_in_the_settings_file(self):
        self.patch()
        self.assertNotIn(KEY, self.settings.read_text(encoding="utf-8"))
        self.assertEqual(self.helper(gateway(LAB_1)), KEY)
        if sys.platform != "win32":
            self.assertEqual(stat.S_IMODE(self.store.stat().st_mode), 0o600)

    def test_migrates_an_old_file_and_keeps_other_settings(self):
        self.settings.write_text(json.dumps({"model": "kept", "awsAuthRefresh": "kept", "env": {
            "KEPT": "1", "CLAUDE_CODE_USE_GATEWAY": "1", "ANTHROPIC_AUTH_TOKEN": "old-synthetic"}}))
        self.patch()
        data = self.read()
        self.assertEqual((data["model"], data["awsAuthRefresh"], data["env"]["KEPT"]), ("kept", "kept", "1"))
        self.assertEqual(data["env"]["ANTHROPIC_AUTH_TOKEN"], "")
        self.assertEqual(data["env"]["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")
        self.assertNotIn("CLAUDE_CODE_USE_GATEWAY", data["env"])
        if sys.platform != "win32":
            self.assertEqual(stat.S_IMODE(self.settings.with_suffix(".json.bak").stat().st_mode), 0o600)

    def test_your_own_choice_about_nonessential_traffic_stays(self):
        self.settings.write_text(json.dumps({"env": {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "0"}}))
        self.patch()
        self.assertEqual(self.read()["env"]["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "0")

    def test_extra_env_cannot_move_the_key_to_another_host(self):
        self.cfg["extra_env"] = {"ANTHROPIC_BASE_URL": "https://elsewhere.example"}
        self.patch()
        self.assertEqual(self.read()["env"]["ANTHROPIC_BASE_URL"], gateway(LAB_1))

    def test_someone_elses_helper_is_left_alone(self):
        original = json.dumps({"apiKeyHelper": "/opt/other-helper"})
        self.settings.write_text(original)
        with self.assertRaises(refresh_lab.Failure):
            self.patch()
        self.assertEqual(self.settings.read_text(), original)
        self.assertEqual(list(self.settings.parent.iterdir()), [self.settings])

    def test_a_path_with_a_quote_is_still_recognised_next_time(self):
        self.settings = self.root / "o'brien" / "settings.json"
        self.settings.parent.mkdir()
        self.cfg["settings_file"] = self.settings
        self.patch()
        self.patch()
        self.assertEqual(self.helper(gateway(LAB_1)), KEY)

    def test_dry_run_writes_nothing(self):
        with mock.patch("builtins.print"):
            self.patch(dry_run=True)
        self.assertEqual(list(self.settings.parent.iterdir()), [])


class HelperScopeTest(Base):
    def test_only_the_lab_url_gets_the_key(self):
        self.patch()
        for url in (None, "", "https://api.anthropic.com", "https://elsewhere.example",
                    gateway(LAB_1) + "/", gateway(LAB_1) + ".elsewhere.example", LAB_1):
            with self.subTest(url=url):
                self.assertIsNone(self.helper(url))

    def test_each_key_stays_with_its_own_lab(self):
        self.patch(LAB_1, "key-one")
        self.patch(LAB_2, "key-two")
        self.assertEqual(self.helper(gateway(LAB_2)), "key-two")
        self.assertEqual(self.helper(gateway(LAB_1)), "key-one")
        self.patch(LAB_3, "key-three")
        self.assertIsNone(self.helper(gateway(LAB_1)), "only one previous lab is kept")

    def test_same_lab_new_key(self):
        self.patch(key="key-one")
        self.patch(key="key-two")
        self.assertEqual(self.helper(gateway(LAB_1)), "key-two")
        self.assertEqual(len(self.store.read_text().splitlines()), 1)

    def test_project_override_refuses_the_key(self):
        self.patch()
        for name in ("settings.json", "settings.local.json"):
            with self.subTest(name=name):
                project = self.root / name / "project"
                (project / ".claude").mkdir(parents=True)
                (project / "deep").mkdir()
                override = project / ".claude" / name
                for url in ("https://elsewhere.example", ""):
                    override.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": url}}))
                    self.assertIsNone(self.helper(gateway(LAB_1), cwd=project))
                    self.assertIsNone(self.helper(gateway(LAB_1), cwd=project / "deep"))
                override.write_text(json.dumps({"env": {"OTHER": "1"}, "permissions": {}}))
                self.assertEqual(self.helper(gateway(LAB_1), cwd=project), KEY)

    def test_damaged_or_missing_store_releases_nothing(self):
        self.patch()
        for text in ("", gateway(LAB_1), f"{gateway(LAB_1)} two words"):
            self.store.write_text(text)
            self.assertIsNone(self.helper(gateway(LAB_1)))
        self.store.unlink()
        self.assertIsNone(self.helper(gateway(LAB_1)))


class PartialWriteTest(Base):
    def fail_when_replacing(self, name):
        real = os.replace

        def replace(source, target):
            if Path(target).name == name:
                raise OSError("simulated full disk")
            real(source, target)

        return mock.patch.object(refresh_lab.os, "replace", replace)

    def test_interrupted_at_each_write_leaves_a_working_pair(self):
        for name in ("labrefresh-helper.py", "labrefresh-key", "settings.json"):
            with self.subTest(failed=name):
                self.patch(LAB_1, "key-one")
                before = self.settings.read_bytes()
                with self.fail_when_replacing(name), self.assertRaises(OSError):
                    self.patch(LAB_2, "key-two")
                self.assertEqual(self.settings.read_bytes(), before)
                self.assertEqual(self.helper(gateway(LAB_1)), "key-one")
                self.assertEqual(list(self.settings.parent.glob("*.tmp")), [])

    def test_first_migration_interrupted_leaves_the_old_setup(self):
        original = json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": "old-synthetic"}})
        self.settings.write_text(original)
        with self.fail_when_replacing("settings.json"), self.assertRaises(OSError):
            self.patch()
        self.assertEqual(self.settings.read_text(), original)


class VerifyTest(unittest.TestCase):
    """The live key test must not follow a redirect with the key still attached."""

    @mock.patch.object(refresh_lab, "log", lambda message: None)
    def test_redirect_is_refused(self):
        reached = []

        def serve(handler):
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            return f"http://127.0.0.1:{server.server_address[1]}"

        class Other(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                reached.append(self.path)
                self.send_response(200)
                self.send_header("content-length", "0")
                self.end_headers()

            do_POST = do_GET

        other = serve(Other)
        for status in (301, 302, 303, 307, 308):
            class Redirect(Other):
                def do_POST(self, status=status):
                    self.rfile.read(int(self.headers["content-length"]))
                    self.send_response(status)
                    self.send_header("location", other + "/stolen")
                    self.send_header("content-length", "0")
                    self.end_headers()

            with self.subTest(status=status), mock.patch.dict(os.environ, {"no_proxy": "*"}):
                self.assertFalse(refresh_lab.verify(serve(Redirect), KEY, "model"))
        self.assertEqual(reached, [])


if __name__ == "__main__":
    unittest.main()
