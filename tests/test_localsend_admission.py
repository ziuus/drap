"""Default-off LocalSend admission tests. No daemon/discovery/socket use."""
import importlib.util
import os
from pathlib import Path
import socket
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


class LocalSendAdmissionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        spec = importlib.util.spec_from_file_location("localsend_admission_fixture", ROOT / "localsend_service.py")
        self.service = importlib.util.module_from_spec(spec)
        requests_stub = ModuleType("requests")
        def deny_http(*args, **kwargs):
            raise AssertionError("External HTTP forbidden")
        requests_stub.post = deny_http
        with patch.dict(os.environ, {"HOME": str(self.root)}), patch.object(socket, "socket", side_effect=OSError("offline fixture")) as socket_mock, patch.dict(sys.modules, {"requests": requests_stub}):
            spec.loader.exec_module(self.service)
            self.import_socket_calls = socket_mock.call_count
        for name in ("trigger_overlay_bloom", "trigger_overlay_drop"):
            stub = patch.object(self.service, name)
            stub.start()
            self.addCleanup(stub.stop)
        self.client = TestClient(self.service.localsend_app, client=("192.168.50.20", 50000))
        self.metadata = {"info": {"alias": "Fixture"}, "files": {
            "file": {"fileName": "fixture.bin", "size": 3, "fileType": "application/octet-stream"}
        }}

    def test_default_import_and_start_never_open_listener_or_discovery(self):
        self.assertEqual(self.import_socket_calls, 0)
        with patch.object(self.service, "LocalSendDiscovery") as discovery, patch.object(self.service.uvicorn, "Config") as config, patch.object(self.service.uvicorn, "Server") as server, patch.object(self.service.threading, "Thread") as thread:
            with patch.dict(os.environ, {}, clear=True):
                self.service.start_localsend_service()
            discovery.assert_not_called()
            config.assert_not_called()
            server.assert_not_called()
            thread.assert_not_called()

    def test_default_disabled_receiver_never_issues_token(self):
        response = self.client.post("/api/localsend/v2/prepare-upload", json=self.metadata)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.service.active_sessions, {})

    @staticmethod
    def config(**updates):
        return {"DRAP_LOCALSEND_ENABLE": "1", "DRAP_LOCALSEND_BIND": "192.168.50.10",
                "DRAP_LOCALSEND_PEERS": "192.168.50.20,192.168.50.21", **updates}

    def test_invalid_configuration_never_constructs_listener(self):
        invalid = [
            {"DRAP_LOCALSEND_ENABLE": "yes"},
            self.config(DRAP_LOCALSEND_BIND=""),
            self.config(DRAP_LOCALSEND_BIND="0.0.0.0"),
            self.config(DRAP_LOCALSEND_BIND="203.0.113.5"),
            self.config(DRAP_LOCALSEND_BIND="invalid"),
            self.config(DRAP_LOCALSEND_PEERS=""),
            self.config(DRAP_LOCALSEND_PEERS="192.168.50.20,"),
            self.config(DRAP_LOCALSEND_PEERS="198.51.100.9"),
            self.config(DRAP_LOCALSEND_DISCOVERY="yes"),
            self.config(DRAP_LOCALSEND_BIND="127.0.0.1"),
            self.config(DRAP_LOCALSEND_BIND="127.0.0.1", DRAP_LOCALSEND_PEERS="127.0.0.1", DRAP_LOCALSEND_DISCOVERY="1"),
        ]
        for config in invalid:
            with self.subTest(config=config), patch.object(self.service.uvicorn, "Config") as uvconfig, patch.object(self.service, "LocalSendDiscovery") as discovery:
                with self.assertRaises(ValueError):
                    self.service.configure_localsend_service(config)
                uvconfig.assert_not_called()
                discovery.assert_not_called()
                self.assertFalse(self.service.admission_policy.enabled)

    def test_enabled_listener_requires_private_bind_and_ignores_forwarding_headers(self):
        with patch.dict(os.environ, self.config(), clear=True), patch.object(self.service.uvicorn, "Config") as uvconfig, patch.object(self.service.uvicorn, "Server") as server, patch.object(self.service, "LocalSendDiscovery") as discovery, patch.object(self.service.threading, "Thread") as thread:
            result = self.service.start_localsend_service()
            self.assertEqual(result, (None, server.return_value))
            self.assertEqual(uvconfig.call_args.kwargs["host"], "192.168.50.10")
            self.assertFalse(uvconfig.call_args.kwargs["proxy_headers"])
            discovery.assert_not_called()
            thread.return_value.start.assert_called_once()
            self.assertEqual(self.service.admission_policy.peers, frozenset({"192.168.50.20", "192.168.50.21"}))
        unknown = TestClient(self.service.localsend_app, client=("192.168.50.30", 50000))
        spoof = {"x-forwarded-for": "192.168.50.20", "forwarded": "for=192.168.50.20"}
        self.assertEqual(unknown.post("/api/localsend/v2/prepare-upload", json=self.metadata, headers=spoof).status_code, 403)
        self.assertEqual(unknown.get("/api/localsend/v2/info", headers=spoof).status_code, 403)
        self.assertEqual(unknown.post("/api/localsend/v2/register", json={}, headers=spoof).status_code, 403)
        self.assertEqual(self.service.active_sessions, {})
        self.assertEqual(self.service.discovered_peers, {})
        self.assertEqual(self.client.get("/api/localsend/v2/info").status_code, 200)
        self.assertEqual(self.client.post("/api/localsend/v2/register", json={"alias": "Fixture"}).status_code, 200)
        self.assertIn("192.168.50.20", self.service.discovered_peers)

    def test_discovery_requires_additional_explicit_opt_in(self):
        with patch.dict(os.environ, self.config(DRAP_LOCALSEND_DISCOVERY="1"), clear=True), patch.object(self.service.uvicorn, "Config"), patch.object(self.service.uvicorn, "Server"), patch.object(self.service, "LocalSendDiscovery") as discovery, patch.object(self.service.threading, "Thread"):
            result = self.service.start_localsend_service()
            self.assertIs(result[0], discovery.return_value)
            discovery.return_value.start.assert_called_once()
        self.service.admission_policy = self.service.DISABLED_ADMISSION
        with patch.object(self.service.threading, "Thread") as thread:
            with self.assertRaises(RuntimeError):
                self.service.LocalSendDiscovery().start()
            thread.assert_not_called()

    def test_session_cannot_be_used_by_another_admitted_peer(self):
        self.service.admission_policy = self.service.load_admission_policy(self.config())
        first = self.client.post("/api/localsend/v2/prepare-upload", json=self.metadata)
        self.assertEqual(first.status_code, 200)
        session = first.json()
        params = {"sessionId": session["sessionId"], "fileId": "file", "token": session["files"]["file"]}
        other = TestClient(self.service.localsend_app, client=("192.168.50.21", 50000))
        with patch.object(self.service.subprocess, "Popen"), patch.object(self.service.subprocess, "run"):
            self.assertEqual(other.post("/api/localsend/v2/upload", params=params, content=b"abc").status_code, 403)
            self.assertEqual(other.post("/api/localsend/v2/cancel", params={"sessionId": session["sessionId"]}).status_code, 403)
            self.assertEqual(list(self.service.DOWNLOADS_DIR.iterdir()), [])
            self.assertEqual(self.client.post("/api/localsend/v2/upload", params=params, content=b"abc").status_code, 200)
        self.assertEqual((self.service.DOWNLOADS_DIR / "fixture.bin").read_bytes(), b"abc")
