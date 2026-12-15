"""Unit and hygiene tests for muse-mode."""

from __future__ import annotations

import os
import re
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from muse_mode import cli, dispatcher, drainer, receipt_runner


def make_fake_sender(directory: Path, name: str, body: str) -> Path:
    p = directory / name
    p.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return p


class TestMuseMode(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.queue = self.tmp_path / "queue"
        self.state = self.tmp_path / "state"
        self.flag = self.state / "muse_mode.flag"
        self.orig_env = dict(os.environ)
        os.environ["MUSE_QUEUE_ROOT"] = str(self.queue)
        os.environ["MUSE_MODE_STATE_DIR"] = str(self.state)
        os.environ["MUSE_MODE_FLAG"] = str(self.flag)
        os.environ["MUSE_SKIP_RUNTIME_CONTROL"] = "1"
        dispatcher.ensure_dirs(self.queue)
        dispatcher.set_muse_mode("on", reason="unit_test", flag_path=self.flag)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self.orig_env)
        self.tmp.cleanup()

    def test_hard_kill_switch_when_off(self) -> None:
        dispatcher.set_muse_mode("off", flag_path=self.flag)
        fail_sender = make_fake_sender(self.tmp_path, "fail.sh", 'echo "BAD" >&2\nexit 99')
        os.environ["MUSE_UI_SENDER_BIN"] = str(fail_sender)
        (self.queue / "inbox" / "p0_interactive" / "p0_test.md").write_text("hi", encoding="utf-8")

        sub = dispatcher.submit_to_muse_ui("hi", job_id="p0_test", priority="p0", queue_root=self.queue, ui_sender=fail_sender)
        self.assertFalse(sub["ok"])
        self.assertEqual(sub["error"], "muse_mode_off")
        self.assertEqual(sub["fallback"], "execute_locally")

        rc_d, pay_d = dispatcher.drain_next_ticket(queue_root=self.queue, ui_sender=fail_sender)
        self.assertEqual(rc_d, 0)
        self.assertEqual(pay_d["state"], "muse_mode_off")
        self.assertEqual(drainer.drain_once(self.queue), 0)

        cli_rc = cli.main(["exec", "--prompt", "test", "--label", "blocked"])
        self.assertEqual(cli_rc, 78)

    def test_pause_resume_and_user_active_guard(self) -> None:
        args_log = self.tmp_path / "args.txt"
        active_sender = make_fake_sender(
            self.tmp_path,
            "active.sh",
            f'echo "$*" >> "{args_log}"\n'
            'case "$*" in\n'
            '  *--check*) echo \'{"ok":true,"screen_locked":false,"accessibility":true,"muse_running":true,"muse_busy":false}\'; exit 0 ;;\n'
            '  *) echo \'{"ok":false,"error":"user_active","user_idle_seconds":2.0}\'; exit 77 ;;\n'
            'esac',
        )
        (self.queue / "inbox" / "p2_bulk" / "p2_bg.md").write_text("- **Workspace:** `/tmp/repo`\n- **Caller:** `daemon:cron`\n", encoding="utf-8")
        rc, pay = dispatcher.drain_next_ticket(queue_root=self.queue, ui_sender=active_sender)
        self.assertEqual(rc, 0)
        self.assertEqual(pay["state"], "paused_user_active")
        self.assertIn("--require-user-idle", args_log.read_text(encoding="utf-8"))

        pst = dispatcher.set_muse_pause("30m", reason="typing", flag_path=self.flag, now_ts=100.0)
        self.assertTrue(pst["paused"])
        self.assertTrue(dispatcher.get_pause_status(self.flag, now_ts=1000.0)["paused"])
        self.assertFalse(dispatcher.get_pause_status(self.flag, now_ts=2000.0)["paused"])

        dispatcher.set_muse_pause("15m", flag_path=self.flag)
        rc_p, pay_p = dispatcher.drain_next_ticket(queue_root=self.queue, ui_sender=active_sender)
        self.assertEqual(rc_p, 0)
        self.assertEqual(pay_p["state"], "muse_paused")
        self.assertEqual(drainer.drain_once(self.queue), 0)

        dispatcher.clear_muse_pause(self.flag)
        self.assertFalse(dispatcher.get_pause_status(self.flag)["paused"])

    def test_who_cancel_dead_letter_receipt_and_teardown(self) -> None:
        t1 = self.queue / "inbox" / "p1_repair" / "p1_alpha.md"
        t2 = self.queue / "inbox" / "p2_bulk" / "p2_beta.md"
        t1.write_text("- **Workspace:** `/tmp/a`\n- **Caller:** `chat:main`\n", encoding="utf-8")
        t2.write_text("- **Workspace:** `/tmp/b`\n- **Caller:** `daemon:watcher`\n", encoding="utf-8")

        items = dispatcher.inspect_queue_items(self.queue)
        self.assertEqual([i["caller"] for i in items], ["chat:main", "daemon:watcher"])

        fail_sender = make_fake_sender(
            self.tmp_path,
            "fail_ui.sh",
            'case "$*" in\n'
            '  *--check*) echo \'{"ok":true,"screen_locked":false,"accessibility":true,"muse_running":true,"muse_busy":false}\'; exit 0 ;;\n'
            '  *) echo \'{"ok":false,"error":"empty_output"}\'; exit 1 ;;\n'
            'esac',
        )
        for attempt in (1, 2):
            rc_f, pay_f = dispatcher.drain_next_ticket(queue_root=self.queue, ui_sender=fail_sender, max_attempts=3)
            self.assertEqual(rc_f, 1)
            self.assertEqual(pay_f["attempts"], attempt)
        rc_dl, pay_dl = dispatcher.drain_next_ticket(queue_root=self.queue, ui_sender=fail_sender, max_attempts=3)
        self.assertEqual(rc_dl, 1)
        self.assertEqual(pay_dl["state"], "dead_lettered")
        self.assertTrue((self.queue / "failed" / "p1_alpha.md").is_file())
        self.assertTrue((self.queue / "done" / "p1_alpha.done.json").is_file())

        c_res = dispatcher.cancel_jobs("p2_beta", queue_root=self.queue)
        self.assertEqual(c_res["cancelled_count"], 1)

        t3 = self.queue / "inbox" / "p0_interactive" / "p0_wrap.md"
        t3.write_text("wrap", encoding="utf-8")
        rc_w, rec_w = receipt_runner.run_ticket_command(
            job_id="p0_wrap",
            command=[sys.executable, "-c", "print('WRAP_OK')"],
            workspace=self.tmp_path,
            queue_root=self.queue,
        )
        self.assertEqual(rc_w, 0)
        self.assertEqual(rec_w["status"], "ok")
        self.assertIn("WRAP_OK", rec_w["summary"])

        (self.queue / "inbox" / "p0_interactive" / "p0_extra.md").write_text("extra", encoding="utf-8")
        td = dispatcher.teardown_muse_runtime(queue_root=self.queue, flag_path=self.flag, stop_app=False, unload_drainer=False)
        self.assertFalse(td["enabled"])
        self.assertEqual(td["cancelled_count"], 1)
        self.assertFalse(self.flag.exists())

        doc = dispatcher.run_doctor(queue_root=self.queue, ui_sender=fail_sender)
        self.assertEqual(len(doc["checks"]), 7)

    def test_repo_has_zero_dashes_and_zero_private_strings(self) -> None:
        banned_dashes = ("\u2014", "\u2013")
        secret_patterns = (
            re.compile(r"\x2fUsers\x2f[A-Za-z0-9._-]+"),
            re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+\b"),
            re.compile(r"\b(?:sk_live|sk_test|gho_|ghp_|xoxb-|AKIA)[A-Za-z0-9_-]{8,}\b"),
        )
        for path in ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for ch in banned_dashes:
                self.assertNotIn(ch, text, f"Banned dash {ch!r} found in {path}")
            for pat in secret_patterns:
                m = pat.search(text)
                if m is not None:
                    self.fail(f"Disallowed literal {m.group(0)!r} found in {path}")


if __name__ == "__main__":
    unittest.main()
