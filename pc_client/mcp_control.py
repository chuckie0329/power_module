"""Route authenticated MCP requests through the UI and existing device worker."""
from collections import OrderedDict
from concurrent.futures import Future, TimeoutError
from dataclasses import dataclass
import secrets
import time

from PySide6.QtCore import QObject, Signal, Slot

from pc_client.mcp_local import LocalMcp
from pc_client.mcp_server import ToolError
from pc_client.relay_sequence import RelayStep, output_profile, resolve_steps

PREVIEW_SECONDS = 45
MAX_PLANS = 32
MAX_RUNS = 64
MAX_SEQUENCE_MS = 300_000


def protections(state):
    data = state.get("protection", {})
    return tuple(data.get(key) for key in ("ovp_mV", "ocp_mA", "opp_mW"))


def basis(state):
    applied = state.get("applied", {})
    return (state.get("state_rev"), output_profile(state), protections(state),
            applied.get("enabled"), applied.get("relay1"), applied.get("relay2"), state.get("mode"))


def connection_key(client):
    return client.link, client.client_id, client.relay_epoch, client.info.get("device_id")


def step_description(step):
    return {"wait_ms": step.wait_ms, "output": step.output,
            "relays": [{"channel": f"K{k}", "enabled": v} for k in step.order
                       if (v := step.k1 if k == 1 else step.k2) is not None]}


@dataclass(frozen=True, slots=True)
class Plan:
    kind: str
    name: str | None
    expires: float
    connection: tuple
    config: object
    state: tuple
    steps: tuple


