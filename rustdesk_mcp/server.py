#!/usr/bin/env python3
"""RustDesk MCP Server — stdio transport.
Backend: lejianwen rustdesk-api (device mgmt) + SSH (remote control)."""

import os
import json
import uuid
import base64
import asyncio
import requests
import subprocess
import paramiko
from pathlib import Path

__version__ = "0.2.0"

# ── Config ──────────────────────────────────────────
class Config:
    api_base   = os.getenv("RUSTDESK_API_BASE_URL", "http://127.0.0.1:21114").rstrip("/")
    api_user   = os.getenv("RUSTDESK_API_USERNAME", "admin")
    api_pass   = os.getenv("RUSTDESK_API_PASSWORD", "rustdesk-admin-2026")
    timeout    = int(os.getenv("RUSTDESK_TIMEOUT", "30"))
    ssh_timeout = int(os.getenv("RUSTDESK_SSH_TIMEOUT", "60"))
    ssh_key    = os.getenv("RUSTDESK_SSH_KEY", "") or None
    devices    = {}  # device_id → {host, port, user, password, key}

cfg = Config()

# ── API Client ──────────────────────────────────────
class APIClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.token = None
        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json"})
        self.session.timeout = cfg.timeout

    def _login(self):
        if self.token:
            return self.token
        resp = self.session.post(
            f"{self.cfg.api_base}/api/admin/login",
            data=json.dumps({"username": self.cfg.api_user, "password": self.cfg.api_pass}),
        )
        resp.raise_for_status()
        data = resp.json()
        self.token = data.get("data", {}).get("token")
        if not self.token:
            raise RuntimeError(f"Login failed: {data}")
        self.session.headers["api-token"] = self.token
        return self.token

    def _get(self, path, params=None):
        self._login()
        r = self.session.get(f"{self.cfg.api_base}{path}", params=params)
        r.raise_for_status()
        return r.json()

    def _post(self, path, data=None):
        self._login()
        r = self.session.post(f"{self.cfg.api_base}{path}", json=data or {})
        r.raise_for_status()
        return r.json()

    # 设备管理
    def device_list(self):
        return self._get("/api/admin/peer/list")

    def device_group(self, row_id: int, group_id: int):
        return self._post("/api/admin/peer/update", {"row_id": row_id, "group_id": group_id})

    def device_delete(self, row_id: int):
        return self._post("/api/admin/peer/delete", {"row_id": row_id})

    def group_list(self):
        return self._get("/api/admin/group/list")

    def config_server(self):
        return self._get("/api/admin/config/server")

# ── SSH Remote Controller ───────────────────────────
class SSHController:
    def __init__(self, host, port=22, user=None, password=None, key_file=None, timeout=60):
        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.client.connect(host, port=port, username=user,
                           password=password, key_filename=key_file, timeout=timeout)

    def execute(self, command: str, timeout: int = 30):
        stdin, stdout, stderr = self.client.exec_command(command, timeout=timeout)
        return {
            "stdout": stdout.read().decode("utf-8", errors="replace"),
            "stderr": stderr.read().decode("utf-8", errors="replace"),
            "exit_code": stdout.channel.recv_exit_status(),
        }

    def file_list(self, path: str):
        sftp = self.client.open_sftp()
        items = []
        for entry in sftp.listdir_attr(path):
            items.append({
                "name": entry.filename,
                "size": entry.st_size,
                "is_dir": entry.st_mode & 0o40000 != 0,
                "mtime": int(entry.st_mtime),
            })
        sftp.close()
        return items

    def upload(self, local_path: str, remote_path: str):
        sftp = self.client.open_sftp()
        sftp.put(local_path, remote_path)
        sftp.close()
        return {"ok": True, "remote": remote_path}

    def download(self, remote_path: str, local_path: str = None):
        sftp = self.client.open_sftp()
        buf = sftp.file(remote_path, "rb")
        content = buf.read()
        buf.close()
        sftp.close()
        if local_path:
            Path(local_path).write_bytes(content)
            return {"saved": local_path, "size": len(content)}
        return {"content_base64": base64.b64encode(content).decode(), "size": len(content)}

    def delete_file(self, remote_path: str):
        sftp = self.client.open_sftp()
        sftp.remove(remote_path)
        sftp.close()
        return {"ok": True}

    def close(self):
        self.client.close()

# ── Device registry ─────────────────────────────────
# devices.csv: device_id,host,port,user,password
_DEVICE_FILE = Path(os.getenv("RUSTDESK_DEVICES_CSV", "/vol3/1000/app/rustdesk-mcp/devices.csv"))
_devices = {}


