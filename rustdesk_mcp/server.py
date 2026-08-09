#!/usr/bin/env python3
"""RustDesk MCP Server — stdio transport, rustdesk-api REST client backend."""

import os
import json
import uuid
import base64
import asyncio
import requests
from pathlib import Path

__version__ = "0.1.0"

# ──────────────────────────────────────────────
# 1. Configuration
# ──────────────────────────────────────────────

class Config:
    base_url = os.getenv("RUSTDESK_API_BASE_URL", "http://127.0.0.1:21114").rstrip("/")
    username = os.getenv("RUSTDESK_API_USERNAME", "default")
    password = os.getenv("RUSTDESK_API_PASSWORD", "default")
    timeout = int(os.getenv("RUSTDESK_TIMEOUT", "30"))
    screenshot_dir = Path(os.getenv("RUSTDESK_SCREENSHOT_DIR", "/tmp/rustdesk-mcp"))

cfg = Config()


# ──────────────────────────────────────────────
# 2. rustdesk-api REST client
# ──────────────────────────────────────────────

class RDClient:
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
            f"{self.cfg.base_url}/api/user/login",
            data=json.dumps({"username": self.cfg.username, "password": self.cfg.password}),
        )
        resp.raise_for_status()
        data = resp.json()
        self.token = data.get("data", {}).get("token") or data.get("token")
        if not self.token:
            raise RuntimeError(f"Login failed, no token in response: {data}")
        self.session.headers["Authorization"] = f"Bearer {self.token}"
        return self.token

    def _authed(self):
        if not self.token:
            self._login()

    def _get(self, path, params=None):
        self._authed()
        resp = self.session.get(f"{self.cfg.base_url}{path}", params=params)
        resp.raise_for_status()
        return resp.json()

    def _post(self, path, data=None, params=None):
        self._authed()
        resp = self.session.post(
            f"{self.cfg.base_url}{path}", params=params, data=json.dumps(data or {})
        )
        resp.raise_for_status()
        return resp.json()

    def _delete(self, path):
        self._authed()
        resp = self.session.delete(f"{self.cfg.base_url}{path}")
        resp.raise_for_status()
        return resp.json()

    # ── device APIs
    def device_list(self):
        return self._get("/api/user/device/0/20")

    def device_online(self, device_id: str):
        return self._get(f"/api/user/device/detail?deviceId={device_id}")

    def device_info(self, device_id: str):
        return self._get(f"/api/user/device/detail?deviceId={device_id}")

    def device_shell(self, device_id: str, command: str):
        return self._post(f"/api/user/device/{device_id}/execute", data={"command": command})

    def file_list(self, device_id: str, path: str):
        return self._post(f"/api/user/device/{device_id}/file", data={"path": path})

    def file_upload(self, device_id: str, local_path: str, remote_path: str):
        local = Path(local_path)
        if not local.exists():
            raise FileNotFoundError(f"Local file not found: {local_path}")
        self._authed()
        with open(local, "rb") as f:
            files = {"file": (local.name, f, "application/octet-stream")}
            resp = self.session.post(
                f"{self.cfg.base_url}/api/user/device/{device_id}/file/upload",
                files=files, data={"remotePath": remote_path},
            )
            resp.raise_for_status()
            return resp.json()

    def file_download(self, device_id: str, remote_path: str, local_path: str = None):
        self._authed()
        resp = self.session.get(
            f"{self.cfg.base_url}/api/user/device/{device_id}/file/download",
            params={"path": remote_path},
        )
        resp.raise_for_status()
        content = resp.content
        if local_path:
            Path(local_path).write_bytes(content)
            return {"saved": local_path, "size": len(content)}
        return {"content_base64": base64.b64encode(content).decode(), "size": len(content)}

    def file_delete(self, device_id: str, remote_path: str):
        return self._post(f"/api/user/device/{device_id}/file/delete", data={"path": remote_path})

    def device_restart(self, device_id: str):
        return self._post(f"/api/user/device/{device_id}/power", data={"action": "restart"})

    def device_shutdown(self, device_id: str):
        return self._post(f"/api/user/device/{device_id}/power", data={"action": "shutdown"})

    def device_lock(self, device_id: str):
        return self._post(f"/api/user/device/{device_id}/power", data={"action": "lock"})

    def device_screenshot(self, device_id: str):
        self.cfg.screenshot_dir.mkdir(parents=True, exist_ok=True)
        safe_name = f"screenshot_{device_id}_{uuid.uuid4().hex[:8]}.png"
        remote_path = f"/tmp/{safe_name}"
        cmd = (
            "screencapture -x /tmp/screenshot.png 2>/dev/null || "
            "scrot /tmp/screenshot.png 2>/dev/null || "
            "import -window root /tmp/screenshot.png 2>/dev/null || "
            "maim -f /tmp/screenshot.png 2>/dev/null || "
            "gnome-screenshot -f /tmp/screenshot.png 2>/dev/null"
        )
        self.device_shell(device_id, cmd)
        return self.file_download(device_id, "/tmp/screenshot.png")

    def device_keypress(self, device_id: str, keys: str):
        return self.device_shell(device_id, f"xdotool key '{keys}'")

    def device_mouse_move(self, device_id: str, x: int, y: int):
        return self.device_shell(device_id, f"xdotool mousemove {x} {y}")

    def device_mouse_click(self, device_id: str, x: int, y: int):
        return self.device_shell(device_id, f"xdotool mousemove {x} {y} click 1")


