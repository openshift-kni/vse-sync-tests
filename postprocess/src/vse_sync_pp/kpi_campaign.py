### SPDX-License-Identifier: GPL-2.0-or-later

"""Evaluate all numeric CNF-26447 KPIs from timestamped campaign evidence.

Evidence is intentionally explicit: local PMC is not wire evidence, proxy
publication logs are not subscriber receipt, and a short holdover cannot
satisfy the four-hour assertion. Unavailable evidence is an error.
"""

from datetime import datetime, timezone

from .kpi_baseline import coverage, evaluate as baseline_evaluate, integer, number, parse_log_timestamp
from .kpi_wire import announce_payload


ROLES = {"T-GM": (6, 7), "T-BC": (135, 165)}
METRICS = ("offset", "locked-clock-class", "holdover-entry", "holdover-classes",
           "holdover-time-error", "event-latency", "cpu")
DEFAULT_POLICY = {"min-test-duration/s": 60, "max-sample-gap/s": 10,
                  "holdover-sample-gap/s": 60, "recovery-timeout/s": 300}


def text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("{} must be a nonempty string".format(label))
    return value


def nonnegative(value, label):
    value = number(value, label)
    if value < 0:
        raise ValueError("{} must be nonnegative".format(label))
    return value


def window(document, config):
    if document["schema_version"] != 2:
        raise ValueError("campaign schema_version must be 2")
    env = document["environment"]
    for key in ("system", "node", "ocp_version", "topology_id", "configuration_id"):
        text(env[key], key)
    if env["role"] not in ROLES or env["role"] != config["role"]:
        raise ValueError("campaign role does not match configured role")
    if document.get("errors"):
        raise ValueError("campaign has collection errors: {}".format(document["errors"]))
    baseline = document["baseline"]
    if baseline["source"]["node"] != env["node"] or baseline["role"] != env["role"]:
        raise ValueError("baseline node/role differs from campaign")
    start = number(baseline["started_at"], "baseline start")
    end = number(baseline["finished_at"], "baseline end")
    if end - start < config["policy"]["min-test-duration/s"]:
        raise ValueError("baseline observation is too short")
    return start, end


def wire_rows(document, config, interface, start, end):
    expected = config["wire_ports"][interface]
    identity = text(expected["clock_identity"], "DUT clock identity").lower()
    port = integer(expected["port_number"], "DUT port number", 1)
    domain = integer(expected["domain"], "PTP domain")
    rows = []
    for row in document["announces"]:
        timestamp = number(row["timestamp"], "ANNOUNCE timestamp")
        if row["interface"] != interface or not start <= timestamp <= end:
            continue
        if row["observation_point"] != "outgoing-wire":
            continue
        parsed = announce_payload(bytes.fromhex(row["ptp_payload_hex"]))
        if parsed is None:
            raise ValueError("wire evidence is not an ANNOUNCE")
        if (parsed["source_clock_identity"] != identity or parsed["source_port"] != port
                or parsed["domain"] != domain):
            continue
        uncertainty = nonnegative(row["clock_error_s"], "wire clock uncertainty")
        rows.append(dict(parsed, timestamp=timestamp, clock_error_s=uncertainty))
    coverage(rows, start, end, config["policy"]["max-sample-gap/s"], interface, allow_equal=True)
    return rows


def ports(config):
    if not isinstance(config["wire_ports"], dict) or not config["wire_ports"]:
        raise ValueError("explicit DUT output ports and clock identities are required")
    return config["wire_ports"]


def fault_window(document):
    fault = document["fault"]
    nonnegative(fault["clock_error_s"], "fault-controller clock uncertainty")
    values = [number(fault[key], key) for key in
              ("loss_started_at", "loss_completed_at", "restore_started_at", "restore_completed_at",
               "restoration_verified_at")]
    if values != sorted(values) or values[0] == values[2]:
        raise ValueError("invalid source loss/restore ordering")
    if (fault["loss_verified"] is not True or fault["restored"] is not True
            or fault["source_available_after_restore"] is not True):
        raise ValueError("source loss and restoration must be independently verified")
    return fault


def locked_class(document, config, start, end):
    expected = ROLES[config["role"]][0]
    observed = {port: sorted({row["clock_class"] for row in wire_rows(document, config, port, start, end)})
                for port in ports(config)}
    return all(values == [expected] for values in observed.values()), {
        "expected_clock_class": expected, "observed_classes_by_port": observed,
        "measurement_method": "outgoing ANNOUNCE grandmasterClockQuality.clockClass",
    }


