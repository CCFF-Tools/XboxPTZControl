import queue
import json
import sys
import types
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from streamdeck_control import (
    ActionKind,
    DeckAction,
    parse_visca_telemetry,
    StreamDeckController,
    ThumbnailStore,
    camera_label_lines,
    key_layout,
    map_key_action,
    preset_recall_packet,
    preset_set_packet,
    resolve_deck_action,
    status_key_lines,
)


class StreamDeckControlTests(unittest.TestCase):
    def test_visca_ip_tilt_speed_is_clamped_to_18(self):
        source = Path(__file__).parents[1].joinpath("ptzpad.py").read_text()
        self.assertIn('if cam[1] == "visca-ip":\n        tilt_speed = min(tilt_speed, 0x12)', source)

    def test_key_mapping_adapts_to_key_count(self):
        self.assertEqual(map_key_action(0, 6).kind, ActionKind.PREVIOUS_CAMERA)
        self.assertEqual(map_key_action(1, 6).kind, ActionKind.NEXT_CAMERA)
        self.assertEqual(map_key_action(2, 6).kind, ActionKind.TOGGLE_SAVE)
        self.assertEqual(map_key_action(3, 6), DeckAction(ActionKind.PRESET, 1))
        self.assertEqual(map_key_action(5, 6), DeckAction(ActionKind.PRESET, 3))
        self.assertIsNone(map_key_action(6, 6))

    def test_exact_visca_preset_packets_and_bounds(self):
        self.assertEqual(preset_set_packet(1), bytes.fromhex("81 01 04 3f 01 01 ff"))
        self.assertEqual(preset_recall_packet(12), bytes.fromhex("81 01 04 3f 02 0c ff"))
        for helper in (preset_set_packet, preset_recall_packet):
            for value in (0, 100):
                with self.assertRaises(ValueError):
                    helper(value)

    def test_callback_enqueues_save_toggle_and_preset(self):
        actions = queue.Queue()
        controller = StreamDeckController(actions)

        class Deck:
            def key_count(self):
                return 5

        controller._key_callback(Deck(), 2, True)
        controller._key_callback(Deck(), 3, True)
        self.assertEqual(actions.get_nowait(), DeckAction(ActionKind.TOGGLE_SAVE))
        self.assertEqual(actions.get_nowait(), DeckAction(ActionKind.PRESET, 1))

    def test_save_toggle_then_preset_sets_and_disarms(self):
        armed, packet, label = resolve_deck_action(DeckAction(ActionKind.TOGGLE_SAVE), False)
        self.assertTrue(armed)
        self.assertIsNone(packet)
        armed, packet, label = resolve_deck_action(DeckAction(ActionKind.PRESET, 4), armed)
        self.assertFalse(armed)
        self.assertEqual(packet, preset_set_packet(4))
        self.assertEqual(label, "preset-set")

    def test_normal_preset_recalls(self):
        armed, packet, label = resolve_deck_action(DeckAction(ActionKind.PRESET, 2), False)
        self.assertFalse(armed)
        self.assertEqual(packet, preset_recall_packet(2))
        self.assertEqual(label, "preset-recall")

    def test_snapshot_is_json_safe(self):
        controller = StreamDeckController(queue.Queue())
        controller._device = controller._device_name(type("Fake", (), {"id": lambda self: "Deck Mini"})())
        json.dumps(controller.snapshot())
        self.assertEqual(controller.snapshot()["device"], "Deck Mini")

    def test_ptzpad_starts_deck_before_joystick_wait(self):
        source = Path(__file__).parents[1].joinpath("ptzpad.py").read_text()
        self.assertLess(source.index("_streamdeck.start()"), source.rindex("js = wait_for_joystick()"))
        body = source[source.index("def wait_for_joystick"):source.index("_streamdeck = StreamDeckController")]
        self.assertIn("process_streamdeck_actions()", body)

    def test_configure_disable_closes_fake_and_snapshot_is_safe(self):
        class FakeDeck:
            def __init__(self):
                self.reset_count = 0
                self.close_count = 0
                self.brightness = None
            def reset(self): self.reset_count += 1
            def close(self): self.close_count += 1
            def set_brightness(self, value): self.brightness = value

        controller = StreamDeckController(queue.Queue())
        fake = FakeDeck()
        controller._deck = fake
        controller.configure(enabled=False, brightness=20)
        self.assertEqual((fake.reset_count, fake.close_count), (1, 1))
        self.assertFalse(controller.snapshot()["enabled"])
        json.dumps(controller.snapshot())

    def test_configure_brightness_applies_to_open_fake(self):
        class FakeDeck:
            def set_brightness(self, value): self.brightness = value
        controller = StreamDeckController(queue.Queue())
        fake = FakeDeck(); controller._deck = fake
        controller.configure(enabled=True, brightness=72)
        self.assertEqual(fake.brightness, 72)
        self.assertEqual(controller.snapshot()["brightness"], 72)

    def test_installer_prefers_verified_os_package_then_pip_fallback(self):
        source = Path(__file__).parents[1].joinpath("install.sh").read_text()
        import_check = source.index("/usr/bin/python3 -c 'import StreamDeck'")
        apt_package = source.index("python3-elgato-streamdeck")
        pip_fallback = source.index("pip3 install streamdeck")
        self.assertLess(import_check, apt_package)
        self.assertLess(apt_package, pip_fallback)
        self.assertIn("apt-cache show python3-elgato-streamdeck", source)

    def test_renderer_supports_legacy_pilhelper_api(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is unavailable in this environment")

        class LegacyHelper:
            @staticmethod
            def create_image(deck):
                return Image.new("RGBA", (64, 32))

            @staticmethod
            def to_native_format(deck, image):
                return image.tobytes()

        class FakeDeck:
            def __init__(self):
                self.images = []

            def key_count(self):
                return 4

            def set_key_image(self, key, image):
                self.images.append((key, image))

        streamdeck_module = types.ModuleType("StreamDeck")
        helpers_module = types.ModuleType("StreamDeck.ImageHelpers")
        helpers_module.PILHelper = LegacyHelper
        streamdeck_module.ImageHelpers = helpers_module
        deck = FakeDeck()
        controller = StreamDeckController(queue.Queue())
        controller._deck = deck
        with patch.dict(sys.modules, {"StreamDeck": streamdeck_module, "StreamDeck.ImageHelpers": helpers_module}):
            controller._render()
        self.assertEqual(len(deck.images), 4)
        self.assertIsNotNone(controller.snapshot()["last_render_at"])
        self.assertIsNone(controller.snapshot()["last_error"])

    def test_renderer_uses_native_image_size(self):
        source = Path(__file__).parents[1].joinpath("streamdeck_control.py").read_text()
        self.assertIn("native_image.size", source)
        self.assertNotIn('size["width"]', source)
        self.assertNotIn('size["height"]', source)

    def test_snapshot_validation_and_safe_thumbnail_path(self):
        from streamdeck_control import ThumbnailStore, validate_snapshot
        jpeg = b"\xff\xd8" + b"x" * 20 + b"\xff\xd9"
        self.assertEqual(validate_snapshot(jpeg), jpeg)
        with self.assertRaises(ValueError):
            validate_snapshot(b"not-an-image")
        path = ThumbnailStore("/tmp/ptz-thumb-test").path(("camera/../bad", "tcp", 1), 2)
        self.assertNotIn("..", path.name)
        store = ThumbnailStore("/tmp/ptz-thumb-test")
        self.assertNotEqual(store.path(("cam", "tcp", 1), 1), store.path(("cam", "tcp", 2), 1))

    def test_thumbnail_reservation_invalidates_older_capture(self):
        class Response:
            headers = {"Content-Type": "image/jpeg"}

            def __init__(self, payload):
                self.payload = payload

            def read(self, _):
                return self.payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        class Opener:
            def __init__(self, payload):
                self.payload = payload
                self.request = None

            def open(self, request, timeout):
                self.request = request
                return Response(self.payload)

        old = b"\xff\xd8" + b"old-image-data" * 2 + b"\xff\xd9"
        new = b"\xff\xd8" + b"new-image-data" * 2 + b"\xff\xd9"
        with tempfile.TemporaryDirectory() as root:
            store = ThumbnailStore(root)
            target = store.path(("cam", "tcp", 1), 1)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(old)
            opener = Opener(new)
            with patch("streamdeck_control.build_opener", return_value=opener):
                first = store.reserve(("cam", "tcp", 1), 1)
                second = store.reserve(("cam", "tcp", 1), 1)
                store.capture(("cam", "tcp", 1), 1, reservation=first)
                self.assertEqual(target.read_bytes(), old)
                store.capture(("cam", "tcp", 1), 1, reservation=second)
            self.assertEqual(target.read_bytes(), new)
            self.assertIn("ptzpad_ts=", opener.request.full_url)
            self.assertEqual(
                opener.request.headers["Cache-control"],
                "no-cache, no-store, max-age=0",
            )
            self.assertEqual(opener.request.headers["Pragma"], "no-cache")

    def test_thumbnail_double_fetch_persists_second_frame(self):
        class TwoResponse:
            def __init__(self, values):
                self.values = iter(values)
                self.requests = []

            def open(self, request, timeout):
                self.requests.append(request)

                class R:
                    headers = {"Content-Type": "image/jpeg"}

                    def __init__(self, data):
                        self.data = data

                    def read(self, _):
                        return self.data

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        pass

                return R(next(self.values))

        first = b"\xff\xd8" + b"first-frame-data" * 2 + b"\xff\xd9"
        second = b"\xff\xd8" + b"second-frame-data" * 2 + b"\xff\xd9"
        with tempfile.TemporaryDirectory() as root:
            sleeps = []
            store = ThumbnailStore(root, sleeper=sleeps.append)
            opener = TwoResponse([first, second])
            reservation = store.reserve(("cam", "tcp", 1), 1)
            with patch("streamdeck_control.build_opener", return_value=opener):
                store.capture(("cam", "tcp", 1), 1, reservation=reservation)
            self.assertEqual(len(opener.requests), 2)
            self.assertNotEqual(
                opener.requests[0].full_url,
                opener.requests[1].full_url,
            )
            self.assertEqual(sleeps, [0.25])
            self.assertEqual(
                store.path(("cam", "tcp", 1), 1).read_bytes(),
                second,
            )

    def test_three_visca_ip_cameras_isolate_same_preset_and_use_http_80(self):
        class Responses:
            def __init__(self, payloads):
                self.payloads = iter(payloads)
                self.requests = []

            def open(self, request, timeout):
                self.requests.append(request)
                payload = next(self.payloads)

                class Response:
                    headers = {"Content-Type": "image/jpeg"}
                    def __enter__(self): return self
                    def __exit__(self, *_): return False
                    def read(self, _): return payload

                return Response()

        cameras = [
            (f"192.168.10.{index}", "visca-ip", 52381)
            for index in (101, 102, 103)
        ]
        frames = [
            b"\xff\xd8" + bytes([index]) * 20 + b"\xff\xd9"
            for index in range(1, 7)
        ]
        opener = Responses(frames)
        with tempfile.TemporaryDirectory() as root, patch(
            "streamdeck_control.build_opener", return_value=opener
        ):
            store = ThumbnailStore(root, sleeper=lambda _: None)
            for camera in cameras:
                store.capture(camera, 4)
            paths = [store.path(camera, 4) for camera in cameras]
            self.assertEqual(len(set(paths)), 3)
            self.assertEqual([path.read_bytes() for path in paths], frames[1::2])
        self.assertEqual(len(opener.requests), 6)
        for request in opener.requests:
            self.assertTrue(request.full_url.startswith("http://192.168.10."))
            self.assertIn("/snapshot.jpg?", request.full_url)
            self.assertNotIn(":52381", request.full_url)

    def test_failed_capture_preserves_existing_camera_thumbnail(self):
        cameras = [
            ("192.168.10.101", "visca-ip", 52381),
            ("192.168.10.102", "visca-ip", 52381),
        ]
        good = b"\xff\xd8" + b"existing-image" * 2 + b"\xff\xd9"
        with tempfile.TemporaryDirectory() as root:
            store = ThumbnailStore(root, sleeper=lambda _: None)
            for camera in cameras:
                target = store.path(camera, 2)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(good + camera[0].encode())
            before = [store.path(camera, 2).read_bytes() for camera in cameras]
            with patch("streamdeck_control.build_opener", side_effect=OSError("no snapshot")):
                with self.assertRaises(OSError):
                    store.capture(cameras[0], 2)
            self.assertEqual(
                [store.path(camera, 2).read_bytes() for camera in cameras],
                before,
            )

    def test_switching_between_three_cameras_renders_each_thumbnail(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is unavailable in this environment")

        class Helper:
            @staticmethod
            def create_key_image(_deck): return Image.new("RGB", (32, 32))
            @staticmethod
            def to_native_key_format(_deck, image): return image.getpixel((1, 1))

        class Deck:
            def __init__(self): self.images = {}
            def key_count(self): return 15
            def set_key_image(self, key, image): self.images[key] = image

        streamdeck_module = types.ModuleType("StreamDeck")
        helpers_module = types.ModuleType("StreamDeck.ImageHelpers")
        helpers_module.PILHelper = Helper
        streamdeck_module.ImageHelpers = helpers_module
        cameras = [
            (f"192.168.10.{index}", "visca-ip", 52381)
            for index in (101, 102, 103)
        ]
        colors = [(220, 10, 10), (10, 220, 10), (10, 10, 220)]
        with tempfile.TemporaryDirectory() as root, patch.dict(
            sys.modules,
            {"StreamDeck": streamdeck_module, "StreamDeck.ImageHelpers": helpers_module},
        ):
            controller = StreamDeckController(queue.Queue())
            controller._thumbnails = ThumbnailStore(root)
            deck = Deck()
            controller._deck = deck
            for camera, color in zip(cameras, colors):
                target = controller._thumbnails.path(camera, 1)
                target.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGB", (32, 32), color).save(target, format="PNG")
            observed = []
            for index, camera in enumerate(cameras):
                controller.update(index, f"Camera {index + 1}", 3, False, camera)
                observed.append(deck.images[1])
            controller.close()
        self.assertEqual(observed, colors)

    def test_save_capture_keeps_selected_camera_tuple_and_recall_does_not_capture(self):
        controller = StreamDeckController(queue.Queue())
        camera = ("192.168.10.102", "visca-ip", 52381)
        controller.update(1, "Camera 2", 3, False, camera)
        with patch.object(controller, "_capture_thumbnail") as capture:
            controller.capture_thumbnail(camera, 7)
        self.assertEqual(controller._camera_host, camera)
        capture.assert_called_once()
        armed, _, label = resolve_deck_action(DeckAction(ActionKind.PRESET, 7), False)
        self.assertFalse(armed)
        self.assertEqual(label, "preset-recall")
        self.assertEqual(capture.call_count, 1)
        source = Path(__file__).parents[1].joinpath("ptzpad.py").read_text()
        action_loop = source[
            source.index("def process_streamdeck_actions"):
            source.index("def _update_streamdeck")
        ]
        self.assertIn('label == "preset-set"', action_loop)
        self.assertIn("_streamdeck.capture_thumbnail(CAMS[cur], action.preset)", action_loop)
        self.assertNotIn('label == "preset-recall" and _streamdeck', action_loop)

    def test_telemetry_worker_wiring_and_render_surface(self):
        from unittest.mock import patch
        controller = StreamDeckController(queue.Queue())
        controller.set_telemetry_camera(("camera", "tcp", 5678))
        with patch("streamdeck_control.poll_visca_telemetry", return_value={"wb_mode": "Auto", "ae_mode": "SAE"}):
            controller._poll_telemetry_once()
        self.assertEqual(controller.snapshot()["telemetry"]["wb_mode"], "Auto")
        controller.close()

    def test_telemetry_mode_labels(self):
        from streamdeck_control import telemetry_mode, inquiry_packet, FOCUS_INQUIRY, FOCUS_TOGGLE
        self.assertEqual(telemetry_mode("wb_mode", "00"), "Auto")
        self.assertEqual(telemetry_mode("wb_mode", "05"), "Manual")
        self.assertEqual(telemetry_mode("wb_mode", "20"), "ColorTemp")
        self.assertEqual(telemetry_mode("ae_mode", "0a"), "SAE")
        self.assertEqual(telemetry_mode("ae_mode", "0d"), "Bright")
        self.assertEqual(telemetry_mode("ae_mode", "ff"), "ff")
        self.assertEqual(telemetry_mode("focus_mode", "02"), "Auto")
        self.assertEqual(telemetry_mode("focus_mode", "03"), "Manual")
        self.assertEqual(inquiry_packet("focus_mode"), FOCUS_INQUIRY)
        self.assertEqual(FOCUS_TOGGLE, b"\x81\x01\x04\x38\x10\xff")

    def test_focus_response_parser_accepts_single_byte_modes(self):
        self.assertEqual(parse_visca_telemetry(b"\x90\x50\x02\xff"), {"value": "02"})
        self.assertEqual(parse_visca_telemetry(b"\x90\x50\x03\xff"), {"value": "03"})
        self.assertEqual(parse_visca_telemetry(b"\x90\x50\x02"), {})
        self.assertEqual(parse_visca_telemetry(b"\x90\x41\x02\xff"), {})
        self.assertEqual(parse_visca_telemetry(b"\x90\x50\x02\x00"), {})
        self.assertEqual(parse_visca_telemetry(b"\x90\x50\x7f\xff"), {"value": "7f"})

    def test_visca_frame_reader_handles_fragmented_and_coalesced(self):
        from streamdeck_control import recv_visca_frame

        class Socket:
            def __init__(self, chunks): self.chunks = iter(chunks)
            def recv(self, _): return next(self.chunks, b"")

        self.assertEqual(
            recv_visca_frame(Socket([b"\x90\x50", b"\x03", b"\xff"])),
            b"\x90\x50\x03\xff",
        )
        self.assertEqual(
            recv_visca_frame(Socket([b"\x90\x41\xff\x90\x50\x02\xff"])),
            b"\x90\x50\x02\xff",
        )
        self.assertEqual(recv_visca_frame(Socket([b"\x90\x50\x02"])), b"\x90\x50\x02")

    def _run_focus_refresh(self, baseline, responses):
        controller = StreamDeckController(queue.Queue())
        controller.set_telemetry_camera(("camera", "tcp", 5678))
        with controller._lock:
            controller._telemetry = {} if baseline is None else {"focus_mode": baseline}
        with patch("streamdeck_control.poll_focus_mode", side_effect=responses):
            controller.refresh_telemetry(delay=0)
            import time; time.sleep(0.45)
        result = controller.snapshot()["telemetry"].get("focus_mode")
        controller.close()
        return result

    def test_refresh_known_baseline_settles_before_commit(self):
        self.assertEqual(self._run_focus_refresh("Auto", ["Auto", "Manual", "Manual"]), "Manual")
        self.assertEqual(self._run_focus_refresh("Auto", ["Auto", "Auto", "Auto"]), "Auto")

    def test_refresh_unknown_baseline_requires_settled_response(self):
        self.assertEqual(self._run_focus_refresh(None, ["Auto", "Manual", "Manual"]), "Manual")
        self.assertIsNone(self._run_focus_refresh(None, ["Auto", "Manual", "Auto"]))

    def test_refresh_rapid_double_toggle_settles_latest_mode(self):
        self.assertEqual(self._run_focus_refresh("Auto", ["Manual", "Auto", "Auto"]), "Auto")

    def test_refresh_stale_generation_does_not_commit(self):
        controller = StreamDeckController(queue.Queue())
        controller.set_telemetry_camera(("old", "tcp", 1))
        with patch("streamdeck_control.poll_focus_mode", return_value="Manual"):
            controller.refresh_telemetry(delay=0.05)
            controller.set_telemetry_camera(("new", "tcp", 2))
            import time; time.sleep(0.15)
        self.assertNotIn("focus_mode", controller.snapshot()["telemetry"])
        controller.close()

    def test_udp_poll_uses_connected_socket(self):
        import streamdeck_control
        class Datagram:
            def __init__(self): self.connected = False
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def settimeout(self, _): pass
            def connect(self, address): self.connected = True; self.address = address
            def send(self, packet): self.packet = packet
            def recv(self, _):
                assert self.connected
                return b"\x90\x50\x03\xff"
        fake = Datagram()
        with patch.object(streamdeck_control.socket, "socket", return_value=fake):
            self.assertEqual(streamdeck_control.poll_focus_mode(("camera", "udp", 1259)), "Manual")
        self.assertTrue(fake.connected)

    def test_focus_inquiry_survives_other_inquiry_failure(self):
        from streamdeck_control import poll_visca_telemetry

        class FakeSocket:
            def __init__(self, response):
                self.response = response
            def __enter__(self):
                return self
            def __exit__(self, *_):
                return False
            def settimeout(self, _):
                pass
            def sendall(self, packet):
                self.packet = packet
                if packet.endswith(b"\x35\xff"):
                    raise OSError("unsupported")
            def recv(self, _):
                if self.packet.endswith(b"\x39\xff"):
                    return b"\x90\x50\x0a\xff"
                return b"\x90\x50\x03\xff"

        def connect(_address, timeout=None):
            return FakeSocket(None)

        with patch("streamdeck_control.socket.create_connection", side_effect=connect):
            values = poll_visca_telemetry(("camera", "tcp", 5678))
        self.assertEqual(values["focus_mode"], "Manual")

    def test_camera_label_layout_preserves_full_ipv4(self):
        lines = camera_label_lines("192.168.10.44")
        self.assertEqual("".join(lines), "192.168.10.44")
        wrapped = camera_label_lines("A very long camera name")
        self.assertLessEqual(len(wrapped), 2)
        self.assertTrue(all(len(line) <= 10 for line in wrapped))

    def test_original_v2_layout_and_legacy_mapping(self):
        layout = key_layout(15)
        self.assertEqual([key for key, value in layout.items() if value[0] in ("status", "status_next")], [0, 5, 10])
        preset_keys = [1, 2, 3, 6, 7, 8, 9, 11, 12, 13, 14]
        self.assertEqual(
            [layout[key][1] for key in preset_keys],
            list(range(1, 12)),
        )
        self.assertEqual(map_key_action(0, 15).kind, ActionKind.NEXT_CAMERA)
        self.assertEqual(
            map_key_action(4, 15),
            DeckAction(ActionKind.TOGGLE_SAVE),
        )
        self.assertIsNone(map_key_action(5, 15))
        self.assertIsNone(map_key_action(10, 15))
        for preset, key in enumerate(preset_keys, start=1):
            self.assertEqual(
                map_key_action(key, 15),
                DeckAction(ActionKind.PRESET, preset),
            )
        actions = [map_key_action(key, 15) for key in range(15)]
        self.assertNotIn(DeckAction(ActionKind.PREVIOUS_CAMERA), actions)
        self.assertEqual(key_layout(6)[0][0], "previous")

    def test_original_v2_status_lines(self):
        telemetry = {"wb_mode": "Auto", "ae_mode": "Manual"}
        camera = ("192.168.10.44", "tcp", 5678)
        self.assertEqual(
            status_key_lines(0, 1, 3, "Camera 192.168.10.44", camera, 18, 5, telemetry),
            ["Cam 2/3", "Camera 192", ".168.10.44"],
        )
        self.assertEqual(
            status_key_lines(5, 1, 3, "Camera", camera, 18, 5, telemetry),
            ["PT 18", "Zoom 5", "AF -"],
        )
        self.assertEqual(status_key_lines(5, 1, 3, "Camera", camera, 18, 5,
                                          {"focus_mode": "Auto"})[-1], "AF Auto")
        self.assertEqual(status_key_lines(5, 1, 3, "Camera", camera, 18, 5,
                                          {"focus_mode": "Manual"})[-1], "AF Manual")
        bottom = status_key_lines(
            10,
            1,
            3,
            "Camera",
            camera,
            18,
            5,
            telemetry,
        )
        self.assertEqual(bottom, ["192.168.10", ".44", "WB Auto", "AE Manual"])

    def test_ptzpad_speed_branches_refresh_deck(self):
        source = Path(__file__).parents[1].joinpath("ptzpad.py").read_text()
        self.assertIn("max_speed = min(max_speed + 1", source)
        self.assertIn("max_speed = max(max_speed - 1", source)
        self.assertIn("zoom_speed = min(zoom_speed + 1", source)
        self.assertIn("zoom_speed = max(zoom_speed - 1", source)
        self.assertGreaterEqual(source.count("_update_streamdeck()"), 7)

    def test_telemetry_switch_does_not_commit_stale_poll(self):
        controller = StreamDeckController(queue.Queue())
        controller.set_telemetry_camera(("a", "tcp", 1))
        def stale_poll(camera):
            controller.set_telemetry_camera(("b", "tcp", 2))
            return {"wb_mode": "Auto"}
        with patch("streamdeck_control.poll_visca_telemetry", side_effect=stale_poll):
            controller._poll_telemetry_once()
        self.assertEqual(controller.snapshot()["telemetry"], {})


if __name__ == "__main__":
    unittest.main()