class McpControl(QObject):
    request = Signal(object, object, str, dict)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.server = None
        self.closing_thread = None
        self.generation = None
        # A grant belongs to this window only. Never persist it across launches.
        self.authorized_device = None
        self.arm_key = None
        self.plans = OrderedDict()
        self.runs = OrderedDict()
        self.active = None
        self.request.connect(self._dispatch)

    def start(self, version, *, name=None):
        if self.server is not None:
            return
        generation = object()

        def invoke(name, args):
            result = Future()
            self.request.emit(generation, result, name, args)
            try:
                return result.result(timeout=3)
            except TimeoutError as error:
                if result.cancel():
                    raise ToolError("Desktop did not accept the request; nothing started.") from error
                raise ToolError("Desktop response timed out; for execute, check get_run using the same preview_id.") from error

        self.server = LocalMcp(version, invoke, name=name)
        self.closing_thread = None
        self.generation = generation
        self.tick()

    def shutdown(self, *, keep_authorization=False):
        if (server := self.server) is not None:
            self.generation = self.server = None
            self.closing_thread = server.thread
            server.close()
        if not keep_authorization:
            self.authorized_device = None
        self.invalidate()

    @Slot(object, object, str, dict)
    def _dispatch(self, generation, result, name, args):
        if not result.set_running_or_notify_cancel():
            return
        try:
            if generation is not self.generation or self.server is None:
                raise ToolError("MCP service was stopped.")
            result.set_result(self.call(name, args))
        except Exception as error:
            result.set_exception(error)

    def arm(self):
        key = self.ready_key()
        if self.server is None or not key[3]:
            raise ToolError("MCP service/device is not ready.")
        self.authorized_device = key[3]
        self.plans.clear()
        self.arm_key = key

    def revoke(self):
        self.authorized_device = None
        self.invalidate()

    def invalidate(self):
        """Discard connection-bound actions without forgetting the user's device."""
        self.arm_key = None
        self.plans.clear()
        if self.active is not None:
            self.window.cancel_relay_sequence()

    def armed(self):
        return self.arm_key is not None and self.arm_key == connection_key(self.window.worker.client)

    def tick(self):
        w = self.window
        key = None
        if (self.server is not None and self.authorized_device and not w.pc_handoff
                and not w.exit_requested and not w.jobs.intersection(("disconnect", "固件升级"))
                and self.connected() and not w.worker.client.updating):
            current = connection_key(w.worker.client)
            if current[3] == self.authorized_device == w.info.get("device_id"):
                key = current
        if self.arm_key != key:
            self.invalidate()
            self.arm_key = key

    def connected(self):
        w = self.window
        client = w.worker.client
        # The GUI's disconnect signal can lag transport teardown by several seconds.
        return (bool(w.info) and not w.ble_recovering and client.ready
                and client.link is not None and client.link is not client.lost_link
                and not client.closing and not client.recovery_task
                and client.info.get("device_id") == w.info.get("device_id"))

    def ready_key(self):
        w = self.window
        client = w.worker.client
        if w.ble_recovering:
            raise ToolError("BLE is reconnecting.")
        if problem := w.relay_sequence_blocker():
            raise ToolError(problem)
        key = connection_key(client)
        if not self.connected() or client.updating or client.diagnosing:
            raise ToolError("Device connection has changed.")
        return key

    def status(self):
        w = self.window
        self.tick()
        client = w.worker.client
        connected = self.connected()
        fresh = (connected and time.monotonic() - min(w.last_receipt, client.state_received) < 6
                 and w.state.get("measured", {}).get("fresh") is True)
        return {"connected": connected, "fresh": fresh, "device_id": w.info.get("device_id") if connected else None,
                "firmware": w.info.get("firmware") if connected else None,
                "transport": w.kind if connected else None,
                "control_enabled": connected and self.armed(),
                "device_busy": bool(w.jobs) or w.pc_handoff or client.unanswered_ble_request is not None,
                "relay_bindings": dict(zip(("K1", "K2"), w.relay_names.bindings)),
                "state": {key: w.state[key] for key in ("state_rev", "mode", "applied", "measured", "protection", "fault")
                          if fresh and key in w.state}}

    def preview(self, kind, args):
        w = self.window
        key = self.ready_key()
        name = args.get("name")
        now = time.monotonic()
        if w.relay_names_error and kind in ("preview_relay", "preview_sequence"):
            raise ToolError("Local relay bindings are invalid; check desktop settings.")
        try:
            if kind == "preview_sequence":
                if name not in w.sequence_store.names():
                    raise ValueError("Select an exact saved sequence name from list_sequences.")
                steps = w.sequence_store.load(name)
            elif kind == "preview_relay":
                steps = (RelayStep(0, None, None, named=((name, args["enabled"]),)),)
            else:
                steps = (RelayStep(0, None, None, args["enabled"]),)
            steps = resolve_steps(steps, w.relay_names)
        except (ValueError, OSError, RecursionError) as error:
            raise ToolError(f"Cannot preview: {error}") from error
        if sum(step.wait_ms for step in steps) > MAX_SEQUENCE_MS:
            raise ToolError("MCP sequences are limited to five minutes of programmed waits.")
        state = basis(w.state)
        if type(state[0]) is not int or any(type(value) is not bool for value in state[3:6]):
            raise ToolError("No confirmed output/relay state.")
        if any(step.output is True for step in steps):
            if state[1] is None or any(type(v) is not int or v <= 0 for v in state[2]):
                raise ToolError("Output ON requires confirmed setpoint, OVP, OCP and OPP.")
        plan_id = secrets.token_urlsafe(18)
        self.plans[plan_id] = Plan(kind, name, now + PREVIEW_SECONDS, key, w.relay_names, state, steps)
        while len(self.plans) > MAX_PLANS:
            self.plans.popitem(last=False)
        return {"preview_id": plan_id, "expires_in_s": PREVIEW_SECONDS, "device_id": key[3],
                "relay_bindings": dict(zip(("K1", "K2"), w.relay_names.bindings)), "steps": list(map(step_description, steps)),
                "group_voltage_mV_current_mA": state[1], "ovp_mV_ocp_mA_opp_mW": state[2],
                "before": dict(zip(("output", "K1", "K2"), state[3:6])), "control_enabled": self.armed()}

    def execute(self, plan_id):
        w = self.window
        if plan_id in self.runs:
            return dict(self.runs[plan_id])
        plan = self.plans.get(plan_id)
        if plan is None or plan.expires <= time.monotonic():
            raise ToolError("Preview missing or expired. Nothing started by this call.")
        if not self.armed():
            raise ToolError("Enable hardware control for this device in the desktop MCP menu, then preview again.")
        if self.ready_key() != plan.connection or basis(w.state) != plan.state or w.relay_names != plan.config:
            self.plans.pop(plan_id, None)
            raise ToolError("Connection, bindings or applied settings changed. Preview again.")
        if (w.worker.client.unanswered_ble_request is not None
                and not (plan.kind == "preview_output" and plan.steps[0].output is False)):
            self.plans.pop(plan_id, None)
            raise ToolError("Waiting for BLE command readback. Preview again after confirmation.")
        if plan.kind == "preview_sequence":
            try:
                current = resolve_steps(w.sequence_store.load(plan.name), w.relay_names)
            except (ValueError, OSError, RecursionError) as error:
                raise ToolError("Saved sequence changed or is unavailable.") from error
            if current != plan.steps:
                self.plans.pop(plan_id, None)
                raise ToolError("Saved sequence changed. Preview again.")
        self.plans.pop(plan_id)
        self.active = plan_id
        record = self.runs[plan_id] = {"run_id": plan_id, "status": "running", "completed_steps": 0,
                                       "total_steps": len(plan.steps), "pending_action": None}
        while len(self.runs) > MAX_RUNS:
            self.runs.popitem(last=False)
        authorization = self.arm_key

        def guard(client, initial):
            # On the device loop: recheck the link and initial readback just before
            # the first action; retain protection/setpoint throughout the run.
            current = basis(client.latest)
            # Revoking then re-enabling on the same link must not revive this run.
            return (self.arm_key is authorization and connection_key(client) == plan.connection
                    and (current[1:3] == plan.state[1:3])
                    and (not initial or current == plan.state))

        if not w.start_relay_sequence(plan.steps, guard=guard):
            self.finish({}, "RELAY_NOT_READY")
        return dict(record)

    def progress(self, index):
        if self.active is not None:
            record = self.runs[self.active]
            record["completed_steps"] = index - 1
            record["current_step"] = index

    def finish(self, result, error):
        if self.active is not None:
            record = self.runs[self.active]
            problem = error or result.get("error")
            record.update(status=("stopped" if problem == "RELAY_STOPPED" else
                                  "failed" if problem else "completed"),
                          completed_steps=result.get("done", record["completed_steps"]),
                          pending_action=result.get("pending"),
                          state_uncertain=bool(error or result.get("pending") is not None))
            if problem:
                record["error"] = problem
            record.pop("current_step", None)
            self.active = None

    def call(self, name, args):
        self.tick()
        if name == "get_status":
            return self.status()
        if name == "list_sequences":
            try:
                return {"names": self.window.sequence_store.names()}
            except OSError as error:
                raise ToolError("Cannot list the local sequence directory.") from error
        if name in ("preview_relay", "preview_output", "preview_sequence"):
            return self.preview(name, args)
        if name == "execute":
            return self.execute(args["preview_id"])
        run_id = args["run_id"]
        if run_id not in self.runs:
            raise ToolError("Unknown run_id. Do not replay an uncertain action; inspect device state.")
        if name == "stop_run" and run_id == self.active:
            self.window.cancel_relay_sequence()
            self.runs[run_id]["status"] = "stopping"
        return dict(self.runs[run_id])
