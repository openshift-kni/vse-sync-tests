### SPDX-License-Identifier: GPL-2.0-or-later

"""Execute configured source-loss hooks with a restoration watchdog and audit.

Hooks are administrator-provided argv arrays, not shell strings. No board-
specific GNSS or switch command is assumed valid on another hardware model.
Probes must return JSON {"source_available": true|false}.
"""

import argparse
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def command(argv, timeout):
    if not isinstance(argv, list) or not argv or any(not isinstance(item, str) or not item for item in argv):
        raise ValueError("fault hooks must be nonempty argv arrays")
    process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               universal_newlines=True, start_new_session=True)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, argv, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def audit(path, entry):
    with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(dict(entry, timestamp=time.time()), allow_nan=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def probe(config, expected):
    result = command(config["probe"], config["command_timeout_s"])
    observed = json.loads(result.stdout)
    if observed.get("source_available") is not expected:
        raise ValueError("source availability probe did not confirm {}".format(expected))


def restore(config, audit_path):
    audit(audit_path, {"action": "restore-start"})
    command(config["restore"], config["command_timeout_s"])
    audit(audit_path, {"action": "restore-command-complete"})
    deadline = time.monotonic() + config["recovery_timeout_s"]
    while True:
        try:
            probe(config, True)
            audit(audit_path, {"action": "restore-verified", "source_available": True})
            return
        except (ValueError, subprocess.SubprocessError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(min(1, max(0, deadline - time.monotonic())))


def watchdog(config_path, cancel_path, audit_path, deadline, parent_pid=None):
    """Detached watchdog survives the controller's SIGKILL/SSH disconnect."""
    with open(config_path, encoding="utf-8") as stream:
        config = json.load(stream)
    while time.monotonic() < deadline:
        if Path(cancel_path).exists():
            return 0
        if parent_pid is not None and os.getppid() != parent_pid:
            break
        if Path(cancel_path).with_name("restore-now").exists():
            break
        time.sleep(min(1, max(0, deadline - time.monotonic())))
    if not Path(cancel_path).exists():
        try:
            restore(config, audit_path)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            audit(audit_path, {"action": "watchdog-restore-failed", "error": str(error)})
            return 1
    return 0


def run(config_path, directory):
    with open(config_path, encoding="utf-8") as stream:
        config = json.load(stream)
    for key in ("loss_seconds", "command_timeout_s", "recovery_timeout_s"):
        value = config[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < float("inf"):
            raise ValueError("{} must be finite and positive".format(key))
    if config.get("intent") != "source-loss" or config.get("target_verified") is not True:
        raise ValueError("fault configuration must identify a verified source-loss target")
    if (isinstance(config["clock_error_s"], bool)
            or not isinstance(config["clock_error_s"], (int, float))
            or not 0 <= config["clock_error_s"] < float("inf")):
        raise ValueError("fault-controller clock uncertainty must be a finite nonnegative number")
    for key in ("inject", "restore", "probe"):
        argv = config[key]
        if not isinstance(argv, list) or not argv or any(not isinstance(item, str) or not item for item in argv):
            raise ValueError("{} must be an argv array".format(key))
    directory = Path(directory).resolve()
    directory.mkdir(mode=0o700)  # New directory required; don't reuse an old cancel marker.
    audit_path = str(directory / "fault-audit.jsonl")
    cancel_path = str(directory / "restore-complete")
    # All invocations for this physical source must share the configured lock.
    with open(config["lock_file"], "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        probe(config, True)
        frozen_config = directory / "fault-config.json"
        with open(frozen_config, "x", encoding="utf-8") as stream:
            json.dump(config, stream, allow_nan=False)
        deadline = time.monotonic() + 3 * config["command_timeout_s"] + config["loss_seconds"]
        guard = subprocess.Popen(
            [sys.executable, "-m", "vse_sync_pp.kpi_fault", "--watchdog", str(frozen_config),
             cancel_path, audit_path, str(deadline), str(os.getpid())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, pass_fds=(lock.fileno(),),
            env={key: value for key, value in os.environ.items() if key != "RUNNER_TRACKING_ID"},
        )
        try:
            audit(audit_path, {"action": "inject-start", "clock_error_s": config["clock_error_s"]})
            command(config["inject"], config["command_timeout_s"])
            probe(config, False)
            audit(audit_path, {"action": "loss-verified", "source_available": False})
            end = time.monotonic() + config["loss_seconds"]
            while time.monotonic() < end:
                probe(config, False)
                time.sleep(min(5, max(0, end - time.monotonic())))
        finally:
            try:
                restore(config, audit_path)  # Also runs after injection/probe failure.
            except BaseException:
                audit(audit_path, {"action": "controller-restore-failed"})
                (directory / "restore-now").touch()
                raise
            else:
                Path(cancel_path).touch(exist_ok=False)
                guard.wait(timeout=3)
    return audit_path


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--watchdog":
        return watchdog(sys.argv[2], sys.argv[3], sys.argv[4], float(sys.argv[5]), int(sys.argv[6]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--output-directory", required=True)
    args = parser.parse_args()

    def terminate(signum, frame):
        raise KeyboardInterrupt("controller interrupted")
    signal.signal(signal.SIGTERM, terminate)
    try:
        print(run(args.config, args.output_directory))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        print("source-loss campaign failed: {}".format(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
