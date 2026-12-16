### SPDX-License-Identifier: GPL-2.0-or-later

"""Read actual PTPv2 ANNOUNCE fields and capture outgoing Ethernet frames.

The layout follows linuxptp's packed ptp_header and announce_msg structures:
https://github.com/richardcochran/linuxptp/blob/master/msg.h
No packet contents or PTP clock settings are modified.
"""

import argparse
import json
import socket
import struct
import sys
import time


def announce_payload(payload):
    """Decode one complete PTPv2 ANNOUNCE, rejecting truncated packets."""
    if len(payload) < 34:
        raise ValueError("truncated PTP header")
    if payload[0] & 15 != 11:
        return None
    length = struct.unpack_from("!H", payload, 2)[0]
    if payload[1] & 15 != 2 or length < 64 or length > len(payload):
        raise ValueError("invalid PTPv2 ANNOUNCE length or version")
    return {
        "domain": payload[4], "source_clock_identity": payload[20:28].hex(),
        "source_port": struct.unpack_from("!H", payload, 28)[0],
        "sequence_id": struct.unpack_from("!H", payload, 30)[0],
        "clock_class": payload[48], "grandmaster_identity": payload[53:61].hex(),
        "ptp_payload_hex": payload[:length].hex(),
    }


def ethernet_announce(frame):
    """Extract L2 or UDP/IPv4 PTP general messages, including VLAN tags.

    Fragmented IP packets are not treated as complete messages. Unsupported
    transports are ignored, so missing required traffic fails coverage checks.
    """
    if len(frame) < 14:
        raise ValueError("truncated Ethernet frame")
    protocol = struct.unpack_from("!H", frame, 12)[0]
    offset = 14
    while protocol in (0x8100, 0x88A8):
        if len(frame) < offset + 4:
            raise ValueError("truncated VLAN header")
        protocol = struct.unpack_from("!H", frame, offset + 2)[0]
        offset += 4
    if protocol == 0x88F7:
        return announce_payload(frame[offset:])
    if protocol != 0x0800:
        return None
    ip = frame[offset:]
    if len(ip) < 20 or ip[0] >> 4 != 4:
        raise ValueError("truncated IPv4 header")
    header_length = (ip[0] & 15) * 4
    total_length = struct.unpack_from("!H", ip, 2)[0]
    if header_length < 20 or total_length < header_length + 8 or len(ip) < total_length:
        raise ValueError("invalid IPv4 packet length")
    if ip[9] != 17 or struct.unpack_from("!H", ip, 6)[0] & 0x3FFF:
        return None
    udp = ip[header_length:total_length]
    _, destination, length = struct.unpack_from("!HHH", udp)
    if destination != 320:
        return None
    if length < 8 or length > len(udp):
        raise ValueError("invalid UDP packet length")
    return announce_payload(udp[8:length])


def capture(interface, duration, output, clock_error_s):
    """Passively capture outgoing PTP on one Linux interface into JSONL."""
    if not hasattr(socket, "AF_PACKET"):
        raise RuntimeError("ANNOUNCE capture requires Linux AF_PACKET")
    if not 0 < duration < float("inf") or not 0 <= clock_error_s < float("inf"):
        raise ValueError("invalid capture duration or clock uncertainty")
    deadline = time.monotonic() + duration
    count = 0
    previous = None
    last_written = 0
    # ETH_P_ALL also receives VLAN-encapsulated PTP; bind restricts the port.
    with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3)) as stream:
        stream.bind((interface, 0))
        while time.monotonic() < deadline:
            stream.settimeout(min(1, max(0.001, deadline - time.monotonic())))
            try:
                frame, address = stream.recvfrom(65535)
            except socket.timeout:
                continue
            received = time.time()
            if address[2] != 4:  # PACKET_OUTGOING, not the upstream GM's traffic.
                continue
            parsed = ethernet_announce(frame)
            if parsed is not None:
                signature = (parsed["source_clock_identity"], parsed["source_port"], parsed["domain"],
                             parsed["clock_class"], parsed["grandmaster_identity"])
                if signature == previous and received - last_written < 1:
                    continue  # Retain all class/source changes plus at least one sample each second.
                previous, last_written = signature, received
                parsed.update(timestamp=received, interface=interface,
                              observation_point="outgoing-wire", clock_error_s=clock_error_s)
                output.write(json.dumps(parsed, allow_nan=False) + "\n")
                output.flush()
                count += 1
    if not count:
        raise ValueError("no outgoing ANNOUNCE packets observed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interface", required=True)
    parser.add_argument("--duration", type=float, required=True)
    parser.add_argument("--clock-error-s", type=float, required=True,
                        help="independently established timestamp uncertainty bound")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    try:
        with open(args.output, "x", encoding="utf-8") as output:
            capture(args.interface, args.duration, output, args.clock_error_s)
    except (OSError, RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
