"""Standard-library unit tests for the hands workspace service."""

from __future__ import annotations

import json
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import workspace_server


class WorkspacePathTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name).resolve()
        patcher = mock.patch.object(workspace_server, "WORKSPACE", self.workspace)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_relative_paths_stay_inside_workspace(self):
        self.assertEqual(workspace_server.workspace_path(""), self.workspace)
        self.assertEqual(
            workspace_server.workspace_path("notes/hello.txt"),
            self.workspace / "notes" / "hello.txt",
        )
        self.assertIsInstance(workspace_server.workspace_path("a/b"), Path)

    def test_absolute_paths_are_rejected(self):
        with self.assertRaises(ValueError):
            workspace_server.workspace_path(str(self.workspace / "hello.txt"))
        with self.assertRaises(ValueError):
            workspace_server.workspace_path("/etc/passwd")

    def test_parent_traversal_is_rejected(self):
        for value in ("..", "../secret.txt", "notes/../../secret.txt"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                workspace_server.workspace_path(value)

    def test_symlink_escape_is_rejected(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        (self.workspace / "escape").symlink_to(outside.name, target_is_directory=True)
        with self.assertRaises(ValueError):
            workspace_server.workspace_path("escape/secret.txt")


class HandlerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name).resolve()
        patcher = mock.patch.object(workspace_server, "WORKSPACE", self.workspace)
        patcher.start()
        self.addCleanup(patcher.stop)
        log_patcher = mock.patch.object(workspace_server.Handler, "log_message")
        log_patcher.start()
        self.addCleanup(log_patcher.stop)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), workspace_server.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.base_url = "http://127.0.0.1:%d" % self.server.server_address[1]

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, method, path, body=None):
        request = urllib.request.Request(self.base_url + path, data=body, method=method)
        if body is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def post_json(self, path, payload):
        return self.request("POST", path, json.dumps(payload).encode())

    def read_url(self, name):
        return "/files/read?" + urllib.parse.urlencode({"path": name})

    def test_health(self):
        status, payload = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"status": "ok"})

    def test_unknown_routes_return_404(self):
        for method, path, body in (
            ("GET", "/nope", None),
            ("POST", "/files/read", b"{}"),
        ):
            with self.subTest(method=method, path=path):
                status, payload = self.request(method, path, body)
                self.assertEqual(status, 404)
                self.assertEqual(payload, {"error": "not found"})

    def test_write_then_read_roundtrip(self):
        status, payload = self.post_json(
            "/files/write", {"path": "notes/hello.txt", "content": "hello world"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["path"], "notes/hello.txt")
        self.assertEqual(payload["content"], "hello world")
        self.assertEqual(payload["hostname"], socket.gethostname())
        self.assertEqual(
            (self.workspace / "notes" / "hello.txt").read_text(), "hello world"
        )

        status, payload = self.request("GET", self.read_url("notes/hello.txt"))
        self.assertEqual(status, 200)
        self.assertEqual(
            payload,
            {
                "path": "notes/hello.txt",
                "exists": True,
                "content": "hello world",
                "hostname": socket.gethostname(),
            },
        )

    def test_read_missing_file(self):
        status, payload = self.request("GET", self.read_url("missing.txt"))
        self.assertEqual(status, 200)
        self.assertEqual(payload["path"], "missing.txt")
        self.assertIs(payload["exists"], False)
        self.assertIsNone(payload["content"])
        self.assertEqual(payload["hostname"], socket.gethostname())

    def test_read_without_path_query(self):
        status, payload = self.request("GET", "/files/read")
        self.assertEqual(status, 200)
        self.assertEqual(payload["path"], "")
        self.assertIs(payload["exists"], False)

    def test_read_rejects_traversal(self):
        status, payload = self.request("GET", self.read_url("../secret.txt"))
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "path must be relative to the workspace")

    def test_write_rejects_traversal(self):
        status, payload = self.post_json(
            "/files/write", {"path": "../secret.txt", "content": "nope"}
        )
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "path must be relative to the workspace")

    def test_write_rejects_missing_key(self):
        status, payload = self.post_json("/files/write", {"content": "orphan"})
        self.assertEqual(status, 400)
        self.assertIn("error", payload)

    def test_write_rejects_invalid_json(self):
        status, payload = self.request("POST", "/files/write", b"{not json")
        self.assertEqual(status, 400)
        self.assertIn("error", payload)


if __name__ == "__main__":
    unittest.main()
