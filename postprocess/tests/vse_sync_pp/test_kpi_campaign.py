### SPDX-License-Identifier: GPL-2.0-or-later

"""Full-duration synthetic campaigns; no clock or network changes are made."""

import struct
import tempfile
from datetime import datetime, timezone
import gzip
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import TestCase
from xml.etree import ElementTree as ET

from vse_sync_pp.kpi_campaign import evaluate
from vse_sync_pp.kpi_run import archive, compare, context, numeric_metrics
from vse_sync_pp.kpi_wire import announce_payload, ethernet_announce


IDENTITY = "001122fffe334455"


def payload(clock_class=6, domain=24, port=1, identity=IDENTITY):
    value = bytearray(64)
    value[0], value[1], value[4], value[48] = 11, 2, domain, clock_class
    struct.pack_into("!H", value, 2, len(value))
    value[20:28] = bytes.fromhex(identity)
    struct.pack_into("!H", value, 28, port)
    value[53:61] = bytes.fromhex(identity)
    return bytes(value)


def fixture(role="T-GM"):
    locked, holdover = (6, 7) if role == "T-GM" else (135, 165)
    source = "/cluster/node/fixture-node/sync/sync-status/sync-state"
    config = {
        "role": role, "expected_system": "synthetic", "event_resources": [source],
        "event_type": "event.sync.sync-status.synchronization-state-change",
        "wire_ports": {"out1": {"clock_identity": IDENTITY, "port_number": 1, "domain": 24}},
        "downstream_ports": ["out1"],
    }
    data = {
        "schema_version": 2,
        "environment": {"system": "synthetic", "node": "fixture-node", "role": role,
                        "ocp_version": "5.1.0-rc.0", "topology_id": "fixture-topology",
                        "configuration_id": "fixture-config", "evidence_kind": "synthetic"},
        "errors": [],
        "baseline": {
            "schema_version": 1, "role": role, "started_at": 0, "finished_at": 60,
            "source": {"node": "fixture-node"}, "interfaces": ["upstream"], "errors": [],
            "snapshots": [{"timestamp": second, "clock_class": locked, "uptime_s": 1000 + second,
                           "hz": 100, "processes": {"1": {"start_ticks": 10, "cpu_ticks": second}}}
                          for second in range(0, 61, 5)],
            "offsets": [{"timestamp": second, "interface": "upstream", "offset_ns": -10, "state": "s2",
                         "gnss_available": role == "T-GM"} for second in range(0, 61, 5)],
        },
        "fault": {"loss_started_at": 100, "loss_completed_at": 100.5, "restore_started_at": 14700,
                  "restore_completed_at": 14701, "restoration_verified_at": 14710,
                  "restored": True, "loss_verified": True, "source_available_after_restore": True, "clock_error_s": 0},
        "announces": [],
        "holdover_error": {"kind": "model", "model_id": "synthetic-model", "metric_name": "predicted_te_ns",
                           "node": "fixture-node", "unit": "ns", "clock_error_s": 0, "samples": [
                               {"timestamp": 100.5 + second, "time_error_ns": second / 20, "uncertainty_ns": 2}
                               for second in range(0, 14401, 60)]},
        "downstream": {"method": "independent-instrument", "node": "fixture-node", "instrument": "fixture-meter",
                       "reference": "fixture-reference", "calibration_id": "fixture-calibration", "samples": [
                           {"timestamp": second, "port": "out1", "cte_ns": 20, "uncertainty_ns": 1}
                           for second in range(0, 61, 5)]},
        "transitions": [], "event_receipts": [],
    }
    for second in range(0, 15002, 5):
        state = locked if second < 105 or second >= 14705 else (holdover if second < 14600 else 248)
        data["announces"].append({"timestamp": second, "interface": "out1", "observation_point": "outgoing-wire",
                                  "clock_error_s": 0.01, "ptp_payload_hex": payload(state).hex()})
    for second, state in ((110, "HOLDOVER"), (14600, "FREERUN"), (14705, "LOCKED")):
        data["transitions"].append({"resource": source, "state": state, "occurred_at": second,
                                    "observation_point": "daemon-state", "clock_error_s": 0.01})
        event = {"specversion": "1.0", "id": state, "source": source, "type": config["event_type"],
                 "time": datetime.fromtimestamp(second + 0.1, timezone.utc).isoformat().replace("+00:00", "Z"),
                 "data": {"values": [{"ResourceAddress": source, "value": state,
                                      "data_type": "notification", "value_type": "enumeration"}]}}
        data["event_receipts"].append({"observation_point": "subscriber", "received_at": second + 0.25,
                                       "clock_error_s": 0.01, "event": event})
    return data, config


