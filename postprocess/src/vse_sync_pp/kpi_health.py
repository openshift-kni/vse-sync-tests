### SPDX-License-Identifier: GPL-2.0-or-later

"""Read node, PTP role, and daemon readiness for the weekly soak health record."""

import argparse
import json
import sys
import time

from .kpi_collect import run_oc, select_pod


def health(base, node, system, role, profile):
    status = json.loads(run_oc(base, ["get", "node", node, "-o", "json"]))
    version = json.loads(run_oc(base, ["get", "clusterversion", "version", "-o", "json"]))
    hardware = json.loads(run_oc(base, ["get", "hardwareconfigs", "-o", "json"]))["items"]
    matches = [item for item in hardware if item["spec"].get("relatedPtpProfileName") == profile]
    valid_role = len(matches) == 1 and matches[0]["spec"]["profile"]["clockType"] == role
    ready = any(row["type"] == "Ready" and row["status"] == "True" for row in status["status"]["conditions"])
    try:
        pod, uid, restarts = select_pod(base, node)
        daemon_ready = True
    except ValueError:
        pod, uid, restarts, daemon_ready = None, None, None, False
    return {"system": system, "node": node, "role": role, "observed_at": time.time(),
            "ocp_version": version["status"]["desired"]["version"], "node_ready": ready,
            "ptp_daemon_ready": daemon_ready, "ptp_role_verified": valid_role,
            "pod": pod, "pod_uid": uid, "daemon_restarts": restarts,
            "ready": ready and daemon_ready and valid_role}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("kubeconfig", "node", "system", "profile", "output"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--role", choices=("T-GM", "T-BC"), required=True)
    parser.add_argument("--namespace", default="openshift-ptp")
    args = parser.parse_args()
    base = ["oc", "--request-timeout=15s", "--kubeconfig=" + args.kubeconfig, "-n", args.namespace]
    try:
        observed = health(base, args.node, args.system, args.role, args.profile)
        with open(args.output, "x", encoding="utf-8") as stream:
            json.dump(observed, stream, indent=2, allow_nan=False)
            stream.write("\n")
        return 0 if observed["ready"] else 1
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        print("soak health check failed: {}".format(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
