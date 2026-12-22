import asyncio
from io import BytesIO
import json
import sys
import uuid
import tempfile
import time
import unittest
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PySide6.QtWidgets import QApplication

from pc_client.app import Window
from pc_client.connection import Client, DeviceError
from pc_client.mcp_local import LocalMcp, encode, exchange, pipe_name, reply_to, stdio_loop
from pc_client.mcp_server import ToolError, dispatch
from pc_client.relay_sequence import RelayNames, RelayStep, SequenceStore


def sample():
    return {"state_rev": 23, "mode": "off", "measured": {"fresh": True, "current_mA": 0},
            "applied": {"enabled": False, "relay1": False, "relay2": False, "group": 0,
                        "voltage_mV": 5000, "current_mA": 100},
            "protection": {"ovp_mV": 5500, "ocp_mA": 150, "opp_mW": 800}}


def message(method, params=None, *, request_id=1):
    call = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if request_id is not None:
        call["id"] = request_id
    return call


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

    def invoke(self, name, args):
        self.calls.append((name, args))
        return {"ok": True}

    def request(self, method, params=None, **kwargs):
        return reply_to(encode(message(method, params, **kwargs)), "test", self.invoke)

    def test_stdio_discovery_and_notifications_have_no_side_effect(self):
        args = {"name": "get_status"}
        calls = [message("initialize", {"protocolVersion": "2025-11-25"}),
                 message("notifications/initialized", request_id=None),
                 message("tools/list"), message("tools/call", args, request_id=None),
                 message("tools/call", args)]
        output = BytesIO()
        self.assertEqual(stdio_loop(BytesIO(b"".join(encode(m) + b"\n" for m in calls)), output,
                         lambda raw: encode(reply_to(raw, "test", self.invoke))), 0)
        init, listed, status = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(init["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual(len(listed["result"]["tools"]), 8)
        self.assertEqual(status["result"]["structuredContent"], {"ok": True})
        self.assertEqual(self.calls, [("get_status", {})])

    def test_no_coercion_or_generic_command(self):
        for args in [{"name": "preview_output", "arguments": {"enabled": 1}},
                     {"name": "preview_relay", "arguments": {"channel": 1, "enabled": True}},
                     {"name": "call", "arguments": {"op": "set_output"}}]:
            self.assertEqual(self.request("tools/call", args)["error"]["code"], -32602)
        self.assertFalse(self.calls)

    def test_dup_json_and_boolean_ids_are_rejected(self):
        raw = b'{"jsonrpc":"2.0","id":1,"method":"tools/list","method":"ping"}'
        self.assertEqual(reply_to(raw, "test", None)["error"]["code"], -32700)
        self.assertEqual(dispatch(message("ping", request_id=True), "test", None)["error"]["code"],
                         -32600)

    def test_offline_command_is_not_replayed_and_stdin_size_is_bounded(self):
        submitted = []
        def fail(raw):
            submitted.append(raw)
            raise TimeoutError()
        request = encode(message("tools/call", {"name": "execute", "arguments": {"preview_id": "a"*24}}))
        output = BytesIO()
        self.assertEqual(stdio_loop(BytesIO(request + b"\n"), output, fail), 0)
        self.assertEqual(submitted, [request])
        self.assertIn(b"do not replay", output.getvalue())
        self.assertEqual(stdio_loop(BytesIO(b"x" * 9000 + b"\n"), output, fail), 1)
        self.assertEqual(submitted, [request])

    @unittest.skipUnless(sys.platform == "win32", "Windows named pipe")
    def test_pipe_exchange_no_tcp_and_single_owner_instance(self):
        from unittest.mock import patch
        from win32security import DACL_SECURITY_INFORMATION, GetSecurityInfo, SE_KERNEL_OBJECT
        name = pipe_name() + "-test-" + uuid.uuid4().hex
        with patch("socket.socket", side_effect=AssertionError("MCP must not open a TCP listener")):
            server = LocalMcp("test", self.invoke, name=name)
            try:
                with self.assertRaises(OSError):
                    LocalMcp("test", self.invoke, name=name)
                dacl = GetSecurityInfo(server.handle, SE_KERNEL_OBJECT,
                                       DACL_SECURITY_INFORMATION).GetSecurityDescriptorDacl()
                self.assertEqual(dacl.GetAceCount(), 1)
                self.assertEqual(json.loads(exchange(encode(message("ping")), name=name))["result"], {})
                self.assertEqual(json.loads(exchange(encode(message("tools/call", {"name": "get_status"})),
                                                     name=name))["result"]["structuredContent"], {"ok": True})
                self.assertEqual(self.calls, [("get_status", {})])
            finally:
                server.close()
                server.thread.join(2)
        self.assertFalse(server.thread.is_alive())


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
        if sys.platform == "win32":
            w.mcp.start("test", name=pipe_name() + "-test-" + uuid.uuid4().hex)
        else:
            # Exercise platform-independent GUI authorization without a Windows transport.
            w.mcp.server = SimpleNamespace(close=lambda: None)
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

    @unittest.skipUnless(sys.platform == "win32", "Windows named pipe")
    def test_pipe_request_runs_on_ui_and_reads_live_status(self):
        result = []
        def read():
            raw = encode(message("tools/call", {"name": "get_status"}))
            result.append(json.loads(exchange(raw, name=self.w.mcp.server.name)))
        Thread(target=read, daemon=True).start()
        deadline = time.monotonic() + 5
        while not result and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.002)
        self.assertTrue(result)
        status = result[0]["result"]["structuredContent"]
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

    def test_status_invalidated_before_gui_disconnect_notification(self):
        client = self.w.worker.client
        self.assertTrue(self.call("get_status")["fresh"])
        for key, value in (("ready", False), ("link", None), ("closing", True),
                           ("lost_link", client.link), ("recovery_task", object()),
                           ("info", {"device_id": "replacement"})):
            with self.subTest(key=key), patch.object(client, key, value):
                status = self.call("get_status")
                self.assertFalse(status["connected"])
                self.assertFalse(status["fresh"])
                self.assertFalse(status["control_enabled"])
                self.assertEqual(status["state"], {})

    def test_telemetry_can_be_fresh_while_controls_await_readback(self):
        self.arm()
        pid = self.preview()
        self.w.worker.client.unanswered_ble_request = 12
        status = self.call("get_status")
        self.assertTrue(status["fresh"])
        self.assertTrue(status["device_busy"])
        with self.assertRaisesRegex(ToolError, "readback"):
            self.call("execute", preview_id=pid)
        self.assertFalse(self.calls)
        off = self.call("preview_output", enabled=False)
        self.call("execute", preview_id=off["preview_id"])
        self.assertIs(self.calls[0][0][0].output, False)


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
