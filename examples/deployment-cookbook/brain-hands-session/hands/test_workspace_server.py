"""Standard-library unit tests for the Hands workspace service."""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))
import workspace_server  # noqa: E402


class WorkspacePathTests(unittest.TestCase):
    """workspace_path keeps every resolved path inside the workspace root."""

    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.workspace = Path(workspace.name).resolve()
        patcher = mock.patch.object(workspace_server, "WORKSPACE", self.workspace)
        patcher.start()
        self.addCleanup(patcher.stop)
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        self.outside = Path(outside.name).resolve()

    def test_relative_paths_resolve_inside_workspace(self):
        self.assertEqual(
            workspace_server.workspace_path("notes.txt"),
            self.workspace / "notes.txt",
        )
        self.assertEqual(
            workspace_server.workspace_path("sub/notes.txt"),
            self.workspace / "sub" / "notes.txt",
        )

    def test_empty_path_is_workspace_root(self):
        self.assertEqual(workspace_server.workspace_path(""), self.workspace)

    def test_absolute_path_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "path must be relative"):
            workspace_server.workspace_path(str(self.workspace / "notes.txt"))

    def test_parent_traversal_is_rejected(self):
        for value in ("../secret.txt", "sub/../../secret.txt"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "path must be relative"):
                    workspace_server.workspace_path(value)

    def test_symlink_escape_is_rejected(self):
        (self.workspace / "link").symlink_to(self.outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "path escapes the workspace"):
            workspace_server.workspace_path("link/secret.txt")


class HandlerTests(unittest.TestCase):
    """Exercise the HTTP handler over a real loopback server."""

    @classmethod
    def setUpClass(cls):
        workspace = tempfile.TemporaryDirectory()
        cls.workspace = Path(workspace.name).resolve()
        cls.addClassCleanup(workspace.cleanup)
        patcher = mock.patch.object(workspace_server, "WORKSPACE", cls.workspace)
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        logs = mock.patch.object(workspace_server.Handler, "log_message")
        logs.start()
        cls.addClassCleanup(logs.stop)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), workspace_server.Handler)
        cls.base_url = "http://127.0.0.1:%d" % cls.server.server_address[1]
        cls.thread = threading.Thread(
            target=cls.server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        cls.thread.start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.thread.join, 5)
        cls.addClassCleanup(cls.server.shutdown)

    def request(self, method, path, payload=None, body=None):
        if body is None and payload is not None:
            body = json.dumps(payload).encode()
        request = urllib.request.Request(self.base_url + path, data=body, method=method)
        if body is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def test_get_health(self):
        self.assertEqual(self.request("GET", "/health"), (200, {"status": "ok"}))

    def test_unknown_routes_return_404(self):
        for method, path in (("GET", "/missing"), ("POST", "/files/read")):
            with self.subTest(method=method, path=path):
                self.assertEqual(
                    self.request(method, path), (404, {"error": "not found"})
                )

    def test_write_then_read_round_trip(self):
        status, payload = self.request(
            "POST", "/files/write", {"path": "sub/notes.txt", "content": "hello hands"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            payload,
            {
                "path": "sub/notes.txt",
                "content": "hello hands",
                "hostname": socket.gethostname(),
            },
        )
        self.assertEqual((self.workspace / "sub" / "notes.txt").read_text(), "hello hands")
        status, payload = self.request(
            "GET", "/files/read?" + urlencode({"path": "sub/notes.txt"})
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            payload,
            {
                "path": "sub/notes.txt",
                "exists": True,
                "content": "hello hands",
                "hostname": socket.gethostname(),
            },
        )

    def test_read_missing_file(self):
        status, payload = self.request(
            "GET", "/files/read?" + urlencode({"path": "absent.txt"})
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            payload,
            {
                "path": "absent.txt",
                "exists": False,
                "content": None,
                "hostname": socket.gethostname(),
            },
        )

    def test_read_rejects_traversal(self):
        status, payload = self.request(
            "GET", "/files/read?" + urlencode({"path": "../secret.txt"})
        )
        self.assertEqual(status, 400)
        self.assertIn("path must be relative", payload["error"])

    def test_write_rejects_absolute_path(self):
        absolute = str(self.workspace / "escape.txt")
        status, payload = self.request(
            "POST", "/files/write", {"path": absolute, "content": "nope"}
        )
        self.assertEqual(status, 400)
        self.assertIn("path must be relative", payload["error"])
        self.assertFalse(Path(absolute).exists())

    def test_write_rejects_invalid_payloads(self):
        status, payload = self.request(
            "POST", "/files/write", {"content": "no path"}
        )
        self.assertEqual(status, 400)
        self.assertIn("path", payload["error"])
        status, payload = self.request("POST", "/files/write", body=b"{not json")
        self.assertEqual(status, 400)
        self.assertTrue(payload["error"])


if __name__ == "__main__":
    unittest.main()
