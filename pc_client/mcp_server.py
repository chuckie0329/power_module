"""Local, stateless MCP Streamable HTTP transport. No browser or LAN access."""
import json
import logging
import secrets
import socket
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

HOST = "127.0.0.1"
PORT = 8765
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
MAX_REQUEST = 8192
LOG = logging.getLogger(__name__)


def tool(name, description, fields=None, required=(), *, read=True):
    return {"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": fields or {}, "required": list(required), "additionalProperties": False,
    }, "annotations": {"readOnlyHint": read, "openWorldHint": False}}


NAME = {"type": "string", "minLength": 1, "maxLength": 64}
RUN_ID = {"type": "string", "minLength": 24, "maxLength": 24}
TOOLS = [
    tool("get_status", "Read live PowerModule telemetry, active group, actual settings, protections and K1/K2 bindings. A disconnected or stale device does not return telemetry."),
    tool("list_sequences", "List saved local sequence names. This does not run or load them into the UI."),
    tool("preview_relay", "Preview an explicit relay state by exact configured name (not K1/K2 unless that is its configured name).",
         {"name": NAME, "enabled": {"type": "boolean"}}, ("name", "enabled")),
    tool("preview_output", "Preview turning main output on/off. ON uses the active device setpoint and protections. Does not change setpoints.",
         {"enabled": {"type": "boolean"}}, ("enabled",)),
    tool("preview_sequence", "Preview a saved sequence's resolved channel order, delays, output actions and current profile.",
         {"name": NAME}, ("name",)),
    tool("execute", "Start the exact preview; preview_id is also run_id. Hardware changes. Only works in desktop-enabled control mode. Poll get_run; do not create a new preview to retry an uncertain result.",
         {"preview_id": RUN_ID}, ("preview_id",), read=False),
    tool("get_run", "Read progress/result of a submitted run. A pending_action after a failure means actual device state must be checked.",
         {"run_id": RUN_ID}, ("run_id",)),
    tool("stop_run", "Stop future steps of this MCP run. Does not undo actions, release relays, or switch main output off.",
         {"run_id": RUN_ID}, ("run_id",), read=False),
]
BY_NAME = {entry["name"]: entry for entry in TOOLS}


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate key.")
        value[key] = item
    return value


class ToolError(ValueError):
    pass


def validate_call(params):
    if type(params) is not dict or set(params) - {"name", "arguments", "_meta"}:
        raise ToolError("Invalid tools/call parameters.")
    name, args = params.get("name"), params.get("arguments", {})
    if type(name) is not str or name not in BY_NAME or type(args) is not dict:
        raise ToolError("Unknown tool or invalid arguments.")
    schema = BY_NAME[name]["inputSchema"]
    if set(schema["required"]) != args.keys():
        raise ToolError("Unexpected or missing arguments.")
    for key, value in args.items():
        field = schema["properties"][key]
        if field["type"] == "boolean":
            if type(value) is not bool:
                raise ToolError("Expected a boolean.")
        elif type(value) is not str or not field["minLength"] <= len(value) <= field["maxLength"]:
            raise ToolError("Invalid string argument.")
    return name, args


