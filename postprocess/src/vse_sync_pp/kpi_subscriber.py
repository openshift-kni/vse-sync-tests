### SPDX-License-Identifier: GPL-2.0-or-later

"""Timestamp CloudEvents at a subscriber, preserving original event payloads."""

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math
import os
import sys
import time


def receiver(output, clock_error_s):
    class Receiver(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(2)

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 1024 * 1024:
                    raise ValueError("invalid CloudEvent body length")
                body = self.rfile.read(length)
                received_at = time.time()  # The complete event has arrived, before JSON processing.
                if len(body) != length:
                    raise ValueError("incomplete CloudEvent body")
                event = json.loads(body)
                if self.headers.get("ce-specversion"):
                    event = {"specversion": self.headers["ce-specversion"], "id": self.headers["ce-id"],
                             "source": self.headers["ce-source"], "type": self.headers["ce-type"], "data": event}
                    if self.headers.get("ce-time"):
                        event["time"] = self.headers["ce-time"]
                if event["specversion"] != "1.0" or not all(event.get(key) for key in ("id", "source", "type")):
                    raise ValueError("invalid CloudEvent envelope")
                output.write(json.dumps({"observation_point": "subscriber", "received_at": received_at,
                                         "clock_error_s": clock_error_s, "event": event}, allow_nan=False) + "\n")
                output.flush()
                os.fsync(output.fileno())
            except (ValueError, TypeError, KeyError, TimeoutError):
                self.send_error(400, "invalid CloudEvent")
                return
            self.send_response(204)
            self.end_headers()

        def log_message(self, format, *args):
            return  # Event bodies and lab identifiers are archived, not printed.
    return Receiver


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9089)
    parser.add_argument("--clock-error-s", required=True, type=float)
    parser.add_argument("--duration", required=True, type=float)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    if (not math.isfinite(args.duration) or args.duration <= 0
            or not math.isfinite(args.clock_error_s) or args.clock_error_s < 0):
        parser.error("duration and timestamp uncertainty must be finite, with duration > 0 and uncertainty >= 0")
    with open(args.output, "x", encoding="utf-8") as output:
        with HTTPServer((args.bind, args.port), receiver(output, args.clock_error_s)) as server:
            server.timeout = 1
            deadline = time.monotonic() + args.duration
            while time.monotonic() < deadline:
                server.handle_request()
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