def _load_devices():
    global _devices
    if _DEVICE_FILE.exists():
        for line in _DEVICE_FILE.read_text().strip().split("\n"):
            parts = line.split(",")
            if len(parts) >= 2:
                _devices[parts[0].strip()] = {
                    "host": parts[1].strip(),
                    "port": int(parts[2].strip()) if len(parts) > 2 and parts[2].strip() else 22,
                    "user": parts[3].strip() if len(parts) > 3 else "",
                    "password": parts[4].strip() if len(parts) > 4 else "",
                }
    return _devices


def _ssh_target(device_id: str):
    devs = _load_devices()
    dev = devs.get(device_id)
    if not dev:
        # 如果没有 CSV 映射，尝试用 device_id 做 SSH host
        raise KeyError(f"Unknown device_id={device_id}; add it to {DEVICE_FILE if False else str(_DEVICE_FILE)}")
    return SSHController(dev["host"], port=dev["port"], user=dev["user"],
                        password=dev["password"], key_file=cfg.ssh_key, timeout=cfg.ssh_timeout)


# ── Global clients ──────────────────────────────────
_api = None
_ssh_cache = {}


def _get_api():
    global _api
    if _api is None:
        _api = APIClient(cfg)
    return _api


# ── MCP tools ───────────────────────────────────────
TOOL_DEFS = [
    # 设备管理（HTTP API）
    {
        "name": "rd_device_list",
        "description": "List all registered RustDesk devices (managed by lejianwen API).",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "rd_device_group_list",
        "description": "List device groups.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "rd_device_group",
        "description": "Move a device to a group.",
        "input_schema": {
            "type": "object",
            "properties": {
                "row_id": {"type": "integer", "description": "Device row_id from device_list"},
                "group_id": {"type": "integer", "description": "Target group id"},
            },
            "required": ["row_id", "group_id"],
        },
    },
    {
        "name": "rd_device_delete",
        "description": "Remove a device from the server (admin only).",
        "input_schema": {
            "type": "object",
            "properties": {
                "row_id": {"type": "integer", "description": "Device row_id"},
            },
            "required": ["row_id"],
        },
    },
    # SSH 远程控制
    {
        "name": "rd_execute",
        "description": "Execute a shell command on a remote device via SSH.",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string", "description": "Device hostname or IP"},
                "command": {"type": "string", "description": "Shell command"},
                "user": {"type": "string", "description": "SSH username (optional)"},
                "password": {"type": "string", "description": "SSH password (optional)"},
                "port": {"type": "integer", "description": "SSH port (default 22)"},
            },
            "required": ["device_id", "command"],
        },
    },
    {
        "name": "rd_file_list",
        "description": "List files in a directory on a remote device via SSH/SFTP.",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string", "description": "Device hostname or IP"},
                "path": {"type": "string", "description": "Remote directory path"},
                "user": {"type": "string"}, "password": {"type": "string"}, "port": {"type": "integer"},
            },
            "required": ["device_id", "path"],
        },
    },
    {
        "name": "rd_file_upload",
        "description": "Upload a local file to a remote device via SFTP.",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string"}, "local_path": {"type": "string"},
                "remote_path": {"type": "string"},
                "user": {"type": "string"}, "password": {"type": "string"}, "port": {"type": "integer"},
            },
            "required": ["device_id", "local_path", "remote_path"],
        },
    },
    {
        "name": "rd_file_download",
        "description": "Download a file from a remote device via SFTP. Returns base64 content.",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string"}, "remote_path": {"type": "string"},
                "local_path": {"type": "string", "description": "Optional: save to local path"},
                "user": {"type": "string"}, "password": {"type": "string"}, "port": {"type": "integer"},
            },
            "required": ["device_id", "remote_path"],
        },
    },
    {
        "name": "rd_file_delete",
        "description": "Delete a file on a remote device via SFTP.",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string"}, "remote_path": {"type": "string"},
                "user": {"type": "string"}, "password": {"type": "string"}, "port": {"type": "integer"},
            },
            "required": ["device_id", "remote_path"],
        },
    },
    {
        "name": "rd_screenshot",
        "description": "Take a screenshot on a remote device (Linux only). Returns base64 PNG.",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string"},
                "user": {"type": "string"}, "password": {"type": "string"}, "port": {"type": "integer"},
            },
            "required": ["device_id"],
        },
    },
    {
        "name": "rd_restart",
        "description": "Restart a remote device via SSH.",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string"},
                "user": {"type": "string"}, "password": {"type": "string"}, "port": {"type": "integer"},
            },
            "required": ["device_id"],
        },
    },
    {
        "name": "rd_shutdown",
        "description": "Shutdown a remote device via SSH.",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string"},
                "user": {"type": "string"}, "password": {"type": "string"}, "port": {"type": "integer"},
            },
            "required": ["device_id"],
        },
    },
    {
        "name": "rd_lock",
        "description": "Lock a remote device screen (Linux only).",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string"},
                "user": {"type": "string"}, "password": {"type": "string"}, "port": {"type": "integer"},
            },
            "required": ["device_id"],
        },
    },
]