def holdover_entry(document, config):
    fault = fault_window(document)
    start = fault["loss_started_at"]
    end = start + 30
    delays = {}
    for port in ports(config):
        rows = wire_rows(document, config, port, start, end)
        arrivals = [row["timestamp"] + row["clock_error_s"] - start + fault["clock_error_s"]
                    for row in rows if row["clock_class"] == ROLES[config["role"]][1]]
        delays[port] = min(arrivals) if arrivals else None
    return all(delay is not None and delay <= 30 for delay in delays.values()), {
        "limit_s": 30, "entry_upper_bound_s_by_port": delays,
    }


def holdover_classes(document, config, baseline_start):
    fault = fault_window(document)
    timeout = config["policy"]["recovery-timeout/s"]
    end = fault["restore_completed_at"] + timeout
    expected = [ROLES[config["role"]][0], ROLES[config["role"]][1], 248, ROLES[config["role"]][0]]
    observed = {}
    good = True
    for port in ports(config):
        rows = wire_rows(document, config, port, baseline_start, end)
        sequence = []
        changes = []
        for row in rows:
            if not sequence or sequence[-1] != row["clock_class"]:
                sequence.append(row["clock_class"])
                changes.append(row)
        premature_recovery = any(row["clock_class"] == expected[-1]
                                 and row["timestamp"] < fault["restore_started_at"]
                                 for row in changes[1:])
        recovered = any(row["clock_class"] == expected[-1]
                        and fault["restore_completed_at"] <= row["timestamp"] <= end for row in rows)
        freerun = any(row["clock_class"] == 248
                      and fault["loss_completed_at"] <= row["timestamp"] < fault["restore_started_at"] for row in rows)
        observed[port] = sequence
        good = good and sequence == expected and recovered and freerun and not premature_recovery
    return good, {"expected_sequence": expected, "observed_sequences": observed, "recovery_timeout_s": timeout}


def holdover_error(document, config):
    fault = fault_window(document)
    start = fault["loss_completed_at"] + fault["clock_error_s"]
    target = start + 14400
    gap = config["policy"]["holdover-sample-gap/s"]
    restore_earliest = fault["restore_started_at"] - fault["clock_error_s"]
    if restore_earliest <= target:
        raise ValueError("source must remain absent for at least four full hours")
    evidence = document["holdover_error"]
    clock_error = nonnegative(evidence["clock_error_s"], "time-error source clock uncertainty")
    if evidence["node"] != document["environment"]["node"] or evidence["unit"] != "ns":
        raise ValueError("holdover measurement node or unit mismatch")
    kind = evidence["kind"]
    if kind == "model":
        text(evidence["model_id"], "holdover model ID")
        text(evidence["metric_name"], "holdover model metric")
    elif kind == "measurement":
        for key in ("instrument", "reference", "calibration_id"):
            text(evidence[key], key)
    else:
        raise ValueError("holdover evidence must be a model or an independent measurement")
    rows = evidence["samples"]
    after = [row for row in rows if target <= number(row["timestamp"], "time-error timestamp") - clock_error
             and row["timestamp"] + clock_error <= min(target + gap, restore_earliest)]
    if not after:
        raise ValueError("no time-error observation at or just after four hours")
    endpoint = min(after, key=lambda row: row["timestamp"])
    selected = [row for row in rows if start <= row["timestamp"] <= endpoint["timestamp"]]
    coverage(selected, start, endpoint["timestamp"], gap, "holdover time error")
    bounds = [abs(number(row["time_error_ns"], "holdover error"))
              + nonnegative(row["uncertainty_ns"], "time-error uncertainty") for row in selected]
    return max(bounds) <= 1500, {
        "limit_ns": 1500, "elapsed_s": endpoint["timestamp"] - start, "evidence_kind": kind,
        "max_absolute_error_with_uncertainty_ns": max(bounds),
        "model_id": evidence.get("model_id"), "instrument": evidence.get("instrument"),
    }


def event_values(event):
    if event["specversion"] != "1.0":
        raise ValueError("expected CloudEvents 1.0")
    for key in ("id", "source", "type"):
        text(event[key], "CloudEvent " + key)
    return {(value["ResourceAddress"], value["value"]) for value in event["data"]["values"]
            if value.get("data_type") == "notification" and value.get("value_type") == "enumeration"}


