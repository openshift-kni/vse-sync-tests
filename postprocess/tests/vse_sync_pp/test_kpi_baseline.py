### SPDX-License-Identifier: GPL-2.0-or-later

"""CNF-26447 baseline boundaries, data integrity, and live log formats."""

from copy import deepcopy
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from vse_sync_pp.kpi_baseline import evaluate, parse_offsets, parse_process_snapshot
from vse_sync_pp.kpi_collect import collect, select_pod


ROOT = Path(__file__).resolve().parents[3]
EXAMPLES = ROOT / "tests/kpi/T-GM/examples"
PARAMETERS = {
    "min-test-duration/s": 60, "max-sample-gap/s": 10,
    "limit/ns": 100, "clock-class": 6, "limit/millicpus": 20,
}


def baseline():
    """A full one-minute window containing two independently checked PHCs."""
    return {
        "schema_version": 1, "role": "T-GM", "started_at": 1000, "finished_at": 1060,
        "interfaces": ["eno8703np0", "enp108s0f0np0"], "errors": [],
        "snapshots": [{
            "timestamp": 1000 + second, "uptime_s": 2000 + second, "hz": 100,
            "clock_class": 6, "processes": {"100": {"cpu_ticks": 100 + second, "start_ticks": 50}},
        } for second in range(0, 61, 5)],
        "offsets": [{
            "timestamp": 1000 + second, "interface": interface,
            "offset_ns": -99, "state": "s2", "gnss_available": True,
        } for second in range(0, 61, 5) for interface in ("eno8703np0", "enp108s0f0np0")],
    }


def process_output(pid=100, ticks=100):
    fields = ["S"] + ["0"] * 19
    fields[11], fields[12], fields[19] = str(ticks), "5", "50"
    return "CLK_TCK 100\nUPTIME 2000.00 1.00\nPROC {} (ptp4l) {}\n clockClass 6\n".format(pid, " ".join(fields))