def _get_ssh(params):
    """Create or reuse SSH connection keyed by device_id+user+port."""
    key = f"{params.get('device_id')}:{params.get('port', 22)}:{params.get('user', '')}"
    if key not in _ssh_cache or not _ssh_cache[key].client.get_transport().is_active():
        _ssh_cache[key] = SSHController(
            host=params["device_id"],
            port=params.get("port", 22),
            user=params.get("user"),
            password=params.get("password"),
            key_file=cfg.ssh_key,
            timeout=cfg.ssh_timeout,
        )
    return _ssh_cache[key]


def _dispatch(name, params):
    if name == "rd_device_list":
        return _get_api().device_list()
    if name == "rd_device_group_list":
        return _get_api().group_list()
    if name == "rd_device_group":
        return _get_api().device_group(params["row_id"], params["group_id"])
    if name == "rd_device_delete":
        return _get_api().device_delete(params["row_id"])

    ssh = _get_ssh(params)
    try:
        if name == "rd_execute":
            return ssh.execute(params["command"], timeout=params.get("timeout", cfg.ssh_timeout))
        if name == "rd_file_list":
            return ssh.file_list(params["path"])
        if name == "rd_file_upload":
            return ssh.upload(params["local_path"], params["remote_path"])
        if name == "rd_file_download":
            return ssh.download(params["remote_path"], params.get("local_path"))
        if name == "rd_file_delete":
            return ssh.delete_file(params["remote_path"])
        if name == "rd_screenshot":
            r = ssh.execute("screencapture -x /tmp/rd_screenshot.png 2>/dev/null || import -window root /tmp/rd_screenshot.png 2>/dev/null || echo 'NO_SCREENSHOT_TOOL'")
            if r["stdout"].strip() != "NO_SCREENSHOT_TOOL":
                return ssh.download("/tmp/rd_screenshot.png")
            return r
        if name == "rd_restart":
            return ssh.execute("sudo shutdown -r now || shutdown -r now", timeout=5)
        if name == "rd_shutdown":
            return ssh.execute("sudo shutdown -h now || shutdown -h now", timeout=5)
        if name == "rd_lock":
            return ssh.execute("xdg-screensaver lock || vlock -a || loginctl lock-sessions", timeout=10)
        raise KeyError(f"Unknown: {name}")
    finally:
        ssh.close()


# ── MCP stdio transport ─────────────────────────────
def _json_rpc(msg_id, result=None, error=None):
    return {"jsonrpc": "2.0", "id": msg_id, "result": result, "error": error}


def _write(obj):
    print(json.dumps(obj), flush=True)


async def _run():
    _get_api()  # pre-login
    import sys
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            _write(_json_rpc(None, error={"code": -32700, "message": str(e)}))
            continue

        mid = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params", {})

        if method == "initialize":
            _write(_json_rpc(mid, result={
                "serverInfo": {"name": "rustdesk-mcp", "version": __version__},
                "capabilities": {"tools": {"listChanged": True}},
            }))
        elif method == "tools/list":
            _write(_json_rpc(mid, result={"tools": TOOL_DEFS}))
        elif method == "tools/call":
            try:
                _write(_json_rpc(mid, result=_dispatch(params.get("name", ""), params.get("arguments", {}))))
            except Exception as e:
                _write(_json_rpc(mid, error={"code": -32000, "message": f"{type(e).__name__}: {e}"}))
        elif method == "ping":
            _write(_json_rpc(mid, result=None))
        else:
            _write(_json_rpc(mid, error={"code": -32601, "message": f"Unknown: {method}"}))


def main():
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "list":
        for t in TOOL_DEFS:
            print(f"{t['name']:25s} {t['description'][:80]}")
        return
    asyncio.run(_run())


if __name__ == "__main__":
    main()