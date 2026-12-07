import asyncio
import http.client
import json
import tempfile
import time
import unittest
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PySide6.QtWidgets import QApplication

from pc_client.app import Window
from pc_client.connection import Client, DeviceError
from pc_client.mcp_server import LocalMcp, ToolError, dispatch
from pc_client.relay_sequence import RelayNames, RelayStep, SequenceStore


def sample():
    return {"state_rev": 23, "mode": "off", "measured": {"fresh": True, "current_mA": 0},
            "applied": {"enabled": False, "relay1": False, "relay2": False, "group": 0,
                        "voltage_mV": 5000, "current_mA": 100},
            "protection": {"ovp_mV": 5500, "ocp_mA": 150, "opp_mW": 800}}


def request(server, method, params=None, *, http_method="POST", auth=True, headers=None, notify=False):
    client = http.client.HTTPConnection("127.0.0.1", server.server.server_port, timeout=5)
    head = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if auth:
        head["Authorization"] = "Bearer " + server.token
    head.update(headers or {})
    message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if not notify:
        message["id"] = 1
    try:
        client.request(http_method, "/mcp", json.dumps(message) if http_method == "POST" else None, head)
        response = client.getresponse()
        raw = response.read()
        return response.status, json.loads(raw) if raw else None
    finally:
        client.close()


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.server = LocalMcp("test", lambda name, args: self.calls.append((name, args)) or {"ok": True}, port=0)
        self.addCleanup(self.server.close)

    def test_stateless_mcp_and_no_side_effect_from_notifications(self):
        code, reply = request(self.server, "initialize", {"protocolVersion": "2025-11-25"})
        self.assertEqual((code, reply["result"]["protocolVersion"]), (200, "2025-11-25"))
        self.assertEqual(request(self.server, "notifications/initialized", notify=True), (202, None))
        self.assertEqual(request(self.server, "", http_method="GET"), (405, None))
        _, reply = request(self.server, "tools/list", headers={"MCP-Protocol-Version": "2025-11-25"})
        self.assertEqual(len(reply["result"]["tools"]), 8)
        args = {"name": "get_status", "arguments": {}}
        self.assertEqual(request(self.server, "tools/call", args, notify=True), (202, None))
        _, reply = request(self.server, "tools/call", args)
        self.assertEqual(reply["result"]["structuredContent"], {"ok": True})
        self.assertEqual(self.calls, [("get_status", {})])

    def test_blocks_bad_auth_host_origin_and_protocol_version_before_call(self):
        args = {"name": "execute", "arguments": {"preview_id": "a" * 24}}
        for options, expected in [
            ({"auth": False}, 401),
            ({"headers": {"Authorization": "Bearer wrong"}}, 401),
            ({"headers": {"Host": "foreign.invalid"}}, 403),
            ({"headers": {"Origin": "https://foreign.invalid"}}, 403),
            ({"headers": {"Origin": "null"}}, 403),
            ({"headers": {"MCP-Protocol-Version": "1900-01-01"}}, 400),
            ({"headers": {"Content-Type": "text/plain"}}, 415),
        ]:
            with self.subTest(expected=expected):
                self.assertEqual(request(self.server, "tools/call", args, **options), (expected, None))
        self.assertFalse(self.calls)

    def test_no_coercion_or_generic_command(self):
        for args in [{"name": "preview_output", "arguments": {"enabled": 1}},
                     {"name": "preview_relay", "arguments": {"channel": 1, "enabled": True}},
                     {"name": "call", "arguments": {"op": "set_output"}}]:
            _, result = request(self.server, "tools/call", args)
            self.assertEqual(result["error"]["code"], -32602)
        self.assertFalse(self.calls)

    def test_dup_json_and_boolean_ids_are_rejected(self):
        client = http.client.HTTPConnection("127.0.0.1", self.server.server.server_port, timeout=5)
        self.addCleanup(client.close)
        client.request("POST", "/mcp", '{"jsonrpc":"2.0","id":1,"method":"tools/list","method":"ping"}', {
            "Accept": "application/json, text/event-stream", "Content-Type": "application/json",
            "Authorization": "Bearer " + self.server.token,
        })
        self.assertEqual(client.getresponse().status, 400)
        self.assertEqual(dispatch({"jsonrpc": "2.0", "method": "ping", "id": True}, "test", None)["error"]["code"],
                         -32600)


class WindowMcpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        w = self.w = Window()
        self.addCleanup(w.close)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        w.sequence_store = SequenceStore(directory.name)
        w.relay_names = RelayNames(("RESET", "BOOT"), ("RESET", "BOOT"))
        w.relay_names_error = ""
        client = w.worker.client
        w.info = client.info = {"direct_control": True, "device_id": "mock", "firmware": "1.2.7"}
        w.state = client.latest = sample()
        w.last_receipt = client.state_received = time.monotonic()
        client.link = object()
        client.ready = True
        w.mcp.start("test", port=0)
        self.addCleanup(w.mcp.shutdown)

        def restore_fake_link():
            w.info = {}
            w.jobs.clear()
            client.link = None
            client.ready = False
        self.addCleanup(restore_fake_link)
        self.calls = []

        def start(steps, *, guard=None):
            self.calls.append((steps, guard))
            return True
        w.start_relay_sequence = start

    def call(self, action, **kwargs):
        return self.w.mcp.call(action, kwargs)

    def arm(self):
        self.w.mcp.arm()

    def preview(self):
        return self.call("preview_relay", name="RESET", enabled=True)["preview_id"]

    def test_http_request_runs_on_ui_and_reads_live_status(self):
        result = []
        thread = Thread(target=lambda: result.append(request(
            self.w.mcp.server, "tools/call", {"name": "get_status"})), daemon=True)
        thread.start()
        deadline = time.monotonic() + 4
        while not result and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.002)
        self.assertEqual(result[0][0], 200)
        status = result[0][1]["result"]["structuredContent"]
        self.assertTrue(status["fresh"])
        self.assertFalse(status["control_enabled"])
        self.assertEqual(status["relay_bindings"]["K1"], "RESET")

    def test_read_only_and_duplicate_execute_is_one_shot(self):
        pid = self.preview()
        with self.assertRaises(ToolError):
            self.call("execute", preview_id=pid)
        self.arm()
        self.assertFalse(self.calls)
        pid = self.preview()
        self.assertEqual(self.call("execute", preview_id=pid)["status"], "running")
        self.assertEqual(self.call("execute", preview_id=pid)["run_id"], pid)
        self.w.mcp.finish({"done": 1}, "")
        self.assertEqual(self.call("execute", preview_id=pid)["status"], "completed")
        self.assertEqual(len(self.calls), 1)
        steps, _ = self.calls[0]
        self.assertEqual((steps[0].k1, steps[0].k2), (True, None))

    def test_stale_bindings_content_and_link_never_start(self):
        self.arm()
        pid = self.preview()
        self.w.relay_names = RelayNames(("RESET", "BOOT"), ("BOOT", "RESET"))
        with self.assertRaisesRegex(ToolError, "bindings"):
            self.call("execute", preview_id=pid)
        store = self.w.sequence_store
        store.save("boot", (RelayStep(0, None, None, named=(("BOOT", True),)),))
        pid = self.call("preview_sequence", name="boot")["preview_id"]
        store.save("boot", (RelayStep(10, None, None, named=(("BOOT", True),)),), original="boot")
        with self.assertRaisesRegex(ToolError, "Saved sequence changed"):
            self.call("execute", preview_id=pid)
        pid = self.preview()
        self.w.worker.client.relay_epoch += 1
        self.w.mcp.tick()
        self.assertFalse(self.w.mcp.armed())
        with self.assertRaises(ToolError):
            self.call("execute", preview_id=pid)
        self.assertFalse(self.calls)

    def test_power_on_requires_known_protections_and_preview_binds_profile(self):
        self.arm()
        self.w.state["protection"]["ocp_mA"] = None
        with self.assertRaisesRegex(ToolError, "OVP"):
            self.call("preview_output", enabled=True)
        self.w.state["protection"]["ocp_mA"] = 150
        pid = self.call("preview_output", enabled=True)["preview_id"]
        self.w.state["applied"]["voltage_mV"] = 5500
        with self.assertRaisesRegex(ToolError, "applied settings"):
            self.call("execute", preview_id=pid)
        self.assertEqual(self.call("preview_output", enabled=False)["steps"][0]["output"], False)

    def test_stop_and_lost_readback_are_not_retried(self):
        self.arm()
        pid = self.preview()
        self.call("execute", preview_id=pid)
        self.assertEqual(self.call("stop_run", run_id=pid)["status"], "stopping")
        self.w.mcp.finish({"done": 0, "pending": 1, "error": "REPLY_TIMEOUT"}, "")
        outcome = self.call("get_run", run_id=pid)
        self.assertEqual((outcome["status"], outcome["pending_action"], outcome["state_uncertain"]),
                         ("failed", 1, True))
        self.assertEqual(self.call("execute", preview_id=pid), outcome)
        self.assertEqual(len(self.calls), 1)

    def test_detached_and_stale_do_not_return_measurements(self):
        self.w.last_receipt -= 7
        self.assertEqual(self.call("get_status")["state"], {})
        with self.assertRaises(ToolError):
            self.preview()
        self.w.info = {}
        self.assertFalse(self.call("get_status")["connected"])


class WorkerGuardTests(unittest.IsolatedAsyncioTestCase):
    def client(self):
        c = Client(SimpleNamespace(relay_progress=SimpleNamespace(emit=lambda *_: None)))
        c.link = object()
        c.ready = True
        c.info = {"direct_control": True, "device_id": "mock"}
        c.latest = sample()
        c.state_received = time.monotonic()
        c.change = AsyncMock()
        return c

    async def test_context_checked_after_initial_delay_before_first_write(self):
        client = self.client()
        approved = client.latest["state_rev"]
        asyncio.get_running_loop().call_later(0.01, client.latest.update, {"state_rev": approved + 1})
        result = await client.run_relay_sequence(
            "mock", (RelayStep(40, True, None),), Event().is_set,
            guard=lambda current, initial: not initial or current.latest["state_rev"] == approved)
        self.assertEqual(result["error"], "MCP_CONTEXT_CHANGED")
        client.change.assert_not_awaited()

    async def test_link_lost_after_write_keeps_pending_action(self):
        client = self.client()
        client.change.side_effect = DeviceError("REPLY_TIMEOUT")
        result = await client.run_relay_sequence(
            "mock", (RelayStep(0, True, None), RelayStep(0, False, None)), Event().is_set,
            guard=lambda *_: True)
        self.assertEqual(result, {"done": 0, "total": 2, "pending": 1, "error": "REPLY_TIMEOUT"})
        client.change.assert_awaited_once()
