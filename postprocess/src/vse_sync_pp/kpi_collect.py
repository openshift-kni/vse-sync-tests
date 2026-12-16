### SPDX-License-Identifier: GPL-2.0-or-later

"""Collect a passive T-GM/T-BC KPI baseline through oc without changing PTP settings."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time

from .kpi_baseline import parse_offsets, parse_process_snapshot, parse_ptp4l_offsets


# Pass the PMC config as a positional shell argument, never interpolate it.
# Reading /proc process counters avoids counting ts2phc, GNSS, or other daemons
# as ptp4l CPU. No debug pod, link changes, or source-loss injection is needed.
SNAPSHOT_COMMAND = r'''
set -eu
printf 'CLK_TCK '; getconf CLK_TCK
printf 'UPTIME '; cat /proc/uptime
for path in /proc/[0-9]*/stat; do
    IFS= read -r stat < "$path" 2>/dev/null || continue
    case "$stat" in
        *" (ptp4l) "*) printf 'PROC %s\n' "$stat" ;;
    esac
done
pmc -u -b 0 -f "$1" 'GET GRANDMASTER_SETTINGS_NP'
'''


def run_oc(base, args):
    """Execute a read operation with bounded API and subprocess timeouts."""
    completed = subprocess.run(base + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               universal_newlines=True, timeout=30)
    if completed.returncode:
        raise RuntimeError(completed.stderr.strip() or "oc exited with {}".format(completed.returncode))
    return completed.stdout


def select_pod(base, node):
    """Require exactly one running linuxptp pod on the specified node."""
    pods = json.loads(run_oc(base, ["get", "pods", "-o", "json"]))["items"]
    candidates = [pod for pod in pods
                  if pod["spec"].get("nodeName") == node
                  and pod["metadata"]["name"].startswith("linuxptp-daemon-")
                  and not pod["metadata"].get("deletionTimestamp")
                  and pod["status"].get("phase") == "Running"]
    if len(candidates) != 1:
        raise ValueError("expected exactly one running linuxptp-daemon pod on {}".format(node))
    pod = candidates[0]
    containers = pod["status"].get("containerStatuses", [])
    daemon = [item for item in containers if item["name"] == "linuxptp-daemon-container"]
    if len(daemon) != 1 or not daemon[0].get("ready"):
        raise ValueError("linuxptp-daemon-container is not ready")
    return pod["metadata"]["name"], pod["metadata"]["uid"], daemon[0].get("restartCount", 0)


def collect(base, node, interfaces, duration, interval, pmc_config, role="T-GM", ptp4l_config=None):
    """Capture process snapshots and the matching original ts2phc log window."""
    pod, uid, restarts = select_pod(base, node)
    document = {
        "schema_version": 1, "role": role, "interfaces": interfaces,
        "source": {"node": node, "pod": pod, "pod_uid": uid, "container": "linuxptp-daemon-container",
                   "pmc_config": pmc_config, "clock_class_method": "local PMC", "cpu_method": "/proc ptp4l ticks"},
        "snapshots": [], "offsets": [], "errors": [],
    }
    started = None
    while True:
        output = run_oc(base, ["exec", pod, "-c", "linuxptp-daemon-container", "--", "sh", "-c",
                               SNAPSHOT_COMMAND, "kpi-snapshot", pmc_config])
        snapshot = parse_process_snapshot(output)
        snapshot["timestamp"] = time.time()
        document["snapshots"].append(snapshot)
        if started is None:
            started = time.monotonic()
            document["started_at"] = snapshot["timestamp"]
        if time.monotonic() - started >= duration:
            document["finished_at"] = snapshot["timestamp"]
            break
        time.sleep(min(interval, max(0, duration - (time.monotonic() - started))))
    current = select_pod(base, node)
    if current != (pod, uid, restarts):
        document["errors"].append("PTP pod or container restarted during the observation")
    since = datetime.fromtimestamp(document["started_at"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    logs = run_oc(base, ["logs", pod, "-c", "linuxptp-daemon-container", "--timestamps=true",
                         "--since-time=" + since, "--tail=-1", "--limit-bytes=20000000"])
    if role == "T-GM":
        offsets = parse_offsets(logs.splitlines(), interfaces)
    else:
        if len(interfaces) != 1 or not ptp4l_config:
            raise ValueError("T-BC requires one upstream interface and its explicit ptp4l log configuration tag")
        offsets = parse_ptp4l_offsets(logs.splitlines(), interfaces[0], ptp4l_config)
    document["offsets"] = [row for row in offsets
                           if document["started_at"] <= row["timestamp"] <= document["finished_at"]]
    return document


def main():
    """Collect one baseline into a new file, refusing to overwrite prior runs."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", required=True)
    parser.add_argument("--node", required=True)
    parser.add_argument("--role", choices=("T-GM", "T-BC"), default="T-GM")
    parser.add_argument("--ptp4l-config", help="T-BC upstream log tag, e.g. ptp4l.1.config")
    parser.add_argument("--interface", action="append", required=True, dest="interfaces",
                        help="expected PHC log identifier; repeat for T-GM PHCs, specify one upstream port for T-BC")
    parser.add_argument("--duration", type=float, default=60, help="minimum observation seconds (default: 60)")
    parser.add_argument("--interval", type=float, default=5, help="snapshot interval seconds (default: 5)")
    parser.add_argument("--pmc-config", default="/var/run/ptp4l.0.config")
    parser.add_argument("--namespace", default="openshift-ptp")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if (not 0 < args.interval < args.duration or not args.duration < float("inf")
            or not all(args.interfaces) or len(set(args.interfaces)) != len(args.interfaces)):
        parser.error("require finite 0 < interval < duration and unique interfaces")
    if args.role == "T-BC" and (len(args.interfaces) != 1 or not args.ptp4l_config):
        parser.error("T-BC requires one upstream interface and --ptp4l-config")
    base = ["oc", "--request-timeout=15s", "--kubeconfig=" + args.kubeconfig, "-n", args.namespace]
    try:
        # Reserve the output first so a completed collection is not lost to a
        # missing directory or an accidental overwrite of an earlier baseline.
        with args.output.open("x", encoding="utf-8") as stream:
            try:
                document = collect(base, args.node, args.interfaces, args.duration, args.interval, args.pmc_config,
                                   args.role, args.ptp4l_config)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
                json.dump({"schema_version": 1, "role": args.role, "errors": [str(error)]}, stream, allow_nan=False)
                raise
            json.dump(document, stream, indent=2, allow_nan=False)
            stream.write("\n")
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        print("KPI collection failed: {}".format(error), file=sys.stderr)
        return 1
    print("Collected baseline: {}".format(args.output), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
