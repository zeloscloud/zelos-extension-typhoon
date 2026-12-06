"""Shared helpers: an in-process stand-in for Control Center (real ZeroMQ sockets, driven
through the real Typhoon HIL API stub), and a client run as `serve` runs it, its rows
recorded."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
import threading
import time
from collections.abc import AsyncIterator
from typing import Any

# Before the first import of the Typhoon HIL API package, which writes its
# settings.conf under the user's config directory: tests stay out of the real one.
os.environ["XDG_CONFIG_HOME"] = os.environ["APPDATA"] = tempfile.mkdtemp(prefix="typhoon-api-")

import pytest  # noqa: E402
import zelos_sdk  # noqa: E402
import zmq  # noqa: E402

from zelos_extension_typhoon import actions  # noqa: E402
from zelos_extension_typhoon.client import TyphoonClient, TyphoonRunner  # noqa: E402
from zelos_extension_typhoon.link import ANNOUNCEMENT_HEADER, ThccLink  # noqa: E402

#: Announcement range of the stand-in, away from a real Control Center's 50000-50100.
PORTS = (51340, 51343)

MODEL = r"C:\Users\dev\models\induction machine\im_open_loop.cpd"
# Names as Control Center 2026.4 lists them for a shipped induction machine example.
ANALOG = {
    "Ia": 3.5,
    "Speed": 844.0,
    "machine 1.mechanical speed": 88.38,
    "machine 1.Stator.i_a": 3.25,
    "HIL0 analog input 1": 0.0,
}
DIGITAL = {
    "3ph_inverter 1.Phase A.PWM_Modulator.BOT_1": 1,
    "HIL0 Capture/Scope Trigger": 0,
    "HIL0 Capture or Scope Trigger": 1,
}
# As `get_model_variables` gives them: SCADA inputs carry a range and a default.
VARIABLES = {
    "Vgrid.rms": {
        "att_value_type": "float",
        "att_access_rights": "read_write",
        "att_hil_device": 0,
    },
    "Frequency": {
        "att_value_type": "float",
        "att_access_rights": "read_write",
        "att_hil_device": 0,
        "att_allowed_value_range": [0.0, 100.0],
        "att_default_value": 0.0,
    },
    "Vgrid.use_harmonics": {
        "att_value_type": "boolean",
        "att_access_rights": "read_write",
        "att_hil_device": 0,
    },
    "Cdc": {
        "att_value_type": "float",
        "att_access_rights": "read_only",
        "att_hil_device": 0,
        "att_streaming_signal": False,
    },
    "output.hil0.ao1.signal": {
        "att_value_type": "string",
        "att_access_rights": "read_write",
        "att_hil_device": 0,
    },
}
VARIABLE_VALUES = {
    "Vgrid.rms": 230.0,
    "Frequency": 40.0,
    "Vgrid.use_harmonics": False,
    "Cdc": 94.9,
    "output.hil0.ao1.signal": "const_0V",
}

NO_MODEL = "<font color=red>[ERROR] Model was not loaded. Command ignored!</font>"


class FakeControlCenter:
    """Answers as Control Center 2026.4 does: every reply JSON-RPC 2.0 with `result` and,
    when it has something to say, `warnings` (never `error` for a known method).

    Tests switch `loaded`, `running`, `stalled`, `latency`, `slow`, `model`, `analog`
    and `digital` while it serves, and name a method in `fail_once` to get one `error`
    reply; `calls` is every method it received, `variables` what `model_write` set.
    """

    def __init__(self, loaded: bool = True, running: bool = True) -> None:
        self.loaded = loaded
        self.running = running
        self.stalled = False  # announcing, not answering: as during a script's model load
        self.latency = 0.0  # seconds per call
        self.slow: dict[str, float] = {}  # seconds for one method, over `latency`
        self.variables: dict[str, Any] = dict(VARIABLE_VALUES)
        self.fail_once = ""
        self.refuse = ""  # a method answered with an `error` every time
        self.model = MODEL
        self.analog: dict[str, float] = dict(ANALOG)
        self.digital: dict[str, int] = dict(DIGITAL)
        self.calls: list[str] = []
        self.port = 0  # HIL API port, new on every start
        self._started = time.monotonic()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        assert self._ready.wait(5.0)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(5.0)

    def _answer(self, method: str, params: dict[str, Any]) -> tuple[Any, list[str]]:
        lists = {"get_analog_signals": self.analog, "get_digital_signals": self.digital}
        reads = {"read_analog_signals": self.analog, "read_digital_signals": self.digital}
        if method in ("get_model_variables", "model_read", "model_write"):
            return self._variable(method, params), []
        if not self.loaded:
            return ([] if method in lists else None), [NO_MODEL]
        if method in lists:
            return [list(lists[method])], []  # grouped per device; one device
        if method in reads:
            values = reads[method]
            for name in params["signals"]:
                if name not in values:
                    return None, [
                        f"<font color=orange>[WARNING] Unable to find '{name}' signal. "
                        "Command ignored!</font>"
                    ]
            return [values[n] for n in params["signals"]], []
        simple = {
            "is_simulation_running": self.running,
            "get_model_file_path": self.model,
            "get_sim_time": (time.monotonic() - self._started) * 0.06 if self.running else 0.0,
            "get_sim_step": 5e-07,
            "get_hw_info": ["HIL101", 0, "Pro 1", "2026-10-29"],
        }
        return simple[method], []

    def _variable(self, method: str, params: dict[str, Any]) -> Any:
        """Model variable calls answer a refusal with an `error`, these texts."""
        name = params.get("model_variable")
        if not self.loaded:
            raise LookupError(
                {
                    "get_model_variables": "Cannot get Properties description because Model "
                    "is not loaded!",
                    "model_read": f"Cannot read '{name}' variable because Model is not loaded!",
                    "model_write": f"Cannot change '{name}' Model variable because Model is "
                    "not loaded!",
                }[method]
            )
        if method == "get_model_variables":
            return VARIABLES
        if name not in self.variables:
            raise LookupError(f"Model variable '{name}' cannot be found in loaded Model.")
        if method == "model_read":
            return self.variables[name]
        if VARIABLES[name]["att_access_rights"] == "read_only":
            raise LookupError(f"Model variable '{name}' is read only and cannot be changed!")
        value, bounds = params["new_value"], VARIABLES[name].get("att_allowed_value_range")
        if bounds and not bounds[0] <= value <= bounds[1]:
            raise LookupError(f"Model variable value must be in the range: {bounds}")
        if name.endswith(".signal") and value not in self.analog:
            raise LookupError(
                f"Model variable '{name}' cannot be changed because '{value}' analog signal "
                "cannot be found!"
            )
        self.variables[name] = value  # NaN and all, as Control Center does
        return None

    def _serve(self) -> None:
        ctx = zmq.Context()
        rep = ctx.socket(zmq.REP)
        pub = ctx.socket(zmq.PUB)
        for sock in (rep, pub):
            sock.setsockopt(zmq.LINGER, 0)
        port = self.port = rep.bind_to_random_port("tcp://127.0.0.1")
        pub.bind_to_random_port("tcp://127.0.0.1", min_port=PORTS[0], max_port=PORTS[1] + 1)
        announcement = {
            "result": [
                ANNOUNCEMENT_HEADER,
                "2026.4",
                {"sch_api": {"server_rep_port": 1}, "hil_api": {"server_rep_port": port}},
            ]
        }
        self._ready.set()
        announce_at = 0.0
        try:
            while not self._stop.is_set():
                if time.monotonic() >= announce_at:
                    pub.send_json(announcement)
                    announce_at = time.monotonic() + 0.1
                if self.stalled:  # requests pile up unanswered
                    time.sleep(0.02)
                    continue
                if not rep.poll(20):
                    continue
                request = rep.recv_json()
                method = request["method"]
                self.calls.append(method)
                time.sleep(self.slow.get(method, self.latency))
                reply: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "id": request["id"]}
                try:
                    if method == self.fail_once:
                        self.fail_once = ""
                        raise KeyError(method)
                    if method == self.refuse:
                        raise KeyError(method)
                    result, warned = self._answer(method, request.get("params") or {})
                    reply["result"] = result
                    if warned:
                        reply["warnings"] = warned
                except KeyError:
                    reply["error"] = {"code": -32000, "message": f"<b>{method}</b> failed"}
                except LookupError as e:
                    reply["error"] = {"code": -32000, "message": str(e)}
                rep.send_string(json.dumps(reply))
        finally:
            rep.close()
            pub.close()
            ctx.term()


@pytest.fixture
def control_center():
    """Starts stand-ins on request and stops them all afterwards."""
    started: list[FakeControlCenter] = []

    def start(**kwargs: Any) -> FakeControlCenter:
        started.append(FakeControlCenter(**kwargs))
        return started[-1]

    yield start
    for fake in started:
        fake.stop()


def thcc_client(**kwargs: Any) -> TyphoonClient:
    """A client on the real link, pointed at the stand-in's announcement range."""
    kwargs.setdefault("poll_interval", 0.02)
    kwargs.setdefault("timeout", 1.0)
    kwargs.setdefault("retry_interval", 0.1)
    link = ThccLink(timeout=kwargs["timeout"], ports=PORTS, probe_timeout=0.5)
    return TyphoonClient(link=link, **kwargs)


