### SPDX-License-Identifier: GPL-2.0-or-later

"""Archive a complete KPI campaign, compare baselines, and emit JSON/JUnit."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

from .kpi_baseline import number
from .kpi_campaign import evaluate, text


def strict_json(path):
    def reject(value):
        raise ValueError("non-finite JSON number: " + value)
    with open(path, encoding="utf-8") as stream:
        return json.load(stream, parse_constant=reject)


def digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def context(evidence, config):
    """Only compare like-for-like systems/instruments across software releases."""
    env = evidence["environment"]
    keys = ("system", "node", "role", "topology_id", "configuration_id")
    identity = {key: env[key] for key in keys}
    identity["wire_ports"] = config["wire_ports"]
    identity["downstream_ports"] = config.get("downstream_ports", [])
    identity["policy"] = config.get("policy", {})
    identity["holdover_measurement"] = {
        key: evidence.get("holdover_error", {}).get(key)
        for key in ("kind", "model_id", "metric_name", "instrument", "reference", "calibration_id")
    }
    identity["downstream_measurement"] = {
        key: evidence.get("downstream", {}).get(key)
        for key in ("method", "instrument", "reference", "calibration_id")
    }
    return identity


def numeric_metrics(results):
    """Flatten explicit lower-is-better quantities; do not compare categorical states numerically."""
    values = {}
    for result in results:
        if result["result"] is not True:
            raise ValueError("only complete passing KPI results can form a regression baseline")
        name = result["id"].rsplit("/", 1)[-1]
        analysis = result["analysis"]
        if name == "offset":
            for port, row in analysis["interfaces"].items():
                values["offset/{}/ns".format(port)] = row["max_abs_offset_ns"]
        elif name == "cpu":
            values["cpu/mean/millicpus"] = analysis["mean_millicpus"]
            values["cpu/max-interval/millicpus"] = analysis["max_interval_millicpus"]
        elif name == "holdover-entry":
            for port, value in analysis["entry_upper_bound_s_by_port"].items():
                values["holdover-entry/{}/s".format(port)] = value
        elif name == "holdover-time-error":
            values["holdover-error/ns"] = analysis["max_absolute_error_with_uncertainty_ns"]
        elif name == "event-latency":
            values["event-latency/s"] = analysis["max_latency_upper_bound_s"]
        elif name == "downstream-cte":
            for port, value in analysis["max_absolute_cte_with_uncertainty_ns_by_port"].items():
                values["downstream-cte/{}/ns".format(port)] = value
    return {key: number(value, key) for key, value in values.items()}


def compare(current, baseline, tolerances):
    """Require explicit tolerances, including a meaningful absolute allowance at zero."""
    if current["context"] != baseline["context"]:
        raise ValueError("baseline topology, node, configuration, policy, or instrumentation differs")
    old, new = baseline["numeric_metrics"], current["numeric_metrics"]
    if set(old) != set(new):
        raise ValueError("baseline KPI/port set differs")
    comparisons = {}
    for key, value in new.items():
        tolerance = tolerances[key]  # No invented default tolerance.
        absolute = number(tolerance["absolute"], key + " absolute tolerance")
        relative = number(tolerance["relative"], key + " relative tolerance")
        prior = number(old[key], key + " baseline")
        if min(absolute, relative, prior, value) < 0:
            raise ValueError("KPI values and regression tolerances must be nonnegative")
        allowance = max(absolute, abs(prior) * relative)
        comparisons[key] = {"baseline": prior, "current": value, "allowance": allowance,
                            "result": value <= prior + allowance}
    return {"result": all(row["result"] for row in comparisons.values()), "metrics": comparisons}


def write_json(path, value):
    with open(path, "x", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write("\n")


def soak_health(evidence):
    health = evidence["health"]
    env = evidence["environment"]
    if any(health[key] != env[key] for key in ("system", "node", "role", "ocp_version")):
        raise ValueError("soak health record belongs to a different system/node/role/version")
    timestamp = number(health["observed_at"], "soak health time")
    restored = number(evidence["fault"]["restoration_verified_at"], "verified restoration time")
    if not restored <= timestamp <= restored + 900:
        raise ValueError("soak health record is stale or outside the campaign")
    return all(health[key] is True for key in ("node_ready", "ptp_daemon_ready", "ptp_role_verified"))


def archive(evidence, config, root, baseline=None, initial=False, development=False):
    """Keep every run, including failed/incomplete runs; never replace a baseline implicitly."""
    from testdrive.junit.create import junit

    if sum((baseline is not None, initial, development)) != 1:
        raise ValueError("choose an existing baseline, explicit initial baseline, or development mode")
    expected_system = text(config["expected_system"], "expected lab system")
    if evidence["environment"]["system"] != expected_system:
        raise ValueError("campaign belongs to a different lab system")
    synthetic = evidence["environment"].get("evidence_kind") != "lab"
    if synthetic and not development:
        raise ValueError("synthetic evidence cannot establish an operational lab baseline")
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:12]
    directory = root / run_id
    directory.mkdir(mode=0o700)
    results = evaluate(evidence, config)
    if not development:
        try:
            healthy = soak_health(evidence)
            health_case = {"result": healthy, "reason": None if healthy else "soak health check failed"}
        except (KeyError, TypeError, ValueError) as error:
            health_case = {"result": "error", "reason": str(error)}
        health_case.update(id="kpi/{}/soak-health".format(config["role"]), analysis=evidence.get("health", {}))
        results.append(health_case)
    report = {
        "schema_version": 1, "run_id": run_id, "environment": evidence["environment"],
        "evidence_sha256": digest(evidence), "config_sha256": digest(config),
        "context": context(evidence, config), "results": results,
        "development": development, "initial_baseline": initial,
    }
    try:
        report["numeric_metrics"] = numeric_metrics(results)
        if baseline is not None:
            if (baseline.get("schema_version") != 1 or baseline.get("development") is not False
                    or baseline.get("passed") is not True):
                raise ValueError("reference baseline must be a complete passing lab run")
            report["comparison"] = compare(report, baseline, config["regression_tolerances"])
        else:
            report["comparison"] = {"result": True, "reason": "explicit initial baseline" if initial else "development"}
    except (KeyError, TypeError, ValueError) as error:
        report["comparison"] = {"result": "error", "reason": str(error)}
    report["passed"] = all(row["result"] is True for row in results) and report["comparison"]["result"] is True
    comparison = {"id": "kpi/{}/baseline-comparison".format(config["role"]),
                  "result": report["comparison"]["result"],
                  "reason": report["comparison"].get("reason") if report["comparison"]["result"] == "error"
                  else (None if report["comparison"]["result"] is True else "KPI regression"),
                  "analysis": report["comparison"]}
    write_json(directory / "evidence.json", evidence)
    write_json(directory / "config.json", config)
    write_json(directory / "report.json", report)
    with open(directory / "results.jsonl", "x", encoding="utf-8") as stream:
        for result in results + [comparison]:
            stream.write(json.dumps(result, allow_nan=False) + "\n")
    with open(directory / "results.junit", "x", encoding="utf-8") as stream:
        stream.write(junit("PTP KPI Campaign", results + [comparison], hostname=evidence["environment"]["node"]))
    if not report["passed"]:
        write_json(directory / "failure-alert.json", {"run_id": run_id, "role": config["role"],
                                                      "status": "failed", "report": "report.json"})
    # The immutable report itself is the initial reference. Promotion into CI
    # configuration is explicit; failed runs never move a 'latest' pointer.
    return directory, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--evidence", required=True)
    parser.add_argument("--archive-root", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--baseline")
    mode.add_argument("--initial-baseline", action="store_true")
    mode.add_argument("--development", action="store_true")
    args = parser.parse_args()
    try:
        baseline = strict_json(args.baseline) if args.baseline else None
        directory, report = archive(strict_json(args.evidence), strict_json(args.config), args.archive_root,
                                    baseline, args.initial_baseline, args.development)
    except (OSError, KeyError, TypeError, ValueError) as error:
        print("KPI campaign failed: {}".format(error), file=sys.stderr)
        return 1
    print(json.dumps({"run_id": report["run_id"], "passed": report["passed"], "archive": str(directory)}))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    # Raw lab evidence is archived privately by default.
    os.umask(0o077)
    sys.exit(main())
