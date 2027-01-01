#!/usr/bin/env python3
"""
LocalSend v2 Protocol Integration for Drooop
Provides native interoperability with the official LocalSend app (iOS, Android, Windows, macOS, Linux).
Listens on UDP 53317 (multicast 224.0.0.167) and serves HTTP on 53317.
"""

import os
import sys
import json
import uuid
import time
import socket
import struct
import shutil
import asyncio
import ipaddress
import threading
import subprocess
import tempfile
from pathlib import Path, PureWindowsPath
from typing import Dict, Any, Optional, Mapping, NamedTuple, FrozenSet

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
import uvicorn
import requests

DOWNLOADS_DIR = Path(os.path.expanduser("~/Downloads"))
DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)

LOCALSEND_PORT = 53317
MULTICAST_GROUP = "224.0.0.167"
DEVICE_ALIAS = "Drooop (Hyprland)"
FINGERPRINT = f"drooop-{uuid.uuid4().hex[:12]}"

localsend_app = FastAPI(title="Drooop LocalSend v2 Bridge")
localsend_app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Active upload sessions: sessionId -> { files: { fileId: { token, fileName, size, path } } }
active_sessions: Dict[str, Any] = {}
sessions_lock = threading.Lock()
# Discovered LocalSend peers on LAN: ip -> peer_dict
discovered_peers: Dict[str, Any] = {}
ws_notify_callback = None

class AdmissionPolicy(NamedTuple):
    enabled: bool
    bind_ip: Optional[str]
    peers: FrozenSet[str]
    discovery: bool


DISABLED_ADMISSION = AdmissionPolicy(False, None, frozenset(), False)
admission_policy = DISABLED_ADMISSION
LOCAL_IP = "127.0.0.1"
PRIVATE_NETWORKS = tuple(ipaddress.IPv4Network(cidr) for cidr in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
))


def private_ipv4(value: str) -> str:
    try:
        address = ipaddress.IPv4Address(value.strip())
    except (ValueError, AttributeError):
        raise ValueError("LocalSend requires explicit private IPv4 addresses") from None
    if not any(address in network for network in PRIVATE_NETWORKS):
        raise ValueError("LocalSend requires explicit private IPv4 addresses")
    return str(address)


def load_admission_policy(environ: Mapping[str, str]) -> AdmissionPolicy:
    enabled = environ.get("DRAP_LOCALSEND_ENABLE", "0")
    if enabled not in ("0", "1"):
        raise ValueError("DRAP_LOCALSEND_ENABLE must be 0 or 1")
    if enabled == "0":
        return DISABLED_ADMISSION
    bind_ip = private_ipv4(environ.get("DRAP_LOCALSEND_BIND", ""))
    raw_peers = environ.get("DRAP_LOCALSEND_PEERS", "")
    if not raw_peers:
        raise ValueError("LocalSend requires an explicit peer allowlist")
    peers = frozenset(private_ipv4(value) for value in raw_peers.split(","))
    discovery = environ.get("DRAP_LOCALSEND_DISCOVERY", "0")
    if discovery not in ("0", "1"):
        raise ValueError("DRAP_LOCALSEND_DISCOVERY must be 0 or 1")
    if ipaddress.IPv4Address(bind_ip).is_loopback:
        if discovery == "1" or any(not ipaddress.IPv4Address(peer).is_loopback for peer in peers):
            raise ValueError("Loopback LocalSend bind requires loopback peers and no discovery")
    return AdmissionPolicy(True, bind_ip, peers, discovery == "1")


def admitted_peer(request: Request) -> str:
    # Trust only the actual ASGI peer. The listener explicitly disables proxy
    # header processing; do not read X-Forwarded-For or sender metadata.
    if not admission_policy.enabled or request.client is None:
        raise HTTPException(status_code=403, detail="LocalSend admission required")
    try:
        peer = str(ipaddress.IPv4Address(request.client.host))
    except ValueError:
        raise HTTPException(status_code=403, detail="LocalSend admission required") from None
    if peer not in admission_policy.peers:
        raise HTTPException(status_code=403, detail="LocalSend admission required")
    return peer


def get_device_info():
    return {
        "alias": DEVICE_ALIAS,
        "version": "2.0",
        "deviceModel": "Linux (Arch / Hyprland)",
        "deviceType": "desktop",
        "fingerprint": FINGERPRINT,
        "port": LOCALSEND_PORT,
        "protocol": "http",
        "download": True,
        "announcement": True,
        "announce": True
    }