# ──────────────────────────────────────────────
# 3. MCP stdio server
# ──────────────────────────────────────────────

_rd = None


def _get_client():
    global _rd
    if _rd is None:
        _rd = RDClient(cfg)
    return _rd


TOOL_DEFS = [
    {
        "name": "rd_device_list",
        "description": "List all registered RustDesk devices and their basic info.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "rd_device_info",
        "description": "Get detailed info for a specific device (OS, version, last seen, etc).",
        "input_schema": {
            "type": "object",
            "properties": {"device_id": {"type": "string", "description": "RustDesk device ID (e.g. 'abc12345')"}},
            "required": ["device_id"],
        },
    },
    {
        "name": "rd_device_online",
        "description": "Check whether a specific device is currently online/connected.",
        "input_schema": {
            "type": "object",
            "properties": {"device_id": {"type": "string", "description": "RustDesk device ID"}},
            "required": ["device_id"],
        },
    },
    {
        "name": "rd_device_shell",
        "description": "Execute a shell command on a remote device. Returns command output.",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string", "description": "RustDesk device ID"},
                "command": {"type": "string", "description": "Shell command to execute"},
            },
            "required": ["device_id", "command"],
        },
    },
    {
        "name": "rd_device_screenshot",
        "description": "Take a screenshot of the remote device screen. Returns base64-encoded PNG.",
        "input_schema": {
            "type": "object",
            "properties": {"device_id": {"type": "string", "description": "RustDesk device ID"}},
            "required": ["device_id"],
        },
    },
    {
        "name": "rd_device_file_list",
        "description": "List files in a directory on the remote device.",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string", "description": "RustDesk device ID"},
                "path": {"type": "string", "description": "Directory path on remote device (default: /home/user)"},
            },
            "required": ["device_id"],
        },
    },
    {
        "name": "rd_device_file_upload",
        "description": "Upload a file from local machine to the remote device.",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string", "description": "RustDesk device ID"},
                "local_path": {"type": "string", "description": "Path to file on local machine"},
                "remote_path": {"type": "string", "description": "Destination path on remote device"},
            },
            "required": ["device_id", "local_path", "remote_path"],
        },
    },
    {
        "name": "rd_device_file_download",
        "description": "Download a file from the remote device. Returns base64 content.",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string", "description": "RustDesk device ID"},
                "remote_path": {"type": "string", "description": "File path on remote device"},
                "local_path": {"type": "string", "description": "Optional: save to local path instead"},
            },
            "required": ["device_id", "remote_path"],
        },
    },
    {
        "name": "rd_device_file_delete",
        "description": "Delete a file on the remote device.",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string", "description": "RustDesk device ID"},
                "remote_path": {"type": "string", "description": "File path on remote device to delete"},
            },
            "required": ["device_id", "remote_path"],
        },
    },
    {
        "name": "rd_device_restart",
        "description": "Restart the remote device. Requires power control permission.",
        "input_schema": {
            "type": "object",
            "properties": {"device_id": {"type": "string", "description": "RustDesk device ID"}},
            "required": ["device_id"],
        },
    },
    {
        "name": "rd_device_shutdown",
        "description": "Shutdown the remote device. Requires power control permission.",
        "input_schema": {
            "type": "object",
            "properties": {"device_id": {"type": "string", "description": "RustDesk device ID"}},
            "required": ["device_id"],
        },
    },
    {
        "name": "rd_device_lock",
        "description": "Lock the remote device screen.",
        "input_schema": {
            "type": "object",
            "properties": {"device_id": {"type": "string", "description": "RustDesk device ID"}},
            "required": ["device_id"],
        },
    },
    {
        "name": "rd_device_keypress",
        "description": "Send keystrokes to the remote device via xdotool (Linux only).",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string", "description": "RustDesk device ID"},
                "keys": {"type": "string", "description": "Keys to press, e.g. 'Hello\\n' or 'ctrl+c'"},
            },
            "required": ["device_id", "keys"],
        },
    },
    {
        "name": "rd_device_mouse_move",
        "description": "Move mouse cursor on the remote device (Linux only, requires xdotool).",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string", "description": "RustDesk device ID"},
                "x": {"type": "integer", "description": "X coordinate"},
                "y": {"type": "integer", "description": "Y coordinate"},
            },
            "required": ["device_id", "x", "y"],
        },
    },
    {
        "name": "rd_device_mouse_click",
        "description": "Move mouse and click on the remote device (Linux only, requires xdotool).",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string", "description": "RustDesk device ID"},
                "x": {"type": "integer", "description": "X coordinate"},
                "y": {"type": "integer", "description": "Y coordinate"},
            },
            "required": ["device_id", "x", "y"],
        },
    },
]