class Rows:
    """Every row the client logs after this wraps it: (event, time_ns or None, fields)."""

    def __init__(self, client: TyphoonClient) -> None:
        self.rows: list[tuple[str, int | None, dict[str, Any]]] = []
        self.segments = 1
        declare, rotate = client._declare, client._rotate_source

        def declared(name: str, fields: Any) -> None:
            declare(name, fields)
            client._trace_events[name] = self._wrap(name, client._trace_events[name])

        def rotated() -> None:
            rotate()
            self.segments += 1
            for name, event in list(client._trace_events.items()):
                client._trace_events[name] = self._wrap(name, event)

        client._declare = declared  # type: ignore[method-assign]
        client._rotate_source = rotated  # type: ignore[method-assign]
        for name, event in list(client._trace_events.items()):
            client._trace_events[name] = self._wrap(name, event)

    def _wrap(self, name: str, event: Any) -> Any:
        rows = self.rows

        class Event:
            def log(self, **fields: Any) -> None:
                rows.append((name, None, fields))
                event.log(**fields)

            def log_at(self, stamp: int, **fields: Any) -> None:
                rows.append((name, stamp, fields))
                event.log_at(stamp, **fields)

        return Event()

    def of(self, event: str, field: str) -> list[tuple[int | None, Any]]:
        return [(t, f[field]) for e, t, f in self.rows if e == event and field in f]


@contextlib.asynccontextmanager
async def running(client: TyphoonClient) -> AsyncIterator[tuple[TyphoonRunner, Rows]]:
    """`client` started on a fresh source and run in a runner, as `serve` does; stopped on exit."""
    client.start(zelos_sdk.TraceSource("Typhoon"), None)
    rows = Rows(client)
    runner = TyphoonRunner(client)
    actions.set_client(client)
    task = asyncio.create_task(runner.run_async())
    try:
        yield runner, rows
    finally:
        actions.set_client(None)
        runner.stop()
        await asyncio.wait_for(task, 10.0)


async def wait_until(predicate: Any, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"Condition not met within {timeout}s")
        await asyncio.sleep(0.02)
