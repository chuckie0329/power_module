"""PowerModule MCP protocol and tool validation (transport independent)."""
import json
import logging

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
