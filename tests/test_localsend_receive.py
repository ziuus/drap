"""Offline inbound LocalSend API fixtures: no sockets, desktop or real files."""
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
from types import ModuleType, SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


class LocalSendReceiveTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        # The module historically probes a route and creates ~/Downloads on
        # import. Deny socket creation and redirect HOME before loading it.
        spec = importlib.util.spec_from_file_location("localsend_fixture", ROOT / "localsend_service.py")
        self.service = importlib.util.module_from_spec(spec)
        requests_stub = ModuleType("requests")
        def deny_http(*args, **kwargs):
            raise AssertionError("External HTTP forbidden by receive fixture")
        requests_stub.post = deny_http
        with patch.dict(os.environ, {"HOME": str(self.root)}), patch.object(socket, "socket", side_effect=OSError("offline fixture")), patch.dict(sys.modules, {"requests": requests_stub}):
            spec.loader.exec_module(self.service)
        self.downloads = self.root / "Downloads"
        self.service.DOWNLOADS_DIR = self.downloads
        for name in ("trigger_overlay_bloom", "trigger_overlay_drop"):
            stub = patch.object(self.service, name)
            stub.start()
            self.addCleanup(stub.stop)
        for name in ("Popen", "run"):
            stub = patch.object(self.service.subprocess, name)
            stub.start()
            self.addCleanup(stub.stop)
        self.service.admission_policy = self.service.load_admission_policy({
            "DRAP_LOCALSEND_ENABLE": "1", "DRAP_LOCALSEND_BIND": "192.168.50.10",
            "DRAP_LOCALSEND_PEERS": "192.168.50.20",
        })
        self.client = TestClient(self.service.localsend_app, client=("192.168.50.20", 50000))

    def prepare(self, entries):
        files = {fid: {"fileName": name, "size": size, "fileType": "application/octet-stream"}
                 for fid, name, size in entries}
        return self.client.post("/api/localsend/v2/prepare-upload", content=json.dumps({"files": files, "info": {"alias": "Fixture"}}), headers={"Content-Type": "application/json"})

    def upload(self, session, fid, content):
        return self.client.post("/api/localsend/v2/upload", params={
            "sessionId": session["sessionId"], "fileId": fid, "token": session["files"][fid]
        }, content=content)

    def test_reject_path_components_before_issuing_token(self):
        response = self.prepare([("fixture", "../outside-fixture.bin", 3)])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.service.active_sessions, {})
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_same_name_prepared_twice_never_overwrites(self):
        response = self.prepare([("a", "fixture.bin", 3), ("b", "fixture.bin", 3)])
        self.assertEqual(response.status_code, 200)
        session = response.json()
        self.assertEqual(self.upload(session, "a", b"one").status_code, 200)
        self.assertEqual(self.upload(session, "b", b"two").status_code, 200)
        contents = sorted(p.read_bytes() for p in self.downloads.iterdir())
        self.assertEqual(contents, [b"one", b"two"])

    def test_declared_size_mismatch_is_not_published(self):
        session = self.prepare([("fixture", "fixture.bin", 3)]).json()
        response = self.upload(session, "fixture", b"too-long")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_malformed_batch_never_issues_any_tokens(self):
        invalid_names = ("", ".", "..", "/outside-fixture.bin", "nested/name.bin",
                         "nested\\name.bin", "C:fixture.bin", "name\n.bin", "name\x00.bin",
                         "x" * 256, "\ud800")
        for name in invalid_names:
            with self.subTest(name=repr(name)):
                response = self.prepare([("good", "good.bin", 1), ("bad", name, 1)])
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.service.active_sessions, {})
        for size in (-1, "3", True, 3.5, None):
            self.assertEqual(self.prepare([("bad", "fixture.bin", size)]).status_code, 400)
        self.assertEqual(self.client.post("/api/localsend/v2/prepare-upload", json={"files": []}).status_code, 400)
        self.assertEqual(self.client.post("/api/localsend/v2/prepare-upload", content=b"not JSON").status_code, 400)
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_existing_file_and_symlink_are_not_replaced(self):
        existing = self.downloads / "fixture.bin"
        existing.write_bytes(b"old")
        target = self.root / "outside-fixture.bin"
        target.write_bytes(b"untouched")
        link = self.downloads / "fixture (1).bin"
        link.symlink_to(target)
        session = self.prepare([("new", "fixture.bin", 3)]).json()
        self.assertEqual(self.upload(session, "new", b"new").status_code, 200)
        self.assertEqual(existing.read_bytes(), b"old")
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_bytes(), b"untouched")
        self.assertEqual((self.downloads / "fixture (2).bin").read_bytes(), b"new")
        self.assertEqual(sorted(p.name for p in self.downloads.iterdir()),
                         ["fixture (1).bin", "fixture (2).bin", "fixture.bin"])

    def test_short_transfer_can_retry_but_successful_token_cannot_replay(self):
        session = self.prepare([("fixture", "fixture.bin", 3)]).json()
        self.assertEqual(self.upload(session, "fixture", b"ab").status_code, 400)
        self.assertEqual(list(self.downloads.iterdir()), [])
        self.assertEqual(self.upload(session, "fixture", b"abc").status_code, 200)
        self.assertEqual(self.upload(session, "fixture", b"xyz").status_code, 403)
        self.assertEqual((self.downloads / "fixture.bin").read_bytes(), b"abc")
        self.assertEqual(len(list(self.downloads.iterdir())), 1)
        self.assertEqual(self.service.active_sessions, {})

    def test_zero_byte_and_wrong_or_cancelled_token(self):
        session = self.prepare([("empty", "empty.bin", 0)]).json()
        wrong = {**session, "files": {"empty": "fixture-wrong-token"}}
        self.assertEqual(self.upload(wrong, "empty", b"").status_code, 403)
        self.assertEqual(self.upload(session, "empty", b"").status_code, 200)
        self.assertEqual((self.downloads / "empty.bin").read_bytes(), b"")
        cancelled = self.prepare([("cancel", "cancel.bin", 1)]).json()
        self.assertEqual(self.client.post("/api/localsend/v2/cancel", params={"sessionId": cancelled["sessionId"]}).status_code, 200)
        self.assertEqual(self.upload(cancelled, "cancel", b"x").status_code, 403)
        self.assertEqual(sorted(p.name for p in self.downloads.iterdir()), ["empty.bin"])

    def test_concurrent_same_name_sessions_publish_distinct_bytes(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        sessions = [self.prepare([("file", "parallel.bin", 3)]).json() for _ in range(2)]
        barrier = Barrier(2)
        def write(args):
            session, content = args
            barrier.wait(timeout=5)
            return self.upload(session, "file", content).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(write, zip(sessions, (b"one", b"two"))))
        self.assertEqual(statuses, [200, 200])
        self.assertEqual(sorted(p.read_bytes() for p in self.downloads.iterdir()), [b"one", b"two"])

    def test_concurrent_same_token_only_publishes_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        session = self.prepare([("file", "single.bin", 3)]).json()
        barrier = Barrier(2)
        def write(content):
            barrier.wait(timeout=5)
            return self.upload(session, "file", content).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(write, (b"one", b"two")))
        self.assertEqual(statuses.count(200), 1)
        self.assertTrue(403 in statuses or 409 in statuses)
        self.assertEqual(len(list(self.downloads.iterdir())), 1)

    def test_cancel_during_stream_never_publishes_partial_fixture(self):
        import asyncio
        from fastapi import HTTPException
        session = self.prepare([("file", "in-flight.bin", 3)]).json()
        service = self.service

        class SyntheticStream:
            client = SimpleNamespace(host="192.168.50.20")
            async def stream(self):
                yield b"a"
                await service.localsend_cancel(self, session["sessionId"])
                yield b"bc"

        async def run():
            with self.assertRaises(HTTPException) as caught:
                await service.localsend_upload(SyntheticStream(), session["sessionId"], "file", session["files"]["file"])
            self.assertEqual(caught.exception.status_code, 409)

        asyncio.run(run())
        self.assertEqual(list(self.downloads.iterdir()), [])
        self.assertEqual(service.active_sessions, {})