# 1. LocalSend Protocol v2 Endpoints
@localsend_app.get("/api/localsend/v2/info")
async def localsend_info(request: Request):
    admitted_peer(request)
    return get_device_info()

@localsend_app.post("/api/localsend/v2/register")
async def localsend_register(request: Request):
    client_ip = admitted_peer(request)
    try:
        data = await request.json()
        discovered_peers[client_ip] = {
            "alias": data.get("alias", "Unknown Device"),
            "deviceModel": data.get("deviceModel", ""),
            "deviceType": data.get("deviceType", "mobile"),
            "ip": client_ip,
            "port": data.get("port", LOCALSEND_PORT),
            "protocol": data.get("protocol", "http"),
            "last_seen": time.time()
        }
    except Exception:
        pass
    return get_device_info()

def receive_filename(value: Any) -> str:
    """Accept a single file name, never a sender-supplied path."""
    if not isinstance(value, str) or not value or value in (".", ".."):
        raise HTTPException(status_code=400, detail="Invalid file name")
    if "/" in value or "\\" in value or PureWindowsPath(value).drive or any(ord(ch) < 32 or ord(ch) == 127 or 0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        raise HTTPException(status_code=400, detail="Invalid file name")
    try:
        if len(os.fsencode(value)) > 255:
            raise HTTPException(status_code=400, detail="Invalid file name")
    except UnicodeError:
        raise HTTPException(status_code=400, detail="Invalid file name") from None
    return value


def publish_received_file(temp_path: Path, filename: str) -> Path:
    """Publish a complete file atomically without replacing any existing entry."""
    name = Path(filename)
    for counter in range(10001):
        candidate = name.name if counter == 0 else f"{name.stem} ({counter}){name.suffix}"
        dest = DOWNLOADS_DIR / candidate
        try:
            # Both paths are in the configured Downloads directory. The
            # exclusive link either succeeds or leaves existing files and
            # symlinks unchanged, including simultaneous same-name uploads.
            os.link(temp_path, dest)
            return dest
        except FileExistsError:
            continue
    raise HTTPException(status_code=409, detail="No available destination file name")


@localsend_app.post("/api/localsend/v2/prepare-upload")
async def localsend_prepare_upload(request: Request):
    """LocalSend sender sends file metadata before streaming."""
    peer = admitted_peer(request)
    try:
        data = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid upload metadata") from None
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict) or not data["files"]:
        raise HTTPException(status_code=400, detail="Invalid upload metadata")
    files_meta = data["files"]
    sender_info = data.get("info", {})
    sender_alias = sender_info.get("alias", "LocalSend Peer") if isinstance(sender_info, dict) else "LocalSend Peer"
    if not isinstance(sender_alias, str):
        sender_alias = "LocalSend Peer"

    session_id = str(uuid.uuid4())
    session_files = {}
    response_files = {}

    # Validate the complete batch before issuing any upload tokens.
    for file_id, file_info in files_meta.items():
        if not isinstance(file_id, str) or not file_id or not isinstance(file_info, dict):
            raise HTTPException(status_code=400, detail="Invalid upload metadata")
        file_name = receive_filename(file_info.get("fileName"))
        file_size = file_info.get("size")
        file_type = file_info.get("fileType", "application/octet-stream")
        if type(file_size) is not int or file_size < 0 or not isinstance(file_type, str):
            raise HTTPException(status_code=400, detail="Invalid upload metadata")
        file_token = str(uuid.uuid4())
        session_files[file_id] = {
            "token": file_token,
            "fileName": file_name,
            "size": file_size,
            "fileType": file_type,
            "state": "pending",
        }
        response_files[file_id] = file_token

    with sessions_lock:
        active_sessions[session_id] = {
            "sender": sender_alias,
            "peer": peer,
            "files": session_files,
            "created_at": time.time()
        }

    trigger_overlay_bloom(0.5, sender_alias)
    return {"sessionId": session_id, "files": response_files}