def result(data, config, metric):
    return next(row for row in evaluate(data, config) if row["id"].endswith("/" + metric))


class TestCampaign(TestCase):
    def test_reference_scripts_through_testdrive_for_both_roles(self):
        root = Path(__file__).resolve().parents[3]
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(root / "postprocess/src") + os.pathsep + str(root / "testdrive/src")
        environment["PATH"] = str(Path(sys.executable).parent) + os.pathsep + environment["PATH"]
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            for role, count in (("T-GM", 7), ("T-BC", 8)):
                config_path = root / "tests/kpi/campaign/examples" / (role + "-config.json")
                for status, expected in (("accept", True), ("reject", False)):
                    with gzip.open(root / "tests/kpi/campaign/examples" / (role + "-" + status + ".json.gz")) as stream:
                        (directory / "evidence.json").write_bytes(stream.read())
                    sequence = []
                    for line in (root / "tests/kpi" / role / "campaign.json").read_text().splitlines():
                        item = json.loads(line)
                        sequence.append([item[0], str(directory / "evidence.json"), str(config_path)])
                    (directory / "sequence.jsonl").write_text("".join(json.dumps(row) + "\n" for row in sequence))
                    completed = subprocess.run(
                        [sys.executable, "-m", "testdrive.run", "--basedir", str(root / "tests"),
                         "https://github.com/openshift-kni/vse-sync-tests/blob/main/tests/",
                         str(directory / "sequence.jsonl")],
                        capture_output=True, text=True, check=True, env=environment,
                    )
                    self.assertEqual(completed.stderr, "")
                    rows = [json.loads(line) for line in completed.stdout.splitlines()]
                    self.assertEqual(len(rows), count)
                    self.assertTrue(all(row["result"] is expected for row in rows), rows)

    def test_saved_full_duration_examples(self):
        root = Path(__file__).resolve().parents[3] / "tests/kpi/campaign/examples"
        for role in ("T-GM", "T-BC"):
            config = json.loads((root / (role + "-config.json")).read_text())
            for status, expected in (("accept", True), ("reject", False)):
                with gzip.open(root / (role + "-" + status + ".json.gz"), "rt") as stream:
                    data = json.load(stream)
                rows = evaluate(data, config)
                self.assertTrue(all(row["result"] is expected for row in rows), rows)

    def test_both_roles_all_required_kpis_pass(self):
        for role, count in (("T-GM", 7), ("T-BC", 8)):
            with self.subTest(role=role):
                data, config = fixture(role)
                rows = evaluate(data, config)
                self.assertEqual(len(rows), count)
                self.assertTrue(all(row["result"] is True for row in rows), rows)

    def test_missing_evidence_never_reduces_required_test_count(self):
        data, config = fixture("T-BC")
        for key in ("announces", "holdover_error", "event_receipts", "downstream"):
            data.pop(key)
        rows = evaluate(data, config)
        self.assertEqual(len(rows), 8)
        self.assertEqual(sum(row["result"] == "error" for row in rows), 6)

    def test_wire_matches_dut_identity_and_domain(self):
        data, config = fixture()
        for row in data["announces"]:
            row["ptp_payload_hex"] = payload(6, domain=25).hex()
        self.assertEqual(result(data, config, "locked-clock-class")["result"], "error")

    def test_local_pmc_does_not_substitute_for_wire(self):
        data, config = fixture()
        for row in data["announces"]:
            row["observation_point"] = "local-PMC"
        self.assertEqual(result(data, config, "locked-clock-class")["result"], "error")

    def test_packet_bytes_are_checked_instead_of_normalized_class(self):
        data, config = fixture()
        data["announces"][0]["ptp_payload_hex"] = payload(248).hex()
        data["announces"][0]["clock_class"] = 6
        self.assertIs(result(data, config, "locked-clock-class")["result"], False)

    def test_entry_delay_measured_from_before_injection(self):
        data, config = fixture()
        data["fault"]["loss_started_at"] = 60
        self.assertIs(result(data, config, "holdover-entry")["result"], False)

    def test_clock_uncertainty_is_part_of_entry_bound(self):
        data, config = fixture()
        for row in data["announces"]:
            row["clock_error_s"] = 30
        self.assertIs(result(data, config, "holdover-entry")["result"], False)

    def test_missing_freerun_or_recovery_fails(self):
        for replacement in (7, 248):
            data, config = fixture()
            for row in data["announces"]:
                if (replacement == 7 and 14600 <= row["timestamp"] < 14705
                        or replacement == 248 and row["timestamp"] >= 14705):
                    row["ptp_payload_hex"] = payload(replacement).hex()
            self.assertIs(result(data, config, "holdover-classes")["result"], False)

    def test_recovery_before_source_restoration_fails(self):
        data, config = fixture()
        for row in data["announces"]:
            if row["timestamp"] >= 14650:
                row["ptp_payload_hex"] = payload(6).hex()
        self.assertIs(result(data, config, "holdover-classes")["result"], False)

    def test_normal_delay_before_holdover_is_allowed(self):
        data, config = fixture()
        for row in data["announces"]:
            if 105 <= row["timestamp"] < 120:
                row["ptp_payload_hex"] = payload(6).hex()
        self.assertIs(result(data, config, "holdover-entry")["result"], True)
        self.assertIs(result(data, config, "holdover-classes")["result"], True)

    def test_unverified_restore_is_error(self):
        data, config = fixture()
        data["fault"]["restored"] = False
        for metric in ("holdover-entry", "holdover-classes", "holdover-time-error", "event-latency"):
            self.assertEqual(result(data, config, metric)["result"], "error")

    def test_short_holdover_is_not_four_hour_evidence(self):
        data, config = fixture()
        data["fault"].update(
            restore_started_at=14400, restore_completed_at=14401, restoration_verified_at=14405,
        )
        self.assertEqual(result(data, config, "holdover-time-error")["result"], "error")

    def test_time_error_bound_includes_uncertainty(self):
        data, config = fixture()
        data["holdover_error"]["samples"][-1].update(time_error_ns=1499, uncertainty_ns=2)
        self.assertIs(result(data, config, "holdover-time-error")["result"], False)
        data["holdover_error"]["samples"][-1].update(time_error_ns=-1500, uncertainty_ns=0)
        self.assertIs(result(data, config, "holdover-time-error")["result"], True)

    def test_model_identity_is_required(self):
        data, config = fixture()
        del data["holdover_error"]["model_id"]
        self.assertEqual(result(data, config, "holdover-time-error")["result"], "error")

    def test_measurement_requires_reference_and_calibration(self):
        data, config = fixture()
        data["holdover_error"].update(kind="measurement", instrument="meter", reference="GNSS")
        self.assertEqual(result(data, config, "holdover-time-error")["result"], "error")
        data["holdover_error"]["calibration_id"] = "traceable-calibration"
        self.assertIs(result(data, config, "holdover-time-error")["result"], True)

    def test_event_latency_uses_subscriber_receipt(self):
        data, config = fixture()
        data["event_receipts"][0]["received_at"] += 1
        self.assertIs(result(data, config, "event-latency")["result"], False)

    def test_proxy_publication_or_event_onset_is_insufficient(self):
        data, config = fixture()
        data["event_receipts"][0]["observation_point"] = "CEP-log"
        self.assertEqual(result(data, config, "event-latency")["result"], "error")
        data, config = fixture()
        data["transitions"][0]["observation_point"] = "CloudEvent-time"
        self.assertEqual(result(data, config, "event-latency")["result"], "error")

    def test_missing_event_state_is_not_a_latency_pass(self):
        data, config = fixture()
        data["event_receipts"].pop()
        self.assertEqual(result(data, config, "event-latency")["result"], "error")

    def test_queued_pre_transition_notification_is_not_a_pass(self):
        data, config = fixture()
        data["event_receipts"][0]["event"]["time"] = "1970-01-01T00:01:00Z"
        self.assertEqual(result(data, config, "event-latency")["result"], "error")

    def test_event_timestamp_uncertainty_matters(self):
        data, config = fixture()
        data["event_receipts"][0]["clock_error_s"] = 1
        self.assertIs(result(data, config, "event-latency")["result"], False)

    def test_daemon_recovery_requires_restored_source(self):
        data, config = fixture()
        data["transitions"][-1]["occurred_at"] = 14650
        data["event_receipts"][-1]["received_at"] = 14650.25
        data["event_receipts"][-1]["event"]["time"] = "1970-01-01T04:04:10.1Z"
        self.assertEqual(result(data, config, "event-latency")["result"], "error")

    def test_downstream_limit_and_missing_measurement(self):
        data, config = fixture("T-BC")
        data["downstream"]["samples"][0].update(cte_ns=30, uncertainty_ns=0)
        self.assertIs(result(data, config, "downstream-cte")["result"], True)
        data["downstream"]["samples"][0]["uncertainty_ns"] = 1
        self.assertIs(result(data, config, "downstream-cte")["result"], False)
        data["downstream"]["method"] = "ptp4l-offset"
        self.assertEqual(result(data, config, "downstream-cte")["result"], "error")