def _dispatch(name: str, params: dict):
    client = _get_client()
    if name == "rd_device_list":
        return client.device_list()
    if name == "rd_device_info":
        return client.device_info(params["device_id"])
    if name == "rd_device_online":
        return client.device_online(params["device_id"])
    if name == "rd_device_shell":
        return client.device_shell(params["device_id"], params["command"])
    if name == "rd_device_screenshot":
        return client.device_screenshot(params["device_id"])
    if name == "rd_device_file_list":
        return client.file_list(params["device_id"], params.get("path", "/home/user"))
    if name == "rd_device_file_upload":
        return client.file_upload(params["device_id"], params["local_path"], params["remote_path"])
    if name == "rd_device_file_download":
        local = params.get("local_path")
        return client.file_download(params["device_id"], params["remote_path"], local)
    if name == "rd_device_file_delete":
        return client.file_delete(params["device_id"], params["remote_path"])
    if name == "rd_device_restart":
        return client.device_restart(params["device_id"])
    if name == "rd_device_shutdown":
        return client.device_shutdown(params["device_id"])
    if name == "rd_device_lock":
        return client.device_lock(params["device_id"])
    if name == "rd_device_keypress":
        return client.device_keypress(params["device_id"], params["keys"])
    if name == "rd_device_mouse_move":
        return client.device_mouse_move(params["device_id"], params["x"], params["y"])
    if name == "rd_device_mouse_click":
        return client.device_mouse_click(params["device_id"], params["x"], params["y"])
    raise KeyError(f"Unknown tool: {name}")


def _json_rpc_response(msg_id, result=None, error=None):
    return {"jsonrpc": "2.0", "id": msg_id, "result": result, "error": error}


def _write_json(obj):
    print(json.dumps(obj), flush=True)


async def _run():
    """MCP stdio transport: read JSON-RPC from stdin, write to stdout."""
    _get_client()  # pre-login

    import sys
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            _write_json(_json_rpc_response(None, error={"code": -32700, "message": str(e)}))
            continue

        msg_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params", {})

        if method == "initialize":
            _write_json(_json_rpc_response(msg_id, result={
                "serverInfo": {"name": "rustdesk-mcp", "version": __version__},
                "capabilities": {"tools": {"listChanged": True}},
            }))
        elif method == "tools/list":
            _write_json(_json_rpc_response(msg_id, result={"tools": TOOL_DEFS}))
        elif method == "tools/call":
            tool_name = params.get("name", "")
            arguments = params.get("arguments", {})
            try:
                result = _dispatch(tool_name, arguments)
                _write_json(_json_rpc_response(msg_id, result=result))
            except Exception as e:
                _write_json(_json_rpc_response(
                    msg_id,
                    error={"code": -32000, "message": f"{type(e).__name__}: {e}"},
                ))
        elif method == "ping":
            _write_json(_json_rpc_response(msg_id, result=None))
        else:
            _write_json(_json_rpc_response(msg_id, error={"code": -32601, "message": f"Unknown method: {method}"}))


def main():
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "list":
        for t in TOOL_DEFS:
            print(f"{t['name']:35s} {t['description'][:80]}")
        return
    global __version__
    import rustdesk_mcp
    __version__ = getattr(rustdesk_mcp, "__version__", "0.1.0")
    asyncio.run(_run())


if __name__ == "__main__":
    main()