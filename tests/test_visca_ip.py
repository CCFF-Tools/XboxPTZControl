import socket
import threading
import unittest
from unittest.mock import patch

from visca_ip import COMMAND, CONTROL, INQUIRY, REPLY, RESET, ViscaIpTransport, frame, parse_frame


class FakeSocket:
    def __init__(self, *args):
        self.sent = []
        self.timeout = None
        self.replies = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def settimeout(self, value):
        self.timeout = value

    def connect(self, address):
        self.address = address

    def send(self, packet):
        self.sent.append((packet, self.address))
        message, sequence, _ = parse_frame(packet)
        self.replies.append(frame(CONTROL, b"\x01", sequence) if message == RESET else frame(REPLY, b"\x90\x50\xff", sequence))

    def recv(self, size):
        if self.replies:
            return self.replies.pop(0)
        raise socket.timeout


class TransportTests(unittest.TestCase):
    def test_framing_and_correlated_reply(self):
        sockets = []

        def factory(*args):
            sock = FakeSocket(*args)
            sockets.append(sock)
            return sock

        transport = ViscaIpTransport(factory)
        self.assertEqual(transport.request("cam-a", 52381, b"\x81\x09\x00\x02\xff"), b"\x90\x50\xff")
        self.assertEqual(sockets[0].sent[0][0], b"\x01\x10\x00\x05\x00\x00\x00\x00\x81\x09\x00\x02\xff")
        message, sequence, payload = parse_frame(sockets[0].sent[0][0])
        self.assertEqual((message, sequence, payload), (INQUIRY, 0, b"\x81\x09\x00\x02\xff"))

    def test_sequences_are_independent_per_endpoint_and_commands_do_not_wait(self):
        sockets = []

        def factory(*args):
            sock = FakeSocket(*args)
            sockets.append(sock)
            return sock

        transport = ViscaIpTransport(factory)
        transport.send("cam-a", 52381, b"\x81\x01\x04\x07\x00\xff")
        transport.send("cam-b", 52381, b"\x81\x01\x04\x07\x00\xff")
        self.assertEqual(parse_frame(sockets[0].sent[0][0])[0:2], (COMMAND, 0))
        self.assertEqual(parse_frame(sockets[1].sent[0][0])[0:2], (COMMAND, 0))

    def test_sequences_increment_wrap_and_remain_endpoint_local(self):
        sockets = []

        def factory(*args):
            sock = FakeSocket(*args)
            sockets.append(sock)
            return sock

        transport = ViscaIpTransport(factory)
        transport._state("cam-a", 52381)["sequence"] = 0xFFFFFFFF
        for host in ("cam-a", "cam-a", "cam-b", "cam-c"):
            transport.send(host, 52381, b"x")
        sequences = [parse_frame(sock.sent[0][0])[1] for sock in sockets]
        self.assertEqual(sequences, [0xFFFFFFFF, 0, 0, 0])

    def test_command_never_receives_and_is_not_blocked_by_inquiry(self):
        inquiry_entered = threading.Event()
        release_inquiry = threading.Event()
        sockets = []

        class BlockingSocket(FakeSocket):
            def send(self, packet):
                self.sent.append((packet, self.address))

            def recv(self, _size):
                inquiry_entered.set()
                release_inquiry.wait(1)
                raise socket.timeout

        class CommandSocket(BlockingSocket):
            def recv(self, _size):
                raise AssertionError("commands must not receive")

        def factory(*args):
            sock = BlockingSocket(*args) if not sockets else CommandSocket(*args)
            sockets.append(sock)
            return sock

        transport = ViscaIpTransport(factory)
        thread = threading.Thread(
            target=transport.request,
            args=("cam", 52381, b"\x81\x09"),
            kwargs={"timeout": 0.01, "inquiry": True},
        )
        thread.start()
        self.assertTrue(inquiry_entered.wait(1))
        transport.send("cam", 52381, b"command")
        self.assertEqual(parse_frame(sockets[1].sent[0][0])[:2], (COMMAND, 1))
        release_inquiry.set()
        thread.join(1)
        self.assertFalse(thread.is_alive())

    def test_reset_uses_reset_header_and_restarts_sequence(self):
        sockets = []

        def factory(*args):
            sock = FakeSocket(*args)
            sockets.append(sock)
            return sock

        transport = ViscaIpTransport(factory)
        transport.send("cam", 52381, b"\x81\x01\x04\x07\x00\xff")
        transport.reset("cam", 52381)
        transport.send("cam", 52381, b"\x81\x01\x04\x07\x00\xff")
        self.assertEqual(sockets[1].sent[0][0], b"\x02\x00\x00\x01\x00\x00\x00\x00\x01")
        self.assertEqual(parse_frame(sockets[2].sent[0][0])[1], 0)

    def test_endpoint_lock_serializes_requests(self):
        transport = ViscaIpTransport()
        state = transport._state("cam", 52381)
        entered = threading.Event()
        release = threading.Event()

        def holder():
            with state["lock"]:
                entered.set()
                release.wait(1)

        thread = threading.Thread(target=holder)
        thread.start()
        self.assertTrue(entered.wait(1))
        self.assertFalse(state["lock"].acquire(blocking=False))
        release.set()
        thread.join()

    def test_parse_frame_rejects_trailing_data_and_payload_over_16(self):
        packet = frame(REPLY, b"abc", 4)
        with self.assertRaises(ValueError):
            parse_frame(packet + b"extra")
        with self.assertRaises(ValueError):
            parse_frame(frame(REPLY, b"x" * 17, 4))

    def test_inquiry_ignores_ack_and_returns_completion(self):
        class InquirySocket(FakeSocket):
            def send(self, packet):
                self.sent.append((packet, self.address))
                _, sequence, _ = parse_frame(packet)
                self.replies.extend((
                    frame(REPLY, b"\x90\x41\xff", sequence),
                    frame(REPLY, b"\x90\x50\x12\xff", sequence),
                ))

        transport = ViscaIpTransport(InquirySocket)
        self.assertEqual(transport.request("cam", 52381, b"\x81\x09", inquiry=True), b"\x90\x50\x12\xff")

    def test_visca_error_uses_body_status_byte(self):
        class ErrorSocket(FakeSocket):
            def send(self, packet):
                self.sent.append((packet, self.address))
                _, sequence, _ = parse_frame(packet)
                self.replies.append(frame(REPLY, b"\x90\x61\x02\xff", sequence))

        with self.assertRaises(OSError):
            ViscaIpTransport(ErrorSocket).request("cam", 52381, b"\x81\x09", inquiry=True)

    def test_reset_requires_exact_control_body(self):
        sockets = []

        class WrongResetSocket(FakeSocket):
            def send(self, packet):
                self.sent.append((packet, self.address))
                _, sequence, _ = parse_frame(packet)
                self.replies.append(frame(CONTROL, b"\x01\x00", sequence))

        def factory(*args):
            sock = WrongResetSocket(*args)
            sockets.append(sock)
            return sock

        transport = ViscaIpTransport(factory)
        transport.send("cam", 52381, b"x")
        self.assertEqual(transport.reset("cam", 52381), b"")
        transport.send("cam", 52381, b"x")
        # Invalid reset must not rewind the endpoint sequence.
        self.assertEqual(parse_frame(sockets[-1].sent[0][0])[1], 1)

    def test_retry_reuses_sequence_and_deadline_is_deterministic(self):
        class TimeoutSocket(FakeSocket):
            def send(self, packet):
                self.sent.append((packet, self.address))

            def recv(self, _size):
                raise socket.timeout

        sock = TimeoutSocket()
        with patch("visca_ip.time.monotonic", side_effect=[0.0, 0.0, 0.5, 1.0]):
            result = ViscaIpTransport(lambda *_: sock).request(
                "cam", 52381, b"\x81\x09", timeout=1.0, inquiry=True
            )
        self.assertEqual(result, b"")
        self.assertEqual(len(sock.sent), 2)
        self.assertEqual(parse_frame(sock.sent[0][0])[1], parse_frame(sock.sent[1][0])[1])

    def test_malformed_reply_is_ignored_until_deadline(self):
        class MalformedSocket(FakeSocket):
            def send(self, packet):
                self.sent.append((packet, self.address))

            def recv(self, _size):
                if not hasattr(self, "returned_bad"):
                    self.returned_bad = True
                    return b"bad"
                raise socket.timeout

        sock = MalformedSocket()
        with patch("visca_ip.time.monotonic", side_effect=[0.0, 0.0, 0.25, 0.5, 1.0]):
            result = ViscaIpTransport(lambda *_: sock).request(
                "cam", 52381, b"\x81\x09", timeout=1.0, inquiry=True
            )
        self.assertEqual(result, b"")


if __name__ == "__main__":
    unittest.main()
