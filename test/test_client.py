from __future__ import annotations

import io
import json
import os
import pathlib
import runpy
import subprocess
import tempfile
import unittest
from itertools import permutations, product
from unittest import mock

from omarchy_protect.client import (
    Camera,
    ProtectClient,
    ProtectError,
    SameOriginRedirectHandler,
    SecretStore,
    _stream_manifest,
    _stream_relay_command,
    canonical_console_url,
    launch_mpv,
    runtime_frame_path,
    persist_settings,
    validate_api_key,
    validate_camera_id,
    watch_snapshots,
    write_snapshot,
)


class FakeHeaders(dict):
    def get_content_type(self) -> str:
        return self.get("Content-Type", "application/octet-stream").split(";", 1)[0]


class FakeResponse(io.BytesIO):
    def __init__(self, body: bytes, content_type: str = "application/json") -> None:
        super().__init__(body)
        self.headers = FakeHeaders({"Content-Type": content_type, "Content-Length": str(len(body))})

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


class ClientTests(unittest.TestCase):
    def test_malformed_api_keys_fail_without_exposing_or_using_the_key(self) -> None:
        rejected = (
            "synthetic-secret\r\nX-Unwanted: value",
            "synthetic-secret\x00value",
            "synthetic-secret\tvalue",
            "synthetic-secret\x7fvalue",
            "synthetic-secret\u2603",
            "synthetic-secret" + "x" * 4096,
        )
        for raw, leading, trailing in product(rejected, ("", " "), ("", "\n")):
            key = leading + raw + trailing
            with self.subTest(length=len(raw), padded=bool(leading or trailing)):
                with mock.patch("urllib.request.build_opener") as opener:
                    with self.assertRaises(ProtectError) as failure:
                        ProtectClient("https://console.example", key)
                    self.assertNotIn("synthetic-secret", str(failure.exception))
                    self.assertTrue(failure.exception.needs_auth)
                    opener.assert_not_called()
                with mock.patch("subprocess.run") as store:
                    with self.assertRaises(ProtectError) as failure:
                        SecretStore.store("https://console.example", key)
                    self.assertNotIn("synthetic-secret", str(failure.exception))
                    store.assert_not_called()

    def test_paste_and_storage_contract(self) -> None:
        # Only synthetic text, with the process boundary intercepted.
        for length in range(1, 4097):
            value = "x" * length
            self.assertEqual(validate_api_key(" " + value + "\n"), value)
        with mock.patch("subprocess.run") as store:
            for size, left, right in product((1, 4095, 4096), ("", " ", "\t"), ("", " ", "\n")):
                value = "x" * size
                pasted = left + value + right
                client = ProtectClient("https://console.example", pasted)
                self.assertEqual(client.api_key, value)
                store.reset_mock()
                SecretStore.store(client.console_url, pasted)
                self.assertEqual(store.call_count, 1)
                self.assertEqual(store.call_args.kwargs["input"], value)
                self.assertNotIn(value, store.call_args.args[0])

    def test_cli_rejection_is_local(self) -> None:
        cli = pathlib.Path(__file__).resolve().parents[1] / "bin" / "omarchy-protect"
        main = runpy.run_path(str(cli))["main"]
        for invalid, suffix in product(("\x00", "\t", "\x7f", "\u2603"), ("", "\n")):
            text = "fixture" + invalid + "value" + suffix
            with mock.patch("sys.argv", [str(cli), "--url", "https://console.example", "connect", "--stdin"]), \
                 mock.patch("sys.stdin", io.StringIO(text)), \
                 mock.patch("sys.stdout", new_callable=io.StringIO) as output, \
                 mock.patch("sys.stderr", new_callable=io.StringIO) as errors, \
                 mock.patch("socket.create_connection") as network, \
                 mock.patch("subprocess.run") as store:
                self.assertEqual(main(), 1)
            result = json.loads(output.getvalue())
            self.assertTrue(result["needsAuth"])
            self.assertEqual(result["error"], "Enter a valid UniFi API key")
            self.assertNotIn("fixture", output.getvalue())
            self.assertEqual(errors.getvalue(), "")
            network.assert_not_called()
            store.assert_not_called()

    def test_console_address_normal_form(self) -> None:
        for host, scheme, port, path, pad in product(
            ("Console.Example", "192.0.2.42", "[2001:db8::1]"), ("", "https://"),
            ("", ":8443", ":65535"), ("", "/", "//"), ("", " ")
        ):
            expected = "https://" + host.lower() + port
            self.assertEqual(canonical_console_url(pad + scheme + host + port + path + pad), expected)
            self.assertEqual(canonical_console_url(expected), expected)

    def test_console_root_requirement(self) -> None:
        for scheme, host, port, extension in product(
            ("https", "http", "file"),
            ("console.example", "unused:unused@console.example",
             "console.example\\@other.example", "console.example\n.other.example"),
            ("", ":bad"), ("", "/proxy/protect", "/?key=unused")
        ):
            url = f"{scheme}://{host}{port}{extension}"
            if scheme == "https" and host == "console.example" and not port and not extension:
                self.assertEqual(canonical_console_url(url), url)
            else:
                with self.assertRaises(ProtectError):
                    canonical_console_url(url)

    def test_camera_identifier_domain(self) -> None:
        for length in range(130):
            name = ("abc_123-Z" * 15)[:length]
            if 1 <= length <= 128:
                self.assertEqual(validate_camera_id(name), name)
            else:
                with self.assertRaises(ProtectError):
                    validate_camera_id(name)
        for code, prefix, suffix in product(range(128), ("", "camera", ".."), ("", "id", "camera")):
            symbol = chr(code)
            name = prefix + symbol + suffix
            if prefix != ".." and (symbol.isalnum() or symbol in "_-"):
                self.assertEqual(validate_camera_id(name), name)
            else:
                with self.assertRaises(ProtectError):
                    validate_camera_id(name)

    def test_redirect_selection(self) -> None:
        # Exercise the decision only. No network connection or authentication.
        hosts = ("console.example", "other.example")
        ports = (None, 8443)
        for source, port, target, destination in product(hosts, ports, hosts, ports):
            handler = SameOriginRedirectHandler(("https", source, port))
            start = f"https://{source}" + (":8443" if port else "") + "/api"
            end = f"https://{target}" + (":8443" if destination else "") + "/camera"
            request = mock.Mock(full_url=start)
            with mock.patch("urllib.request.HTTPRedirectHandler.redirect_request") as follow:
                if (source, port) == (target, destination):
                    handler.redirect_request(request, None, 302, "Found", {}, end)
                    self.assertEqual(follow.call_count, 1)
                    self.assertEqual(follow.call_args.args[-1], end)
                else:
                    with self.assertRaisesRegex(ProtectError, "another origin"):
                        handler.redirect_request(request, None, 302, "Found", {}, end)
                    follow.assert_not_called()

    def test_camera_order_and_states(self) -> None:
        # Neither ID order nor case-sensitive name order matches the reference.
        # The first two names tie after folding and must be ordered by ID.
        names = {"b": "door", "c": "Door", "a": "Yard"}
        states = {"connected": "CONNECTED", "CONNECTING": "CONNECTING",
                  "Disconnected": "DISCONNECTED", "unexpected": "UNKNOWN"}
        client = ProtectClient("https://console.example", "fixture")
        client.opener = mock.Mock()
        for count in range(4):
            for order in permutations(names, count):
                for wire in product(states, repeat=count):
                    by_id = dict(zip(order, wire))
                    payload = [dict(id=i, name=names[i], state=by_id[i], isMicEnabled=True,
                                    hasPackageCamera=i == "a") for i in order]
                    client.opener.open.return_value = FakeResponse(json.dumps(payload).encode())
                    expected = [Camera(i, names[i], states[by_id[i]]) for i in names if i in by_id]
                    self.assertEqual(client.cameras(), expected)

    def test_display_name_projection(self) -> None:
        client = ProtectClient("https://console.example", "fixture")
        client.opener = mock.Mock()
        fragments = {"": "", "Front": "Front", "Door": "Door", "\n": "",
                     "\u202e": "", "\x7f": "", "A" * 161: "A" * 161,
                     "Front\n": "Front", "\u202eDoor": "Door"}
        for parts in product(fragments, repeat=3):
            text = "".join(parts)
            projected = "".join(fragments[p] for p in parts)[:160] or "Unnamed camera"
            payload = [{"id": "a", "name": text}]
            client.opener.open.return_value = FakeResponse(json.dumps(payload).encode())
            self.assertEqual(client.cameras(), [Camera("a", projected, "UNKNOWN")])

    def test_snapshot_envelope(self) -> None:
        client = ProtectClient("https://console.example", "fixture")
        client.opener = mock.Mock()
        for mime, start, payload, end in product(
            ("image/jpeg", "image/jpeg; charset=binary", "image/png"),
            (b"", b"\xff\xd8"), (b"", b"image", b"not-a-jpeg"), (b"", b"\xff\xd9")
        ):
            body = start + payload + end
            client.opener.open.return_value = FakeResponse(body, mime)
            if start and end and mime.startswith("image/jpeg"):
                self.assertEqual(client.snapshot("camera"), body)
            else:
                with self.assertRaisesRegex(ProtectError, "invalid JPEG"):
                    client.snapshot("camera")

    def test_stream_quality_and_manifest(self) -> None:
        client = ProtectClient("https://console.example", "fixture")
        qualities = ("high", "medium", "low", "package")
        # Each row ranks streams from most to least desirable.
        ranks = {"auto": "0123", "high": "0123", "medium": "1023", "low": "2013"}
        urls = [f"rtsps://video.example/{q}?view" for q in qualities]
        for availability, preferred in product(product(range(4), repeat=4), ranks):
            # Absent, null, empty and selectable are distinct wire representations.
            payload = {qualities[i]: (None, "", urls[i])[kind - 1]
                       for i, kind in enumerate(availability) if kind}
            client.json = mock.Mock(return_value=payload)
            if 3 not in availability:
                with self.assertRaisesRegex(ProtectError, "No RTSPS"):
                    client.stream_url("camera", preferred)
                continue
            expected = next(urls[int(i)] for i in ranks[preferred] if availability[int(i)] == 3)
            selected = client.stream_url("camera", preferred)
            self.assertEqual(selected, expected)
            for verify in (False, True):
                lines = _stream_manifest(selected, verify).decode().split("\n")
                self.assertEqual(lines, [
                    "ffconcat version 1.0", f"file '{expected}'", "option rtsp_transport tcp",
                    f"option tls_verify {int(verify)}", "",
                ])

        for quality, value in product(qualities, ("rtsps://unused:unused@video.example/live",
                                                  "rtsps://video.example/live?view='bad'")):
            client.json = mock.Mock(return_value={quality: value})
            with self.assertRaisesRegex(ProtectError, "unsafe"):
                client.stream_url("camera")

    def test_stream_relay_avoids_startup_buffer_regression(self) -> None:
        command = _stream_relay_command()
        self.assertNotIn("nobuffer", command)
        self.assertEqual(command[-3:], ["-f", "matroska", "pipe:1"])
        self.assertEqual(command[command.index("-c") + 1], "copy")

    def test_lookup_outcomes(self) -> None:
        for code, out, err in product((0, 1), ("", "  ", " fixture "), ("", " ", "unavailable")):
            completed = subprocess.CompletedProcess([], code, out, err)
            with mock.patch("subprocess.run", return_value=completed):
                if code and err.strip():
                    with self.assertRaisesRegex(ProtectError, "Secret Service"):
                        SecretStore.lookup("https://console.example")
                else:
                    expected = "fixture" if not code and out.strip() else None
                    self.assertEqual(SecretStore.lookup("https://console.example"), expected)

    def test_runtime_frames_require_private_session_directory(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ProtectError, "XDG_RUNTIME_DIR"):
                runtime_frame_path("camera")
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory}, clear=True):
                path = runtime_frame_path("camera")
                write_snapshot(path, b"\xff\xd8data\xff\xd9")
                self.assertEqual(path.read_bytes(), b"\xff\xd8data\xff\xd9")
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)

    def test_one_shot_snapshot_completion(self) -> None:
        for success, interval in product((False, True), (0, 0.75, 1, 10, 11)):
            client = mock.Mock()
            frame = b"\xff\xd8data\xff\xd9"
            if success:
                client.snapshot.return_value = frame
            else:
                client.snapshot.side_effect = ProtectError("unavailable")
            with tempfile.TemporaryDirectory() as directory, \
                 mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory}, clear=True), \
                 mock.patch("time.sleep", side_effect=AssertionError("one-shot preview retried")), \
                 mock.patch("sys.stdout", new_callable=io.StringIO) as output:
                watch_snapshots(client, "camera", interval, once=True)
                result = json.loads(output.getvalue())
                if success:
                    path = pathlib.Path(result["path"].removeprefix("file://"))
                    self.assertEqual(path.read_bytes(), frame)
                else:
                    self.assertEqual(result, {"error": "unavailable"})
            client.snapshot.assert_called_once_with("camera")

    def test_player_options_and_descriptor_ownership(self) -> None:
        url = "rtsps://video.example/live?view"
        for decode, muted, config, installed in product(
            (False, True), (False, True), (None, pathlib.Path("/plugin/mpv-camera.conf")), (False, True)
        ):
            with mock.patch("os.pipe", return_value=(10, 11)), mock.patch("os.write") as write, \
                 mock.patch("os.close") as close, mock.patch("subprocess.Popen") as popen:
                options = dict(hardware_decoding=decode, muted=muted, input_config=config)
                if installed:
                    launch_mpv(url, **options)
                    write.assert_called_once_with(11, (url + "\n").encode())
                else:
                    popen.side_effect = FileNotFoundError()
                    with self.assertRaisesRegex(ProtectError, "mpv is unavailable"):
                        launch_mpv(url, **options)
                    write.assert_not_called()
            self.assertEqual(close.call_args_list, [mock.call(10), mock.call(11)])
            argv = popen.call_args.args[0]
            self.assertNotIn(url, " ".join(argv))
            self.assertEqual(popen.call_args.kwargs["stdin"], 10)
            self.assertIn("--ontop=no", argv)
            self.assertIn("--no-config", argv)
            self.assertIn("--wayland-app-id=io.github.luxore.unifi-protect-live", argv)
            expected = ["--hwdec=auto-safe" if decode else "--hwdec=no",
                        "--mute=yes" if muted else "--mute=no"]
            if config:
                expected.append(f"--input-conf={config}")
            self.assertCountEqual([v for v in argv if v.startswith(("--hwdec=", "--mute=", "--input-conf="))],
                                  expected)

    def test_settings_projection(self) -> None:
        for verify, ready, host in product((False, True), (None, False, True), ("Console.Example/", "192.0.2.42")):
            with mock.patch("subprocess.run") as run:
                if ready is None:
                    persist_settings(host, verify)
                else:
                    persist_settings(host, verify, setup_complete=ready)
            command = ["omarchy", "bar", "set", "io.github.luxore.unifi-protect"]
            self.assertEqual([c.args[0] for c in run.call_args_list], [
                command + ["instanceUrl", "https://" + host.lower().rstrip("/")],
                command + ["verifyTls", str(verify).lower()],
                command + ["setupComplete", "false" if ready is False else "true"],
            ])


if __name__ == "__main__":
    unittest.main()