class TestBaseline(TestCase):
    def setUp(self):
        self.data = baseline()

    def check(self, metric, expected):
        result = evaluate(self.data, metric, PARAMETERS)
        self.assertEqual(result["result"], expected, result)
        json.dumps(result, allow_nan=False)
        return result

    def test_valid_window_all_metrics(self):
        for metric in ("offset", "clock-class", "cpu"):
            with self.subTest(metric=metric):
                self.check(metric, True)

    def test_positive_and_negative_offset_boundary_fail(self):
        for value in (-100, 100, -101, 101):
            with self.subTest(offset=value):
                self.data["offsets"][0]["offset_ns"] = value
                self.check("offset", False)

    def test_one_failing_card_is_not_hidden(self):
        self.data["offsets"][1]["offset_ns"] = 101
        result = self.check("offset", False)
        self.assertTrue(result["analysis"]["interfaces"]["eno8703np0"]["result"])
        self.assertFalse(result["analysis"]["interfaces"]["enp108s0f0np0"]["result"])

    def test_batched_log_timestamps_preserve_all_values(self):
        row = deepcopy(self.data["offsets"][0])
        self.data["offsets"].insert(1, row)
        self.check("offset", True)
        row["offset_ns"] = 100
        self.check("offset", False)

    def test_repeated_timestamp_does_not_fill_missing_window(self):
        row = self.data["offsets"][0]
        self.data["offsets"] = [deepcopy(row) for _ in range(100)]
        self.check("offset", "error")

    def test_missing_interface_is_error(self):
        self.data["interfaces"].append("missing")
        self.check("offset", "error")

    def test_unlocked_servo_fails(self):
        self.data["offsets"][0]["state"] = "s0"
        self.check("offset", False)

    def test_no_gnss_fails_even_with_zero_offset(self):
        self.data["offsets"][0].update(offset_ns=0, gnss_available=False)
        self.check("offset", False)

    def test_legacy_log_without_gnss_flag(self):
        for row in self.data["offsets"]:
            row["gnss_available"] = None
        self.check("offset", True)

    def test_absent_or_gapped_offset_stream_is_error(self):
        for rows in ([], self.data["offsets"][:2], self.data["offsets"][:2] + self.data["offsets"][-2:]):
            with self.subTest(rows=len(rows)):
                self.data["offsets"] = rows
                self.check("offset", "error")

    def test_nonfinite_offset_is_error(self):
        for value in (float("nan"), float("inf"), True, "1", None):
            with self.subTest(value=value):
                self.data["offsets"][0]["offset_ns"] = value
                self.check("offset", "error")

    def test_clock_class_must_always_be_six(self):
        self.data["snapshots"][3]["clock_class"] = 7
        self.check("clock-class", False)

    def test_clock_class_must_be_integer(self):
        self.data["snapshots"][0]["clock_class"] = 6.0
        self.check("clock-class", "error")

    def test_clock_measurement_method_is_explicit(self):
        result = self.check("clock-class", True)
        self.assertIn("on-wire ANNOUNCE not captured", result["analysis"]["measurement_method"])

    def test_cpu_exact_limit_fails(self):
        # 10 ticks / 100 Hz / 5 seconds = 0.020 CPU = 20 millicpus.
        for index, row in enumerate(self.data["snapshots"]):
            row["processes"]["100"]["cpu_ticks"] = 100 + 10 * index
        result = self.check("cpu", False)
        self.assertEqual(result["analysis"]["max_interval_millicpus"], 20)

    def test_cpu_sums_multiple_processes(self):
        for row in self.data["snapshots"]:
            row["processes"]["200"] = deepcopy(row["processes"]["100"])
        result = self.check("cpu", False)
        self.assertEqual(result["analysis"]["mean_millicpus"], 20)

    def test_single_cpu_spike_is_not_averaged_away(self):
        self.data["snapshots"][-1]["processes"]["100"]["cpu_ticks"] += 10
        result = self.check("cpu", False)
        self.assertLess(result["analysis"]["mean_millicpus"], 20)

    def test_restarted_or_missing_process_is_error(self):
        for changes in ({"start_ticks": 51}, {"cpu_ticks": 0}):
            with self.subTest(changes=changes):
                self.data = baseline()
                self.data["snapshots"][-1]["processes"]["100"].update(changes)
                self.check("cpu", "error")
        self.data["snapshots"][-1]["processes"] = {}
        self.check("cpu", "error")

    def test_uptime_or_tick_frequency_invalid_is_error(self):
        for field, value in (("uptime_s", 2000), ("hz", 0), ("hz", 1000)):
            with self.subTest(field=field, value=value):
                self.data = baseline()
                self.data["snapshots"][-1][field] = value
                self.check("cpu", "error")

    def test_missing_short_or_out_of_order_samples_are_errors(self):
        corruptions = [
            lambda data: data.update(snapshots=[]),
            lambda data: data.update(finished_at=1059),
            lambda data: data["snapshots"].reverse(),
            lambda data: data.update(snapshots=data["snapshots"][:1] + data["snapshots"][-1:]),
            lambda data: data["snapshots"][0].update(timestamp=999),
            lambda data: data.update(errors=["pod restarted"]),
            lambda data: data.update(role="T-BC"),
        ]
        for corrupt in corruptions:
            for metric in ("offset", "clock-class", "cpu"):
                with self.subTest(corrupt=corrupt, metric=metric):
                    self.data = baseline()
                    corrupt(self.data)
                    self.check(metric, "error")

    def test_saved_accept_and_reject_examples(self):
        for filename, expected in (("accept.json", True), ("reject.json", False)):
            with (EXAMPLES / filename).open() as stream:
                self.data = json.load(stream)
            for metric in ("offset", "clock-class", "cpu"):
                with self.subTest(filename=filename, metric=metric):
                    self.check(metric, expected)