@localsend_app.post("/api/localsend/v2/upload")
async def localsend_upload(request: Request, sessionId: str, fileId: str, token: str):
    """Receive declared bytes into a private temporary file, then publish."""
    peer = admitted_peer(request)
    with sessions_lock:
        session = active_sessions.get(sessionId)
        if not session or session["peer"] != peer:
            raise HTTPException(status_code=403, detail="Invalid sessionId")
        file_entry = session["files"].get(fileId)
        if not file_entry or file_entry["token"] != token:
            raise HTTPException(status_code=403, detail="Invalid file token")
        if file_entry["state"] != "pending":
            raise HTTPException(status_code=409, detail="Upload already in progress")
        file_entry["state"] = "uploading"

    total_written = 0
    temp_path = None
    completed = False
    try:
        with tempfile.NamedTemporaryFile(dir=DOWNLOADS_DIR, prefix=".drap-upload-", delete=False) as f:
            temp_path = Path(f.name)
            async for chunk in request.stream():
                if len(chunk) > file_entry["size"] - total_written:
                    raise HTTPException(status_code=400, detail="Upload size does not match metadata")
                f.write(chunk)
                total_written += len(chunk)
            if total_written != file_entry["size"]:
                raise HTTPException(status_code=400, detail="Upload size does not match metadata")

        with sessions_lock:
            if active_sessions.get(sessionId) is not session:
                raise HTTPException(status_code=409, detail="Upload cancelled")
            dest_path = publish_received_file(temp_path, file_entry["fileName"])
            completed = True
            # Successful tokens cannot replay an upload. Other files in this
            # session retain their own independent tokens.
            session["files"].pop(fileId, None)
            if not session["files"]:
                active_sessions.pop(sessionId, None)
    except OSError:
        raise HTTPException(status_code=500, detail="Could not save received file") from None
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass
        if not completed:
            with sessions_lock:
                if active_sessions.get(sessionId) is session:
                    file_entry["state"] = "pending"

    sender = session.get("sender", "LocalSend")
    filename = dest_path.name
    file_type = file_entry.get("fileType", "")

    # If it's a text message or small text file, copy to clipboard
    if file_type.startswith("text/") or filename.endswith(".txt"):
        try:
            with open(dest_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
                if content:
                    subprocess.run(["wl-copy"], input=content.encode(), check=False)
        except Exception:
            pass

    # Trigger Drooop frosted card animation on Hyprland overlay
    trigger_overlay_drop(filename, total_written)

    # Native desktop notification
    try:
        size_str = f"{total_written / (1024 * 1024):.1f} MB" if total_written >= 1048576 else f"{total_written // 1024} KB"
        subprocess.Popen([
            "notify-send",
            f"LocalSend — Received from {sender}",
            f"{filename} ({size_str})\nSaved to ~/Downloads",
            "-a", "LocalSend / Drooop",
            "-i", "document-save"
        ])
    except Exception:
        pass

    return JSONResponse({"status": "ok"})

@localsend_app.post("/api/localsend/v2/cancel")
async def localsend_cancel(request: Request, sessionId: str):
    peer = admitted_peer(request)
    with sessions_lock:
        session = active_sessions.get(sessionId)
        if not session or session["peer"] != peer:
            raise HTTPException(status_code=403, detail="Invalid sessionId")
        active_sessions.pop(sessionId, None)
    return JSONResponse({"status": "cancelled"})

def trigger_overlay_bloom(y: float, sender: str):
    """Relay to Drooop overlay daemon via WebSocket."""
    try:
        from websockets.sync.client import connect
        with connect("ws://127.0.0.1:8080/ws") as ws:
            ws.send(json.dumps({
                "type": "drag_edge_enter",
                "y": y
            }))
            ws.send(json.dumps({
                "type": "drag_move",
                "y": y,
                "proximity": 0.95,
                "pressure": 0.9,
                "item_type": "localsend"
            }))
    except Exception:
        pass

def trigger_overlay_drop(filename: str, size: int):
    try:
        from websockets.sync.client import connect
        with connect("ws://127.0.0.1:8080/ws") as ws:
            ws.send(json.dumps({
                "type": "drag_drop",
                "filename": filename,
                "size": size,
                "y": 0.5
            }))
    except Exception:
        pass

# 2. UDP Multicast Discovery Service
class LocalSendDiscovery:
    def __init__(self):
        self.running = True
        self.sock = None

    def start(self):
        if not admission_policy.enabled or not admission_policy.discovery:
            raise RuntimeError("LocalSend discovery requires explicit opt-in")
        t_recv = threading.Thread(target=self._listen_loop, daemon=True)
        t_recv.start()
        t_bcast = threading.Thread(target=self._broadcast_loop, daemon=True)
        t_bcast.start()

    def _listen_loop(self):
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except AttributeError:
                pass
            self.sock.bind(('', LOCALSEND_PORT))
            mreq = struct.pack('4s4s', socket.inet_aton(MULTICAST_GROUP), socket.inet_aton(LOCAL_IP))
            self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            print(f"[LocalSend] Discovery listening on UDP {MULTICAST_GROUP}:{LOCALSEND_PORT}")

            while self.running:
                data, addr = self.sock.recvfrom(4096)
                client_ip = addr[0]
                if client_ip == LOCAL_IP or client_ip not in admission_policy.peers:
                    continue  # Ignore self and non-admitted announcements

                try:
                    msg = json.loads(data.decode('utf-8'))
                    alias = msg.get("alias", "LocalSend Peer")
                    model = msg.get("deviceModel", "")
                    dev_type = msg.get("deviceType", "mobile")
                    port = msg.get("port", LOCALSEND_PORT)
                    protocol = msg.get("protocol", "http")

                    discovered_peers[client_ip] = {
                        "alias": alias,
                        "deviceModel": model,
                        "deviceType": dev_type,
                        "ip": client_ip,
                        "port": port,
                        "protocol": protocol,
                        "last_seen": time.time()
                    }
                    print(f"[LocalSend] Discovered peer: {alias} ({model}) at {client_ip}:{port}")

                    # If peer sent an announcement, reply with our info so they see us too
                    if msg.get("announce", False):
                        reply = get_device_info()
                        reply["announce"] = False
                        reply_bytes = json.dumps(reply).encode('utf-8')
                        self.sock.sendto(reply_bytes, (client_ip, LOCALSEND_PORT))
                except Exception:
                    continue
        except Exception as e:
            print(f"[LocalSend] UDP listener error: {e}")

    def _broadcast_loop(self):
        """Periodically broadcast presence on the local network."""
        time.sleep(1.0)
        bcast_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        bcast_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        bcast_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        bcast_sock.bind((LOCAL_IP, 0))
        bcast_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(LOCAL_IP))

        while self.running:
            try:
                pkt = get_device_info()
                pkt_bytes = json.dumps(pkt).encode('utf-8')
                # Send to multicast group
                bcast_sock.sendto(pkt_bytes, (MULTICAST_GROUP, LOCALSEND_PORT))
                # Send to general broadcast as fallback
                bcast_sock.sendto(pkt_bytes, ('255.255.255.255', LOCALSEND_PORT))
            except Exception:
                pass
            time.sleep(20.0)

