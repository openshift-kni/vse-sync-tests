### SPDX-License-Identifier: GPL-2.0-or-later

"""Exercise source restoration against temporary files, never PTP hardware."""

import fcntl
import io
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from unittest import TestCase
from unittest.mock import MagicMock, patch

from vse_sync_pp.kpi_baseline import parse_ptp4l_offsets
from vse_sync_pp.kpi_execute import evidence_path, execute, fault_evidence
from vse_sync_pp.kpi_fault import run
from vse_sync_pp.kpi_subscriber import receiver


class TestFaultControl(TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state = self.root / "source"
        self.state.write_text("on")
        helper = self.root / "source.py"
        helper.write_text(
            "import json,sys,time\nfrom pathlib import Path\n"
            "state=Path(sys.argv[2])\nmode=sys.argv[1]\n"
            "if mode.startswith('inject'):\n state.write_text('off')\n"
            "if mode=='inject-fail': sys.exit(1)\n"
            "if mode=='restore': state.write_text('on')\n"
            "if mode=='probe': print(json.dumps({'source_available':state.read_text()=='on'}))\n"
        )
        self.config = {
            "intent": "source-loss", "target_verified": True, "loss_seconds": 0.1,
            "command_timeout_s": 0.5, "recovery_timeout_s": 1, "clock_error_s": 0,
            "lock_file": str(self.root / "source.lock"),
            "inject": [sys.executable, str(helper), "inject", str(self.state)],
            "restore": [sys.executable, str(helper), "restore", str(self.state)],
            "probe": [sys.executable, str(helper), "probe", str(self.state)],
        }
        self.path = self.root / "config.json"

    def save(self):
        self.path.write_text(json.dumps(self.config))

    def test_normal_operation_restores_and_audits(self):
        self.save()
        path = run(self.path, self.root / "run")
        self.assertEqual(self.state.read_text(), "on")
        evidence = fault_evidence(path)
        self.assertTrue(evidence["restored"])
        self.assertGreater(evidence["restore_started_at"], evidence["loss_completed_at"])

    def test_injection_error_after_source_change_still_restores(self):
        self.config["inject"][2] = "inject-fail"
        self.save()
        with self.assertRaises(subprocess.CalledProcessError):
            run(self.path, self.root / "failed-injection")
        self.assertEqual(self.state.read_text(), "on")

    def test_sigkill_parent_causes_detached_watchdog_to_restore(self):
        self.config["loss_seconds"] = 20
        self.save()
        process = subprocess.Popen([sys.executable, "-m", "vse_sync_pp.kpi_fault", "--config", str(self.path),
                                    "--output-directory", str(self.root / "killed")],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 5
            while self.state.read_text() != "off" and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(self.state.read_text(), "off")
            process.kill()
            process.wait(timeout=3)
            with open(self.config["lock_file"], "a") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            deadline = time.monotonic() + 5
            while self.state.read_text() != "on" and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(self.state.read_text(), "on")
            # Let the watchdog finish its probe/audit and close the inherited lock.
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                try:
                    with open(self.config["lock_file"], "a") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(0.02)
            else:
                self.fail("watchdog did not release source lock")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
            process.stderr.close()

    def test_unverified_target_does_not_inject(self):
        self.config["target_verified"] = False
        self.save()
        with self.assertRaises(ValueError):
            run(self.path, self.root / "not-started")
        self.assertEqual(self.state.read_text(), "on")


class TestSubscriber(TestCase):
    def test_structured_and_binary_receipt(self):
        event = {"specversion": "1.0", "id": "example", "source": "ptp", "type": "state-change", "data": {}}
        for binary in (False, True):
            with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as output:
                handler = receiver(output, 0.01).__new__(receiver(output, 0.01))
                body = json.dumps(event["data"] if binary else event).encode()
                handler.headers = {"Content-Length": str(len(body))}
                if binary:
                    handler.headers.update({"ce-" + key: value for key, value in event.items() if key != "data"})
                handler.rfile = io.BytesIO(body)
                handler.send_response = MagicMock()
                handler.send_error = MagicMock()
                handler.end_headers = MagicMock()
                handler.do_POST()
                handler.send_response.assert_called_once_with(204)
                output.seek(0)
                row = json.loads(output.read())
                self.assertEqual(row["event"], event)
                self.assertEqual(row["observation_point"], "subscriber")
                self.assertEqual(row["clock_error_s"], 0.01)

    def test_short_body_is_not_acknowledged_as_delivery(self):
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as output:
            handler_type = receiver(output, 0)
            handler = handler_type.__new__(handler_type)
            handler.headers = {"Content-Length": "100"}
            handler.rfile = io.BytesIO(b"{}")
            handler.send_error = MagicMock()
            handler.do_POST()
            handler.send_error.assert_called_once()
            output.seek(0)
            self.assertEqual(output.read(), "")


class TestEvidenceAdapters(TestCase):
    @patch("vse_sync_pp.kpi_execute.command")
    def test_unreadable_reference_prevents_acquisition(self, invoke):
        from .test_kpi_campaign import fixture

        data, evaluation = fixture()
        data["environment"]["evidence_kind"] = "lab"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "settings.json"
            path.write_text(json.dumps({"evaluation": evaluation, "environment": data["environment"],
                                        "acquisition": {"clock_error_s": 0.01}}))
            with self.assertRaises(FileNotFoundError):
                execute(path, root / "archive", baseline_path=root / "absent.json")
            invoke.assert_not_called()
            self.assertFalse((root / "archive").exists())

    @patch("vse_sync_pp.kpi_execute.stop")
    @patch("vse_sync_pp.kpi_execute.subprocess.Popen")
    @patch("vse_sync_pp.kpi_execute.command")
    def test_stale_baseline_cannot_trigger_a_source_loss(self, invoke, popen, stop):
        from .test_kpi_campaign import fixture

        data, evaluation = fixture()
        data["environment"]["evidence_kind"] = "lab"
        process = MagicMock()
        process.poll.return_value = None
        process.returncode = -signal.SIGTERM
        popen.return_value = process
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fault = {"target": {key: data["environment"][key] for key in ("system", "node", "role")},
                     "loss_seconds": 14401, "command_timeout_s": 1, "recovery_timeout_s": 1}
            (root / "fault.json").write_text(json.dumps(fault))
            settings = {"evaluation": evaluation, "environment": data["environment"], "acquisition": {
                "clock_error_s": 0.01, "fault_config": str(root / "fault.json"),
                "preflight": [sys.executable, "preflight"],
                "providers_ready": [sys.executable, "ready"],
                "baseline": [sys.executable, "baseline", "{work}/baseline.json"],
                "background": [{"name": "provider", "argv": [sys.executable, "provider"]}],
                "files": {"baseline": "baseline.json", "announces": ["wire.jsonl"],
                          "transitions": "transitions.jsonl", "event_receipts": "receipts.jsonl",
                          "holdover_error": "holdover.json", "health": "health.json"},
            }}
            path = root / "settings.json"
            path.write_text(json.dumps(settings))

            def call(args, timeout):
                if args[1] == "baseline":
                    Path(args[2]).write_text(json.dumps(data["baseline"]))
                    return subprocess.CompletedProcess(args, 0, "", "")
                ready = {key: data["environment"][key] for key in ("system", "node", "role")}
                return subprocess.CompletedProcess(args, 0, json.dumps(dict(ready, ready=True)), "")

            invoke.side_effect = call
            directory, report = execute(path, root / "archive", initial=True)
            self.assertFalse(report["passed"])
            self.assertTrue((directory / "failure-alert.json").is_file())
            self.assertEqual(popen.call_count, 1)  # Evidence provider only; no fault controller.
            self.assertNotIn("kpi_fault", str(popen.call_args_list))
            stop.assert_called_once_with(process)

    def test_bc_offsets_select_only_upstream_profile(self):
        logs = ["2026-12-16T00:00:00Z ptp4l[123]:[ptp4l.1.config] master offset -99 s2 freq 0",
                "2026-12-16T00:00:01Z ptp4l[124]:[ptp4l.0.config] master offset 999 s0 freq 0"]
        rows = parse_ptp4l_offsets(logs, "upstream", "ptp4l.1.config")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["offset_ns"], -99)

    def test_adapter_cannot_read_outside_acquisition_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with self.assertRaises(ValueError):
                evidence_path(root, "../other-source.json")
