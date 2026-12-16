### SPDX-License-Identifier: GPL-2.0-or-later

"""Evaluate passive baseline KPIs in CNF-26447; T-GM is the default role.

This module uses only the standard library. Reference implementations load
their thresholds from YAML and return the existing testdrive result format.
Missing, discontinuous, or malformed observations are errors, never passes.
"""

import argparse
from datetime import datetime, timezone
import json
import math
import re


METRICS = ("offset", "clock-class", "cpu")
OFFSET_LINE = re.compile(
    r"^ts2phc\[[0-9.]+\]:\s*(?:\[[^]]+\]\s*)?"
    r"(?P<interface>\S+)\s+(?:master\s+)?"
    r"(?:nmea_status\s+(?P<gnss>\S+)\s+)?"
    r"offset\s+(?P<offset>[+-]?\d+)\s+(?P<state>\S+)(?:\s|$)"
)
PTP_OFFSET_LINE = re.compile(
    r"^ptp4l\[[0-9.]+\]:\s*\[(?P<config>[^]]+)\]\s*"
    r"master offset\s+(?P<offset>[+-]?\d+)\s+(?P<state>\S+)(?:\s|$)"
)


def number(value, label):
    """Require a finite JSON number (including zero, excluding booleans)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("{} must be a finite number".format(label))
    return value


def integer(value, label, minimum=0):
    """Require an integer without silently truncating malformed measurements."""
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError("{} must be an integer >= {}".format(label, minimum))
    return value


def parse_log_timestamp(value):
    """Parse the UTC RFC3339 timestamps emitted by oc logs --timestamps."""
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z", value)
    if match is None:
        raise ValueError("invalid Kubernetes log timestamp: {}".format(value))
    whole = datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    return whole.timestamp() + float("0." + (match.group(2) or "0"))


def parse_offsets(lines, interfaces):
    """Read original and enhanced ts2phc offset lines, ignoring daemon summaries.

    Enhanced logs include ``nmea_status true`` between the interface and
    offset. Only original ts2phc messages are evidence; repeated daemon state
    summaries must not inflate sample counts or conceal missing samples.
    """
    observations = []
    for line in lines:
        timestamp, separator, message = line.rstrip().partition(" ")
        if not separator or not message.startswith("ts2phc[") or "offset" not in message:
            continue
        match = OFFSET_LINE.match(message)
        if match is None:
            raise ValueError("unrecognized ts2phc offset log format")
        if match.group("interface") not in interfaces:
            continue
        gnss = match.group("gnss")
        if gnss not in (None, "true", "false"):
            raise ValueError("unrecognized ts2phc nmea_status")
        observations.append({
            "timestamp": parse_log_timestamp(timestamp),
            "interface": match.group("interface"),
            "offset_ns": int(match.group("offset")),
            "state": match.group("state"),
            "gnss_available": None if gnss is None else gnss == "true",
        })
    return observations


def parse_process_snapshot(output):
    """Parse a read-only /proc and PMC snapshot from the PTP container."""
    snapshot = {"processes": {}}
    classes = []
    for line in output.splitlines():
        if line.startswith("CLK_TCK "):
            snapshot["hz"] = int(line.split()[1])
        elif line.startswith("UPTIME "):
            snapshot["uptime_s"] = float(line.split()[1])
        elif line.startswith("PROC "):
            pid, separator, fields = line[5:].partition(" (ptp4l) ")
            if not separator:
                raise ValueError("unexpected process name in CPU snapshot")
            values = fields.split()  # values[0] is /proc/<pid>/stat field 3.
            if len(values) < 20 or pid in snapshot["processes"]:
                raise ValueError("malformed or duplicate ptp4l process")
            snapshot["processes"][pid] = {
                "cpu_ticks": int(values[11]) + int(values[12]),
                "start_ticks": int(values[19]),
            }
        else:
            match = re.fullmatch(r"\s*clockClass\s+(\d+)\s*", line)
            if match:
                classes.append(int(match.group(1)))
    if len(classes) != 1 or not snapshot["processes"]:
        raise ValueError("expected one PMC clock class and at least one ptp4l process")
    snapshot["clock_class"] = classes[0]
    if snapshot.get("hz", 0) <= 0 or snapshot.get("uptime_s", -1) < 0:
        raise ValueError("missing CPU tick frequency or uptime")
    return snapshot


def parse_ptp4l_offsets(lines, interface, config_tag):
    """Read only the explicit upstream ptp4l instance in a T-BC deployment."""
    rows = []
    for line in lines:
        timestamp, separator, message = line.rstrip().partition(" ")
        if not separator or not message.startswith("ptp4l[") or "master offset" not in message:
            continue
        match = PTP_OFFSET_LINE.match(message)
        if match is None:
            raise ValueError("unrecognized ptp4l master-offset log format")
        if match.group("config") != config_tag:
            continue
        rows.append({"timestamp": parse_log_timestamp(timestamp), "interface": interface,
                     "offset_ns": int(match.group("offset")), "state": match.group("state"),
                     "gnss_available": None})
    return rows


def coverage(rows, start, end, max_gap, label, allow_equal=False):
    """Require ordered samples spanning the window, including its boundaries."""
    if len(rows) < 2:
        raise ValueError("{} needs at least two samples".format(label))
    times = [number(row["timestamp"], label + " timestamp") for row in rows]
    if times[0] < start or times[-1] > end:
        raise ValueError("{} samples outside the observation window".format(label))
    gaps = [times[0] - start, end - times[-1]]
    for previous, current in zip(times, times[1:]):
        if current < previous or (current == previous and not allow_equal):
            raise ValueError("{} timestamps must increase".format(label))
        gaps.append(current - previous)
    if max(gaps) > max_gap:
        raise ValueError("{} sampling gap exceeds {} seconds".format(label, max_gap))


def offset_result(document, parameters, start, end):
    """Check every requested interface; do not pool away a failing card."""
    interfaces = document["interfaces"]
    if (not isinstance(interfaces, list) or not interfaces
            or any(not isinstance(item, str) or not item for item in interfaces)
            or len(set(interfaces)) != len(interfaces)):
        raise ValueError("expected a nonempty list of unique interface identifiers")
    limit = number(parameters["limit/ns"], "offset limit")
    if limit <= 0:
        raise ValueError("offset limit must be positive")
    analysis = {"limit_ns": limit, "comparison": "absolute offset < limit", "interfaces": {}}
    passed = True
    for interface in interfaces:
        rows = [row for row in document["offsets"] if row["interface"] == interface]
        # Original and enhanced messages can share a Kubernetes timestamp.
        # Keep and check both values; equal timestamps do not fill a data gap.
        coverage(rows, start, end, parameters["max-sample-gap/s"], interface, allow_equal=True)
        offsets = [abs(number(row["offset_ns"], "offset")) for row in rows]
        locked = all(row["state"] in ("s2", "s3") for row in rows)
        gnss = (document["role"] == "T-BC"
                or all(row["gnss_available"] is None or row["gnss_available"] is True for row in rows))
        good = max(offsets) < limit and locked and gnss
        analysis["interfaces"][interface] = {
            "samples": len(rows), "max_abs_offset_ns": max(offsets),
            "servo_locked": locked,
            "gnss_available": (None if document["role"] == "T-BC" or all(row["gnss_available"] is None for row in rows)
                               else gnss),
            "result": good,
        }
        passed = passed and good
    return passed, None if passed else "offset limit or synchronization-state target violated", analysis


def clock_result(document, parameters):
    """Check local advertised clock settings; on-wire ANNOUNCE is separate."""
    expected = integer(parameters["clock-class"], "expected clock class")
    observed = sorted({integer(row["clock_class"], "clock class") for row in document["snapshots"]})
    passed = observed == [expected]
    return passed, None if passed else "unexpected clock class", {
        "expected_clock_class": expected, "observed_clock_classes": observed,
        "samples": len(document["snapshots"]),
        "measurement_method": "local PMC GET GRANDMASTER_SETTINGS_NP; on-wire ANNOUNCE not captured",
    }


def cpu_result(document, parameters):
    """Measure all ptp4l processes, excluding other container processes.

    Each interval uses process CPU ticks / CLK_TCK / elapsed host uptime.
    Process identities must remain stable; a restart cannot look like low CPU.
    """
    limit = number(parameters["limit/millicpus"], "CPU limit")
    if limit <= 0:
        raise ValueError("CPU limit must be positive")
    snapshots = document["snapshots"]
    previous = None
    intervals = []
    identities = None
    hz = None
    total_cpu = 0
    total_elapsed = 0
    for row in snapshots:
        current_hz = integer(row["hz"], "CLK_TCK", minimum=1)
        processes = row["processes"]
        current = {pid: integer(process["start_ticks"], "process start ticks")
                   for pid, process in processes.items()}
        if not current:
            raise ValueError("no ptp4l processes")
        for process in processes.values():
            integer(process["cpu_ticks"], "process CPU ticks")
        number(row["uptime_s"], "uptime")
        if identities is not None and (current != identities or hz != current_hz):
            raise ValueError("ptp4l processes restarted/changed or CLK_TCK changed")
        identities, hz = current, current_hz
        if previous is not None:
            elapsed = row["uptime_s"] - previous["uptime_s"]
            if elapsed <= 0:
                raise ValueError("host uptime must strictly increase")
            ticks = [processes[pid]["cpu_ticks"] - previous["processes"][pid]["cpu_ticks"] for pid in current]
            if any(delta < 0 for delta in ticks):
                raise ValueError("ptp4l CPU counter decreased")
            cpu_seconds = sum(ticks) / hz
            intervals.append(1000 * cpu_seconds / elapsed)
            total_cpu += cpu_seconds
            total_elapsed += elapsed
        previous = row
    passed = max(intervals) < limit
    return passed, None if passed else "ptp4l CPU interval usage reaches or exceeds the limit", {
        "limit_millicpus": limit, "comparison": "each interval average < limit",
        "processes": len(identities), "intervals": len(intervals),
        "mean_millicpus": 1000 * total_cpu / total_elapsed,
        "max_interval_millicpus": max(intervals),
    }


def evaluate(document, metric, parameters, display_name=None):
    """Return a testdrive-compatible result for one baseline metric."""
    result = {"result": "error", "reason": None, "analysis": {}}
    if display_name:
        result["pdf_display_name"] = display_name
    try:
        if metric not in METRICS:
            raise ValueError("unknown baseline metric: {}".format(metric))
        role = parameters.get("role", "T-GM")
        if (integer(document["schema_version"], "schema version") != 1
                or role not in ("T-GM", "T-BC") or document["role"] != role):
            raise ValueError("baseline schema version or clock role mismatch")
        if document.get("errors"):
            raise ValueError("collection errors: {}".format(document["errors"]))
        start = number(document["started_at"], "window start")
        end = number(document["finished_at"], "window end")
        minimum = number(parameters["min-test-duration/s"], "minimum duration")
        gap = number(parameters["max-sample-gap/s"], "maximum sample gap")
        if minimum <= 0 or gap <= 0 or gap >= minimum:
            raise ValueError("require 0 < maximum sample gap < minimum duration")
        if end - start < minimum:
            raise ValueError("observation window shorter than {} seconds".format(minimum))
        coverage(document["snapshots"], start, end, gap, "PMC/CPU")
        if metric == "offset":
            passed, reason, analysis = offset_result(document, parameters, start, end)
        elif metric == "clock-class":
            passed, reason, analysis = clock_result(document, parameters)
        else:
            passed, reason, analysis = cpu_result(document, parameters)
        result.update(result=passed, reason=reason, analysis=analysis,
                      timestamp=datetime.fromtimestamp(start, timezone.utc).isoformat(), duration=end - start)
        result["analysis"]["source"] = document.get("source", {})
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, OverflowError) as error:
        result.update(result="error", reason=str(error))
    return result


def main(config_path):
    """Reference-implementation CLI; a produced JSON result has exit status 0."""
    import yaml

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", help="baseline JSON produced by vse_sync_pp.kpi_collect")
    parser.add_argument("campaign_config", nargs="?",
                        help="full campaign evaluation configuration, when input is a campaign")
    args = parser.parse_args()
    try:
        with open(config_path, encoding="utf-8") as stream:
            config = yaml.safe_load(stream)
        with open(args.input, encoding="utf-8") as stream:
            document = json.load(stream)
        parameters = config["parameters"]
        if args.campaign_config:
            from .kpi_campaign import evaluate as campaign_evaluate

            with open(args.campaign_config, encoding="utf-8") as stream:
                settings = json.load(stream)
            if settings["role"] != parameters.get("role", "T-GM"):
                raise ValueError("test reference role does not match the campaign")
            output = next(row for row in campaign_evaluate(document, settings)
                          if row["id"].rsplit("/", 1)[-1] == parameters["metric"])
            output["pdf_display_name"] = config["display_name"]
        else:
            output = evaluate(document, parameters["metric"], parameters, config["display_name"])
    except (OSError, ValueError, KeyError, TypeError, StopIteration, yaml.YAMLError) as error:
        output = {"result": "error", "reason": str(error)}
    print(json.dumps(output, allow_nan=False))