class TestWire(TestCase):
    def test_packet_fields(self):
        parsed = announce_payload(payload(135))
        self.assertEqual((parsed["clock_class"], parsed["domain"], parsed["source_clock_identity"]),
                         (135, 24, IDENTITY))

    def test_l2_and_double_vlan(self):
        ethernet = b"\x00" * 12
        self.assertEqual(ethernet_announce(ethernet + b"\x88\xf7" + payload())["clock_class"], 6)
        frame = ethernet + b"\x88\xa8\x00\x01\x81\x00\x00\x02\x88\xf7" + payload()
        self.assertEqual(ethernet_announce(frame)["clock_class"], 6)

    def test_udp_ipv4(self):
        ip = bytearray(20)
        ip[0], ip[9] = 0x45, 17
        struct.pack_into("!H", ip, 2, 20 + 8 + 64)
        udp = struct.pack("!HHHH", 320, 320, 72, 0) + payload()
        frame = b"\x00" * 12 + b"\x08\x00" + ip + udp
        self.assertEqual(ethernet_announce(frame)["clock_class"], 6)
        ip[6] = 0x20
        self.assertIsNone(ethernet_announce(b"\x00" * 12 + b"\x08\x00" + ip + udp))

    def test_invalid_length_version_and_packet_type(self):
        for value in (payload()[:60], b"\x0b\x01" + payload()[2:], b"\x0b"):
            with self.assertRaises(ValueError):
                announce_payload(value)
        self.assertIsNone(announce_payload(b"\x00" + payload()[1:]))


