#!/usr/bin/env python3
"""Vizrt VISCA-over-IP framing and non-blocking command transport."""
import socket
import struct
import threading
import time

HEADER = struct.Struct(">HHI")
COMMAND, INQUIRY, REPLY, CONTROL, RESET = 0x0100, 0x0110, 0x0111, 0x0201, 0x0200


def frame(message_type, payload, sequence):
    payload = bytes(payload)
    return HEADER.pack(message_type, len(payload), sequence & 0xFFFFFFFF) + payload


def parse_frame(data):
    if len(data) < HEADER.size:
        raise ValueError("VISCA-IP frame is truncated")
    message_type, length, sequence = HEADER.unpack_from(data)
    if length > 16 or len(data) != HEADER.size + length:
        raise ValueError("invalid VISCA-IP frame length")
    return message_type, sequence, data[HEADER.size:HEADER.size + length]


class ViscaIpTransport:
    """Per-endpoint sequence allocation; inquiries serialize only themselves."""

    def __init__(self, socket_factory=socket.socket):
        self._socket_factory = socket_factory
        self._states = {}
        self._states_lock = threading.Lock()

    def _state(self, host, port):
        with self._states_lock:
            return self._states.setdefault((host, int(port)), {"lock": threading.Lock(), "sequence": 0})

    def _allocate(self, state):
        with state["lock"]:
            sequence = state["sequence"]
            state["sequence"] = (sequence + 1) & 0xFFFFFFFF
        return sequence

    def send(self, host, port, payload, timeout=0.3):
        """Transmit a command; delivery/hardware acknowledgement is unconfirmed."""
        state = self._state(host, port)
        sequence = self._allocate(state)
        with self._socket_factory(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.connect((host, int(port)))
            sock.send(frame(COMMAND, payload, sequence))
        return True

    def request(self, host, port, payload, timeout=0.3, inquiry=None, _message_type=None, _sequence=None, _accepted_types=None):
        state = self._state(host, port)
        sequence = self._allocate(state) if _sequence is None else _sequence
        if inquiry is None:
            inquiry = len(payload) > 1 and payload[1] == 0x09
        message_type = _message_type or (INQUIRY if inquiry else COMMAND)
        packet = frame(message_type, payload, sequence)
        duration = max(0.001, float(timeout))
        started = time.monotonic()
        deadline = started + duration
        retry_at = started + duration / 2
        with self._socket_factory(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(max(0.001, timeout))
            sock.connect((host, int(port)))
            sock.send(packet)
            retried = False
            while True:
                now = time.monotonic()
                if now >= deadline:
                    return b""
                if not retried and now >= retry_at:
                    sock.send(packet)
                    retried = True
                sock.settimeout(max(0.001, min(deadline - now, retry_at - now if not retried else deadline - now)))
                try:
                    reply = sock.recv(4096)
                except socket.timeout:
                    continue
                try:
                    reply_type, reply_sequence, body = parse_frame(reply)
                except ValueError:
                    continue
                if reply_sequence != sequence:
                    continue
                if len(body) > 1 and body[1] & 0xF0 == 0x60:
                    raise OSError("VISCA-IP camera error")
                if inquiry and reply_type != REPLY:
                    continue
                # VISCA inquiries acknowledge first, then send completion/data.
                if inquiry and len(body) > 1 and body[1] & 0xF0 == 0x40:
                    continue
                if reply_type in (_accepted_types or (REPLY, CONTROL)):
                    return body

    def reset(self, host, port, timeout=0.3):
        state = self._state(host, port)
        result = self.request(host, port, b"\x01", timeout, inquiry=False, _message_type=RESET, _sequence=0, _accepted_types=(CONTROL,))
        if result == b"\x01":
            with state["lock"]:
                state["sequence"] = 0
            return result
        return b""


DEFAULT_TRANSPORT = ViscaIpTransport()