# 3. Client Sending Utility
def send_file_to_localsend_peer(target_ip: str, file_path: str, target_port: int = 53317):
    """Send a file from Linux to another LocalSend peer (e.g. phone running LocalSend)."""
    p = Path(file_path)
    if not p.exists():
        raise FileNotFoundError(f"File not found: {file_path}")

    url_base = f"http://{target_ip}:{target_port}/api/localsend/v2"
    file_id = str(uuid.uuid4())

    prep_payload = {
        "info": get_device_info(),
        "files": {
            file_id: {
                "id": file_id,
                "fileName": p.name,
                "size": p.stat().st_size,
                "fileType": "application/octet-stream"
            }
        }
    }

    res = requests.post(f"{url_base}/prepare-upload", json=prep_payload, timeout=10)
    res.raise_for_status()
    res_data = res.json()
    session_id = res_data["sessionId"]
    token = res_data["files"][file_id]

    with open(p, "rb") as f:
        up_res = requests.post(
            f"{url_base}/upload",
            params={"sessionId": session_id, "fileId": file_id, "token": token},
            data=f,
            headers={"Content-Type": "application/octet-stream"},
            timeout=120
        )
        up_res.raise_for_status()

    return True

def configure_localsend_service(environ: Optional[Mapping[str, str]] = None):
    """Construct no listener/discovery until explicit operator opt-in."""
    global admission_policy, LOCAL_IP
    admission_policy = DISABLED_ADMISSION
    LOCAL_IP = "127.0.0.1"
    with sessions_lock:
        active_sessions.clear()
    discovered_peers.clear()

    policy = load_admission_policy(os.environ if environ is None else environ)
    if not policy.enabled:
        print("[LocalSend] Receive listener and discovery disabled by default.")
        return None, None

    config = uvicorn.Config(
        localsend_app, host=policy.bind_ip, port=LOCALSEND_PORT,
        log_level="warning", proxy_headers=False,
    )
    server = uvicorn.Server(config)
    discovery = LocalSendDiscovery() if policy.discovery else None
    admission_policy = policy
    LOCAL_IP = policy.bind_ip
    return discovery, server


def start_localsend_service():
    discovery, server = configure_localsend_service()
    if server is None:
        return None, None
    if discovery is not None:
        discovery.start()
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    return discovery, server


if __name__ == "__main__":
    discovery, server = configure_localsend_service()
    if server is not None:
        if discovery is not None:
            discovery.start()
        server.run()