def event_latency(document, config):
    fault = fault_window(document)
    resources = config["event_resources"]
    if not resources or len(set(resources)) != len(resources):
        raise ValueError("explicit unique event resources are required")
    transitions = document["transitions"]
    seen = set()
    events = []
    for receipt in document["event_receipts"]:
        if receipt["observation_point"] != "subscriber":
            raise ValueError("CEP publication logs cannot prove subscriber latency")
        event = receipt["event"]
        values = event_values(event)
        if event["type"] != config["event_type"]:
            continue
        identity = (event["source"], event["id"])
        if identity in seen:
            continue  # Redelivery cannot satisfy multiple state transitions.
        seen.add(identity)
        events.append((receipt, values))
    used = set()
    latency = []
    for resource in resources:
        selected = [row for row in transitions if row["resource"] == resource]
        if [row["state"] for row in selected] != ["HOLDOVER", "FREERUN", "LOCKED"]:
            raise ValueError("need ordered independent holdover, freerun, and recovery transitions per resource")
        times = [number(row["occurred_at"], "state transition time") for row in selected]
        if times != sorted(times) or times[-1] < fault["restore_started_at"]:
            raise ValueError("daemon recovery must follow source restoration")
        for transition in selected:
            if transition["observation_point"] != "daemon-state":
                raise ValueError("transition onset must be independent of CloudEvent publication")
            onset = number(transition["occurred_at"], "state transition time")
            origin_error = nonnegative(transition["clock_error_s"], "origin clock uncertainty")
            if not fault["loss_started_at"] <= onset <= fault["restoration_verified_at"]:
                raise ValueError("transition outside the tested fault/recovery window")
            candidates = []
            for index, (receipt, values) in enumerate(events):
                if index in used or (resource, transition["state"]) not in values:
                    continue
                received = number(receipt["received_at"], "subscriber receipt time")
                error = origin_error + nonnegative(receipt["clock_error_s"], "subscriber clock uncertainty")
                emitted = parse_log_timestamp(receipt["event"]["time"])
                if emitted < onset or receipt["event"]["source"] != resource:
                    continue  # A queued old state notification is not evidence for this transition.
                if emitted > received + error:
                    raise ValueError("CloudEvent emission is after subscriber receipt beyond clock uncertainty")
                if received >= onset - error:
                    candidates.append((received, index, received - onset + error))
            if not candidates:
                raise ValueError("missing subscriber receipt for a required state transition")
            _, index, upper = min(candidates)
            used.add(index)
            latency.append(upper)
    return max(latency) <= 1, {"limit_s": 1, "matched_transitions": len(latency),
                               "max_latency_upper_bound_s": max(latency), "measurement_method": "daemon to subscriber"}


def downstream_error(document, config, start, end):
    evidence = document["downstream"]
    if evidence["method"] != "independent-instrument" or evidence["node"] != document["environment"]["node"]:
        raise ValueError("T-BC output error requires an independent downstream measurement")
    for key in ("instrument", "reference", "calibration_id"):
        text(evidence[key], key)
    targets = config["downstream_ports"]
    if not targets or len(set(targets)) != len(targets):
        raise ValueError("explicit unique downstream measurement ports are required")
    maxima = {}
    for port in targets:
        rows = [row for row in evidence["samples"] if row["port"] == port and start <= row["timestamp"] <= end]
        coverage(rows, start, end, config["policy"]["max-sample-gap/s"], port)
        maxima[port] = max(abs(number(row["cte_ns"], "constant time error"))
                           + nonnegative(row["uncertainty_ns"], "cTE uncertainty") for row in rows)
    return all(value <= 30 for value in maxima.values()), {
        "limit_ns": 30, "max_absolute_cte_with_uncertainty_ns_by_port": maxima,
        "instrument": evidence["instrument"],
    }


def evaluate(document, settings):
    """Produce every required role-specific test result, including missing evidence errors."""
    config = dict(settings)
    config["policy"] = dict(DEFAULT_POLICY, **settings.get("policy", {}))
    role = config.get("role")
    metrics = METRICS + (("downstream-cte",) if role == "T-BC" else ())
    results = []
    for metric in metrics:
        result = {"id": "kpi/{}/{}".format(role, metric), "result": "error", "reason": None, "analysis": {}}
        try:
            for key, value in config["policy"].items():
                if number(value, key) <= 0:
                    raise ValueError("policy values must be positive")
            start, end = window(document, config)
            if metric in ("offset", "cpu"):
                parameters = dict(config["policy"], role=role)
                parameters.update({"limit/ns": 100, "limit/millicpus": 20})
                result.update(baseline_evaluate(document["baseline"], metric, parameters))
                result["id"] = "kpi/{}/{}".format(role, metric)
                results.append(result)
                continue
            if metric == "locked-clock-class":
                passed, analysis = locked_class(document, config, start, end)
            elif metric == "holdover-entry":
                passed, analysis = holdover_entry(document, config)
            elif metric == "holdover-classes":
                passed, analysis = holdover_classes(document, config, start)
            elif metric == "holdover-time-error":
                passed, analysis = holdover_error(document, config)
            elif metric == "event-latency":
                passed, analysis = event_latency(document, config)
            else:
                passed, analysis = downstream_error(document, config, start, end)
            result.update(result=passed, analysis=analysis, reason=None if passed else "KPI target violated",
                          timestamp=datetime.fromtimestamp(start, timezone.utc).isoformat(), duration=end - start)
        except (KeyError, TypeError, ValueError, IndexError, AttributeError, OverflowError) as error:
            result.update(result="error", reason=str(error))
        results.append(result)
    return results
