"""Standard-library unit tests for the Hands workspace service."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import workspace_server
from workspace_server import Handler, workspace_path


class WorkspacePathTests(unittest.TestCase):
    """The path helper must confine every request to the workspace root."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        patcher = patch.object(workspace_server, "WORKSPACE", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_relative_path_stays_inside_workspace(self) -> None:
        self.assertEqual(
            workspace_path("nested/file.txt"), self.root / "nested" / "file.txt"
        )

    def test_empty_path_resolves_to_workspace_root(self) -> None:
        self.assertEqual(workspace_path(""), self.root)
        self.assertEqual(workspace_path("."), self.root)

    def test_absolute_path_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "path must be relative"):
            workspace_path(str(self.root / "file.txt"))

    def test_parent_traversal_is_rejected(self) -> None:
        for value in ("../outside.txt", "nested/../../outside.txt", "/tmp/outside.txt"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                workspace_path(value)

    def test_symlink_escape_is_rejected(self) -> None:
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        os.symlink(outside.name, self.root / "link")
        with self.assertRaisesRegex(ValueError, "path escapes the workspace"):
            workspace_path("link/outside.txt")


class HandlerTests(unittest.TestCase):
    """Exercise the real HTTP handler on a loopback server with stdlib only."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name).resolve()
        cls.patcher = patch.object(workspace_server, "WORKSPACE", cls.root)
        cls.patcher.start()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.patcher.stop()
        cls.tmp.cleanup()

    def request(self, method: str, path: str, data: bytes | None = None):
        request = Request(self.base + path, data=data, method=method)
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except HTTPError as error:
            return error.code, json.loads(error.read())

    def post(self, payload: object, path: str = "/files/write"):
        return self.request("POST", path, json.dumps(payload).encode())

    def test_health_endpoint(self) -> None:
        status, body = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": "ok"})

    def test_unknown_routes_return_404(self) -> None:
        status, body = self.request("GET", "/unknown")
        self.assertEqual((status, body), (404, {"error": "not found"}))
        status, body = self.post({"path": "x", "content": "y"}, path="/unknown")
        self.assertEqual((status, body), (404, {"error": "not found"}))

    def test_read_missing_file(self) -> None:
        status, body = self.request("GET", "/files/read?" + urlencode({"path": "missing.txt"}))
        self.assertEqual(status, 200)
        self.assertEqual(body["path"], "missing.txt")
        self.assertFalse(body["exists"])
        self.assertIsNone(body["content"])
        self.assertEqual(body["hostname"], socket.gethostname())

    def test_write_then_read(self) -> None:
        status, body = self.post({"path": "nested/note.txt", "content": "hello hands"})
        self.assertEqual(status, 200)
        self.assertEqual(body["path"], "nested/note.txt")
        self.assertEqual(body["content"], "hello hands")
        self.assertEqual(body["hostname"], socket.gethostname())
        self.assertEqual((self.root / "nested" / "note.txt").read_text(), "hello hands")

        status, body = self.request(
            "GET", "/files/read?" + urlencode({"path": "nested/note.txt"})
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["exists"])
        self.assertEqual(body["content"], "hello hands")

    def test_traversal_is_rejected_over_http(self) -> None:
        status, body = self.request(
            "GET", "/files/read?" + urlencode({"path": "../secret.txt"})
        )
        self.assertEqual(status, 400)
        self.assertIn("path must be relative", body["error"])
        status, body = self.post({"path": "../secret.txt", "content": "nope"})
        self.assertEqual(status, 400)
        self.assertIn("path must be relative", body["error"])

    def test_invalid_post_payload_returns_400(self) -> None:
        status, body = self.post({"content": "missing path key"})
        self.assertEqual(status, 400)
        self.assertIn("error", body)
        status, body = self.request("POST", "/files/write", b"{not json")
        self.assertEqual(status, 400)
        self.assertIn("error", body)


if __name__ == "__main__":
    unittest.main()
