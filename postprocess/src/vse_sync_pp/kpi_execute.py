### SPDX-License-Identifier: GPL-2.0-or-later

"""Execute a configured lab campaign with managed evidence providers.

Hardware/model/instrument endpoints belong in private lab configuration. A
preflight provider must verify the actual system/node/role before any fault.
Every provider is a bounded argv command, never an interpolated shell string.
"""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
from uuid import uuid4

from .kpi_fault import command
from .kpi_run import archive, compare, strict_json, write_json
from .kpi_campaign import evaluate, nonnegative


def argv(template, directory):
    if not isinstance(template, list) or not template or any(not isinstance(value, str) for value in template):
        raise ValueError("provider commands must be argv arrays")
    output = [value.replace("{work}", str(directory)) for value in template]
    if not output[0] or shutil.which(output[0]) is None:
        raise ValueError("provider executable is unavailable: {}".format(output[0]))
    return output


def evidence_path(directory, relative):
    path = (directory / relative).resolve()
    if path == directory or os.path.commonpath((str(directory), str(path))) != str(directory):
        raise ValueError("provider evidence path must stay inside the run directory")
    return path


def json_lines(path):
    with open(path, encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def fault_evidence(path):
    rows = json_lines(path)

    def at(action):
        return next(row["timestamp"] for row in rows if row["action"] == action)

    if any("failed" in row["action"] for row in rows):
        raise ValueError("fault restoration audit contains a failure")
    return {"loss_started_at": at("inject-start"), "loss_completed_at": at("loss-verified"),
            "restore_started_at": at("restore-start"), "restore_completed_at": at("restore-command-complete"),
            "restoration_verified_at": at("restore-verified"), "restored": True,
            "loss_verified": True, "source_available_after_restore": True,
            "clock_error_s": next(row["clock_error_s"] for row in rows if row["action"] == "inject-start")}


def stop(process, grace=5):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
        except ProcessLookupError:
            pass


def execute(settings_path, archive_root, baseline_path=None, initial=False):
    settings = strict_json(settings_path)
    config = settings["evaluation"]
    plan = settings["acquisition"]
    environment = settings["environment"]
    clock_error = nonnegative(plan["clock_error_s"], "acquisition clock uncertainty")
    if environment["system"] != config["expected_system"] or environment["role"] != config["role"]:
        raise ValueError("acquisition/evaluation target mismatch")
    if environment.get("evidence_kind") != "lab":
        raise ValueError("live executor requires a lab environment, not synthetic evidence")
    if sum((baseline_path is not None, initial)) != 1:
        raise ValueError("choose an existing reference or an explicit initial baseline")
    baseline = strict_json(baseline_path) if baseline_path else None
    if baseline is not None:
        if (baseline.get("schema_version") != 1 or baseline.get("development") is not False
                or baseline.get("passed") is not True
                or any(baseline["environment"][key] != environment[key] for key in ("system", "node", "role"))):
            raise ValueError("reference must be a passing lab run for the selected target")
        compare(baseline, baseline, config["regression_tolerances"])
    fault_config = strict_json(plan["fault_config"])
    if any(fault_config["target"][key] != environment[key] for key in ("system", "node", "role")):
        raise ValueError("source-loss hook target differs from the campaign target")
    if fault_config["loss_seconds"] < 14400:
        raise ValueError("full epic campaign requires a source-loss window of at least four hours")
    horizon = fault_config["loss_seconds"] + 3 * fault_config["command_timeout_s"] + 900
    root = Path(archive_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    work = root / ("acquisition-" + uuid4().hex)
    work.mkdir(mode=0o700)
    files = plan["files"]
    required = {"baseline", "announces", "transitions", "event_receipts", "holdover_error", "health"}
    if config["role"] == "T-BC":
        required.add("downstream")
    if not required <= set(files):
        raise ValueError("missing evidence file adapters: {}".format(sorted(required - set(files))))
    if not isinstance(files["announces"], list) or not files["announces"]:
        raise ValueError("one or more outgoing-wire evidence files are required")
    for key in required:
        for name in files[key] if isinstance(files[key], list) else [files[key]]:
            evidence_path(work, name)
    # Validate every executable before starting long-running readers or a fault.
    if not plan["background"]:
        raise ValueError("continuous evidence providers must be configured")
    for template in ([plan["preflight"], plan["providers_ready"], plan["baseline"]] + plan.get("finalize", [])
                     + [item["argv"] for item in plan["background"]]):
        argv(template, work)
    for item in plan["background"]:
        if not re.fullmatch(r"[a-z0-9_-]+", item["name"]):
            raise ValueError("provider name must be a simple lowercase identifier")
    checked = json.loads(command(argv(plan["preflight"], work), 60).stdout)
    if (checked.get("ready") is not True
            or any(checked.get(key) != environment[key] for key in ("system", "node", "role"))):
        raise ValueError("preflight did not verify actual lab system, node, role, and measurement readiness")
    write_json(work / "preflight.json", checked)
    processes = []
    streams = []
    fault_process = None
    document = {"schema_version": 2, "environment": environment, "errors": []}
    acquisition_started = time.time()
    try:
        for item in plan["background"]:
            stdout = open(work / (item["name"] + ".stdout"), "x", encoding="utf-8")
            stderr = open(work / (item["name"] + ".stderr"), "x", encoding="utf-8")
            streams.extend((stdout, stderr))
            process = subprocess.Popen(argv(item["argv"], work), stdout=stdout, stderr=stderr,
                                       stdin=subprocess.DEVNULL, start_new_session=True)
            processes.append((item["name"], process))
        if json.loads(command(argv(plan["providers_ready"], work), 60).stdout).get("ready") is not True:
            raise ValueError("wire capture, subscriber, transition, and measurement providers are not ready")
        command(argv(plan["baseline"], work), 300)
        document["baseline"] = strict_json(evidence_path(work, files["baseline"]))
        if (document["baseline"]["started_at"] < acquisition_started - clock_error
                or document["baseline"]["finished_at"] > time.time() + clock_error):
            raise ValueError("baseline is stale or outside the actual acquisition window")
        document["announces"] = [
            row for filename in files["announces"] for row in json_lines(evidence_path(work, filename))
        ]
        baseline_results = [row for row in evaluate(document, config)
                            if row["id"].rsplit("/", 1)[-1] in ("offset", "cpu", "locked-clock-class")]
        if len(baseline_results) != 3 or any(row["result"] is not True for row in baseline_results):
            raise ValueError("passive offset/CPU/on-wire clock-class checks must pass before source loss")
        if any(process.poll() is not None for _, process in processes):
            raise ValueError("an evidence provider exited before source loss")
        fault_process = subprocess.Popen(
            [sys.executable, "-m", "vse_sync_pp.kpi_fault", "--config", plan["fault_config"],
             "--output-directory", str(work / "fault")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        deadline = time.monotonic() + horizon
        while fault_process.poll() is None:
            if time.monotonic() > deadline or any(process.poll() is not None for _, process in processes):
                raise ValueError("fault campaign exceeded its bound or an evidence provider failed")
            time.sleep(1)
        if fault_process.returncode:
            raise ValueError("source-loss controller failed; inspect retained restoration audit")
        document["fault"] = fault_evidence(work / "fault/fault-audit.jsonl")
        recovery = config.get("policy", {}).get("recovery-timeout/s", 300)
        end = time.monotonic() + recovery
        while time.monotonic() < end:
            if any(process.poll() is not None for _, process in processes):
                raise ValueError("an evidence provider exited during recovery observation")
            time.sleep(min(1, max(0, end - time.monotonic())))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        document["errors"].append(str(error))
    finally:
        if fault_process is not None:
            stop(fault_process, grace=fault_config["command_timeout_s"] + fault_config["recovery_timeout_s"] + 5)
        for name, process in processes:
            stop(process)
            if process.returncode not in (0, -signal.SIGTERM):
                document["errors"].append("provider {} exited with {}".format(name, process.returncode))
        for stream in streams:
            stream.close()
    for template in plan.get("finalize", []):
        try:
            command(argv(template, work), 60)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            document["errors"].append("final evidence export: {}".format(error))
    for key in required - {"baseline"}:
        try:
            if key == "announces":
                document[key] = [row for filename in files[key] for row in json_lines(evidence_path(work, filename))]
            elif key in ("event_receipts", "transitions"):
                document[key] = json_lines(evidence_path(work, files[key]))
            else:
                document[key] = strict_json(evidence_path(work, files[key]))
        except (OSError, ValueError, KeyError) as error:
            document["errors"].append("{}: {}".format(key, error))
    if "baseline" not in document:
        document["baseline"] = {"role": config["role"], "source": {"node": environment["node"]}}
    write_json(work / "campaign-evidence.json", document)
    directory, report = archive(document, config, root, baseline=baseline, initial=initial)
    return directory, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--archive-root", required=True)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--baseline")
    modes.add_argument("--initial-baseline", action="store_true")
    args = parser.parse_args()

    def terminate(signum, frame):
        raise KeyboardInterrupt("campaign interrupted")

    signal.signal(signal.SIGTERM, terminate)
    try:
        directory, report = execute(args.config, args.archive_root, args.baseline, args.initial_baseline)
        print(json.dumps({"passed": report["passed"], "run_id": report["run_id"], "archive": str(directory)}))
        return 0 if report["passed"] else 1
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        print("campaign execution failed: {}".format(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
