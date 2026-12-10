#!/usr/bin/env python3
"""Standard-library unit tests for the Hands workspace service."""

from __future__ import annotations

import json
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
    """The workspace_path guard keeps every resolved path inside WORKSPACE."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        patcher = mock.patch.object(workspace_server, "WORKSPACE", self.workspace)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_relative_nested_path_stays_in_workspace(self) -> None:
        target = workspace_server.workspace_path("notes/todo.txt")
        self.assertEqual(target, self.workspace / "notes" / "todo.txt")
        self.assertIn(self.workspace, target.parents)

    def test_empty_and_dot_paths_resolve_to_workspace_root(self) -> None:
        self.assertEqual(workspace_server.workspace_path(""), self.workspace)
        self.assertEqual(workspace_server.workspace_path("."), self.workspace)

    def test_absolute_path_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "path must be relative to the workspace"):
            workspace_server.workspace_path(str(self.workspace / "inside.txt"))

    def test_parent_traversal_is_rejected(self) -> None:
        for value in ("../secret.txt", "notes/../../secret.txt", ".."):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "path must be relative to the workspace"):
                    workspace_server.workspace_path(value)

    def test_symlink_escape_is_rejected(self) -> None:
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        (self.workspace / "escape").symlink_to(outside.name, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "path escapes the workspace"):
            workspace_server.workspace_path("escape/secret.txt")


class HandlerTests(unittest.TestCase):
    """Exercise Handler over a real loopback HTTP server using only the stdlib."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        patcher = mock.patch.object(workspace_server, "WORKSPACE", self.workspace)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Keep unittest output free of per-request access logs.
        logs = mock.patch.object(workspace_server.Handler, "log_message", lambda *a, **k: None)
        logs.start()
        self.addCleanup(logs.stop)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), workspace_server.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def _stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, method: str, path: str, payload=None, raw=None):
        body = None
        if raw is not None:
            body = raw.encode() if isinstance(raw, str) else raw
        elif payload is not None:
            body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(self.base_url + path, data=body, method=method)
        if body is not None:
            request.add_header("Content-Length", str(len(body)))
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def read_url(self, name: str) -> str:
        return "/files/read?" + urllib.parse.urlencode({"path": name})

    def test_health_endpoint(self) -> None:
        status, payload = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"status": "ok"})

    def test_unknown_routes_return_404(self) -> None:
        for method, path in (("GET", "/nope"), ("POST", "/nope")):
            with self.subTest(method=method):
                status, payload = self.request(method, path, payload={} if method == "POST" else None)
                self.assertEqual(status, 404)
                self.assertEqual(payload, {"error": "not found"})

    def test_write_then_read_round_trip(self) -> None:
        content = "hello workspace 世界"
        status, payload = self.request("POST", "/files/write", {"path": "notes/hello.txt", "content": content})
        self.assertEqual(status, 200)
        self.assertEqual(payload["path"], "notes/hello.txt")
        self.assertEqual(payload["content"], content)
        self.assertIsInstance(payload["hostname"], str)
        self.assertEqual((self.workspace / "notes" / "hello.txt").read_text(), content)

        status, payload = self.request("GET", self.read_url("notes/hello.txt"))
        self.assertEqual(status, 200)
        self.assertEqual(payload["path"], "notes/hello.txt")
        self.assertTrue(payload["exists"])
        self.assertEqual(payload["content"], content)
        self.assertIsInstance(payload["hostname"], str)

    def test_read_missing_file(self) -> None:
        status, payload = self.request("GET", self.read_url("missing.txt"))
        self.assertEqual(status, 200)
        self.assertEqual(payload["path"], "missing.txt")
        self.assertFalse(payload["exists"])
        self.assertIsNone(payload["content"])

    def test_read_rejects_parent_traversal(self) -> None:
        status, payload = self.request("GET", self.read_url("../secret.txt"))
        self.assertEqual(status, 400)
        self.assertEqual(payload, {"error": "path must be relative to the workspace"})

    def test_write_rejects_parent_traversal(self) -> None:
        status, payload = self.request("POST", "/files/write", {"path": "../escape.txt", "content": "nope"})
        self.assertEqual(status, 400)
        self.assertIn("path must be relative to the workspace", payload["error"])
        self.assertFalse(Path(self.workspace).parent.joinpath("escape.txt").exists())

    def test_write_requires_path_and_content(self) -> None:
        for payload in ({"path": "only-path.txt"}, {"content": "only-content"}):
            with self.subTest(payload=payload):
                status, body = self.request("POST", "/files/write", payload)
                self.assertEqual(status, 400)
                self.assertIn("error", body)

    def test_write_rejects_malformed_json(self) -> None:
        status, payload = self.request("POST", "/files/write", raw="{not json")
        self.assertEqual(status, 400)
        self.assertIn("error", payload)


if __name__ == "__main__":
    unittest.main()