class TestRunArchive(TestCase):
    def test_operational_health_is_required_for_lab_baseline(self):
        data, config = fixture()
        data["environment"]["evidence_kind"] = "lab"
        with tempfile.TemporaryDirectory() as directory:
            _, report = archive(data, config, directory, initial=True)
            self.assertFalse(report["passed"])
            data["health"] = dict(data["environment"], observed_at=14800, node_ready=True,
                                  ptp_daemon_ready=True, ptp_role_verified=True)
            _, report = archive(data, config, directory, initial=True)
            self.assertTrue(report["passed"], report)
            data["health"]["node_ready"] = False
            _, report = archive(data, config, directory, initial=True)
            self.assertFalse(report["passed"])

    def test_health_before_fault_does_not_prove_recovered_soak(self):
        data, config = fixture()
        data["environment"]["evidence_kind"] = "lab"
        data["health"] = dict(data["environment"], observed_at=61, node_ready=True,
                              ptp_daemon_ready=True, ptp_role_verified=True)
        with tempfile.TemporaryDirectory() as directory:
            _, report = archive(data, config, directory, initial=True)
            self.assertFalse(report["passed"])
            health = next(row for row in report["results"] if row["id"].endswith("/soak-health"))
            self.assertEqual(health["result"], "error")

    def test_archive_positive_negative_and_junit_counts(self):
        data, config = fixture("T-BC")
        with tempfile.TemporaryDirectory() as directory:
            path, report = archive(data, config, directory, development=True)
            self.assertTrue(report["passed"], report)
            xml = ET.parse(path / "results.junit").getroot()
            self.assertEqual(xml.get("tests"), "9")
            self.assertEqual(xml.get("errors"), "0")
            original = (path / "evidence.json").read_bytes()
            data["holdover_error"]["samples"][-1]["time_error_ns"] = 1501
            failed_path, failed = archive(data, config, directory, development=True)
            self.assertFalse(failed["passed"])
            self.assertTrue((failed_path / "failure-alert.json").is_file())
            self.assertEqual((path / "evidence.json").read_bytes(), original)

    def test_synthetic_or_failed_run_cannot_be_lab_baseline(self):
        data, config = fixture()
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                archive(data, config, directory, initial=True)

    def test_compare_zero_baseline_and_missing_tolerance(self):
        old = {"context": {}, "numeric_metrics": {"offset/a/ns": 0}}
        new = {"context": {}, "numeric_metrics": {"offset/a/ns": 1}}
        tolerance = {"offset/a/ns": {"absolute": 1, "relative": 0.1}}
        self.assertTrue(compare(new, old, tolerance)["result"])
        new["numeric_metrics"]["offset/a/ns"] = 1.01
        self.assertFalse(compare(new, old, tolerance)["result"])
        with self.assertRaises(KeyError):
            compare(new, old, {})

    def test_cross_release_comparison_preserves_measurement_context(self):
        data, config = fixture()
        old_context = context(data, config)
        data["environment"]["ocp_version"] = "5.2"
        self.assertEqual(context(data, config), old_context)
        data["environment"]["topology_id"] = "different-topology"
        self.assertNotEqual(context(data, config), old_context)

    def test_failed_kpi_cannot_be_flattened_into_a_baseline(self):
        data, config = fixture()
        rows = evaluate(data, config)
        self.assertTrue(numeric_metrics(rows))
        rows[0]["result"] = False
        with self.assertRaises(ValueError):
            numeric_metrics(rows)