def rpc_error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def dispatch(message, version, call):
    if (type(message) is not dict or message.get("jsonrpc") != "2.0"
            or type(message.get("method")) is not str):
        return rpc_error(None, -32600, "Invalid request.")
    if "id" not in message:
        # Notifications cannot invoke tools or change the device.
        return None
    request_id, method, params = message["id"], message["method"], message.get("params", {})
    if type(request_id) not in (str, int):
        return rpc_error(None, -32600, "Invalid request ID.")
    if type(params) is not dict:
        return rpc_error(request_id, -32602, "Invalid params.")
    if method == "initialize":
        requested = params.get("protocolVersion")
        result = {"protocolVersion": requested if requested in VERSIONS else VERSIONS[0],
                  "serverInfo": {"name": "PowerModule", "version": version},
                  "capabilities": {"tools": {}},
                  "instructions": "Inspect status first. Preview exact hardware actions, then execute once and poll get_run. Stopping does not de-energize anything."}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        try:
            name, args = validate_call(params)
        except ToolError as error:
            return rpc_error(request_id, -32602, str(error))
        try:
            data = call(name, args)
        except ToolError as error:
            result = {"isError": True, "content": [{"type": "text", "text": str(error)}]}
        except Exception:
            LOG.exception("MCP tool failed")
            result = {"isError": True, "content": [{"type": "text", "text":
                      "Tool failed. For execute, inspect get_run with the same preview_id before taking another action."}]}
        else:
            result = {"structuredContent": data, "content": [
                {"type": "text", "text": json.dumps(data, ensure_ascii=False, allow_nan=False)}]}
    else:
        return rpc_error(request_id, -32601, "Method not found.")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def setup(self):
        self.request.settimeout(2)
        super().setup()

    def reply(self, code, payload=None, **headers):
        body = json.dumps(payload, allow_nan=False).encode("utf-8") if payload is not None else b""
        self.send_response(code)
        self.send_header("Cache-Control", "no-store")
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def allowed(self):
        if self.path != "/mcp":
            self.reply(404)
            return False
        if (self.headers.get_all("Host") != [f"{HOST}:{self.server.server_port}"]
                or self.headers.get_all("Origin")):
            self.reply(403)
            return False
        auth = self.headers.get_all("Authorization", [])
        if (len(auth) != 1 or not secrets.compare_digest(
                auth[0].encode("utf-8"), self.server.auth)):
            self.reply(401, WWW_Authenticate="Bearer")
            return False
        versions = self.headers.get_all("MCP-Protocol-Version", [])
        if versions and (len(versions) != 1 or versions[0] not in VERSIONS):
            self.reply(400)
            return False
        return True

    def do_GET(self):
        if self.allowed():
            self.reply(405, Allow="POST")

    do_DELETE = do_GET
    do_OPTIONS = do_GET
    do_HEAD = do_GET

    def do_POST(self):
        lengths = self.headers.get_all("Content-Length", [])
        if (self.headers.get_all("Transfer-Encoding") or len(lengths) != 1
                or not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 8):
            self.reply(400)
            return
        size = int(lengths[0])
        if not 0 < size <= MAX_REQUEST:
            self.reply(413)
            return
        raw = self.rfile.read(size)
        if len(raw) != size:
            self.reply(400)
            return
        # Consume a valid bounded HTTP frame before sending a rejection.
        # Closing with unread request bytes can reset the TCP connection on Windows
        # instead of delivering the 401/403. Do not parse any unauthenticated body.
        if not self.allowed():
            return
        if self.headers.get_content_type() != "application/json":
            self.reply(415)
            return
        accept = {p.split(";", 1)[0].strip().lower() for p in self.headers.get("Accept", "").split(",")}
        if not ({"application/json", "text/event-stream"} <= accept or "*/*" in accept):
            self.reply(406)
            return
        try:
            message = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        except (ValueError, RecursionError):
            self.reply(400, rpc_error(None, -32700, "Parse error."))
            return
        result = dispatch(message, self.server.version, self.server.invoke)
        self.reply(202 if result is None else 200, result)


class _Server(HTTPServer):
    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class LocalMcp:
    def __init__(self, version, invoke, *, port=PORT):
        self.token = secrets.token_urlsafe(32)
        self.server = _Server((HOST, port), _Handler)
        self.server.auth = f"Bearer {self.token}".encode("ascii")
        self.server.invoke = invoke
        self.server.version = version
        self.url = f"http://{HOST}:{self.server.server_port}/mcp"
        self.thread = Thread(target=self.server.serve_forever, args=(0.1,), daemon=True, name="PowerModule MCP")
        self.thread.start()

    def close(self):
        # May be called on the Qt thread while an HTTP request waits for Qt.
        # Close the listener asynchronously, but the controller revokes access synchronously.
        def stop():
            self.server.shutdown()
            self.server.server_close()
        Thread(target=stop, daemon=True).start()