class TestBaselineParsers(TestCase):
    def test_original_and_enhanced_ts2phc(self):
        lines = [
            "2026-12-15T14:49:31.000620508Z ts2phc[1797346171]:[ts2phc.0.config] "
            "eno8703np0 nmea_status true offset 0 s2",
            "2026-12-15T14:49:32Z ts2phc[1797346172.12]: [ts2phc.0.config] eno8703np0 master offset -99 s3 freq 0",
            "2026-12-15T14:49:33Z ts2phc[1797346173]: /dev/ptp4 offset 12 s2 freq 0",
            "2026-12-15T14:49:33Z I1215 state updated for ts2phc: port eno8703np0 state=s2 offset=0",
            "2026-12-15T14:49:33Z ts2phc[1797346173]: other offset 999 s0",
        ]
        rows = parse_offsets(lines, ["eno8703np0", "/dev/ptp4"])
        self.assertEqual([row["offset_ns"] for row in rows], [0, -99, 12])
        self.assertEqual([row["gnss_available"] for row in rows], [True, None, None])
        self.assertLess(rows[0]["timestamp"], rows[1]["timestamp"])

    def test_unknown_offset_format_is_error(self):
        for line in (
            "2026-12-15T14:49:31Z ts2phc[123]: eno8703np0 offset bad s2",
            "bad-timestamp ts2phc[123]: eno8703np0 offset 1 s2",
            "2026-12-15T14:49:31Z ts2phc[123]: eno8703np0 nmea_status unknown offset 1 s2",
        ):
            with self.subTest(line=line), self.assertRaises(ValueError):
                parse_offsets([line], ["eno8703np0"])

    def test_process_counter_fields(self):
        result = parse_process_snapshot(process_output())
        self.assertEqual(result["processes"], {"100": {"cpu_ticks": 105, "start_ticks": 50}})
        self.assertEqual(result["clock_class"], 6)
        self.assertEqual(result["hz"], 100)

    def test_missing_or_duplicate_snapshot_fields(self):
        for output in ("", "clockClass 6", process_output() + "clockClass 7\n",
                       process_output().replace("CLK_TCK 100", "CLK_TCK 0")):
            with self.subTest(output=output), self.assertRaises(ValueError):
                parse_process_snapshot(output)


class TestPassiveCollection(TestCase):
    @staticmethod
    def pod(name="linuxptp-daemon-one", restart=0):
        return {"metadata": {"name": name, "uid": "uid-one"}, "spec": {"nodeName": "node"},
                "status": {"phase": "Running", "containerStatuses": [
                    {"name": "linuxptp-daemon-container", "ready": True, "restartCount": restart}]}}

    @patch("vse_sync_pp.kpi_collect.run_oc")
    def test_selects_one_ready_pod_on_requested_node(self, oc):
        oc.return_value = json.dumps({"items": [self.pod()]})
        self.assertEqual(select_pod([], "node"), ("linuxptp-daemon-one", "uid-one", 0))
        with self.assertRaises(ValueError):
            select_pod([], "different-node")

    @patch("vse_sync_pp.kpi_collect.run_oc")
    def test_ambiguous_or_unready_pod_rejected(self, oc):
        for pods in ([self.pod(), self.pod("linuxptp-daemon-two")], []):
            oc.return_value = json.dumps({"items": pods})
            with self.assertRaises(ValueError):
                select_pod([], "node")
        pod = self.pod()
        pod["status"]["containerStatuses"][0]["ready"] = False
        oc.return_value = json.dumps({"items": [pod]})
        with self.assertRaises(ValueError):
            select_pod([], "node")

    @patch("vse_sync_pp.kpi_collect.time.sleep")
    @patch("vse_sync_pp.kpi_collect.time.time", side_effect=[1000, 1060])
    @patch("vse_sync_pp.kpi_collect.time.monotonic", side_effect=[0, 0, 0, 60])
    @patch("vse_sync_pp.kpi_collect.run_oc")
    def test_pod_restart_is_recorded_as_collection_error(self, oc, monotonic, walltime, sleep):
        oc.side_effect = [json.dumps({"items": [self.pod()]}), process_output(), process_output(),
                          json.dumps({"items": [self.pod(restart=1)]}), ""]
        result = collect([], "node", ["eno8703np0"], 60, 5, "/var/run/ptp4l.0.config")
        self.assertIn("restarted", result["errors"][0])
        for call in oc.call_args_list:
            self.assertNotIn("apply", call.args[1])
            self.assertNotIn("delete", call.args[1])
