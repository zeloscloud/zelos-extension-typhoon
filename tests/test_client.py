"""The client end to end against the stand-in Control Center, through the real link and
the real Typhoon HIL API stub: tracing, model changes, call economy, recovery, shutdown.
Plus one run on the demo model."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import Counter
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest
from zelos_sdk.actions import ActionExecutionError, ValidationError

from tests.conftest import PORTS, running, thcc_client, wait_until
from zelos_extension_typhoon import actions
from zelos_extension_typhoon import model as mdl
from zelos_extension_typhoon.cli import app
from zelos_extension_typhoon.client import NotSent, TyphoonClient
from zelos_extension_typhoon.demo import DemoLink, DemoModel
from zelos_extension_typhoon.link import READ_METHODS, ThccLink
from zelos_extension_typhoon.model import HEALTH_EVENT, State

PWM = "3ph_inverter 1/Phase A/PWM_Modulator"


def health(rows) -> dict:
    return next(f for e, _, f in reversed(rows.rows) if e == HEALTH_EVENT)


async def test_traces_signals_and_health_within_the_call_budget(control_center):
    fake = control_center()
    client = thcc_client()
    started = time.monotonic()
    async with running(client) as (_, rows):
        await wait_until(lambda: len(rows.of("machine 1/Stator", "i_a")) >= 10, 10.0)
        assert rows.of("signals", "Ia")[-1][1] == 3.5
        assert rows.of("machine 1", "mechanical speed")[-1][1] == 88.38
        assert rows.of("signals", "HIL0 Capture_Scope Trigger")[-1][1] == 0
        assert rows.of("signals", "HIL0 Capture or Scope Trigger")[-1][1] == 1
        bot = rows.of(PWM, "BOT_1")[-1]
        assert bot[1] == 1 and isinstance(bot[1], int)  # digital stays an integer
        # Host time, one stamp per poll across every event.
        stamps = [t for t, _ in rows.of("signals", "Ia")]
        assert stamps == sorted(stamps) and abs(stamps[-1] - time.time_ns()) < 5e9
        assert bot[0] in stamps
        await wait_until(lambda: health(rows)["sim_time"] > 0, 5.0)
        assert health(rows) | {"polls": 0, "poll_ms": 0, "poll_rate": 0, "sim_time": 0} == {
            "connected": True,
            "state": "running",
            "model": "im_open_loop.cpd",
            "signals": 8,
            "polls": 0,
            "errors": 0,
            "poll_ms": 0,
            "poll_rate": 0,
            "sim_time": 0,
            "last_error": "",
        }
        status = await asyncio.to_thread(actions.get_status)
        assert (status["control_center_version"], status["device"]) == ("2026.4", "HIL101")
        assert (status["analog_signals"], status["digital_signals"]) == (5, 3)
        listed = await asyncio.to_thread(actions.list_signals, "machine 1.*")
        assert listed["signals"][1] == {
            "name": "machine 1.Stator.i_a",
            "kind": "analog",
            "device": 0,
            "event": "machine 1/Stator",
            "field": "i_a",
        }
        read = await asyncio.to_thread(
            actions.read_signals, ["Speed", "HIL0 Capture or Scope Trigger"]
        )
        assert [(s["kind"], s["value"]) for s in read["signals"]] == [
            ("analog", 844.0),
            ("digital", 1),
        ]
        with pytest.raises(ValueError, match="Unknown signal"):
            await asyncio.to_thread(actions.read_signals, ["Nope"])
        # Model variables: listed and read on request only, never polled.
        listed = await asyncio.to_thread(actions.list_variables, "Freq*")
        assert listed["variables"] == [
            {
                "name": "Frequency",
                "value_type": "float",
                "access_rights": "read_write",
                "hil_device": 0,
                "allowed_value_range": [0.0, 100.0],
                "default_value": 0.0,
            }
        ]
        read = await asyncio.to_thread(actions.read_variables, ["Vgrid.rms", "Frequency"])
        assert [v["value"] for v in read["variables"]] == [230.0, 40.0]
        with pytest.raises(ValueError, match="'Nope' cannot be found"):
            await asyncio.to_thread(actions.read_variables, ["Nope"])
        # Anything but a read is refused before it is sent.
        for method in ("start_simulation", "load_model", "model_write"):
            with pytest.raises(PermissionError):
                await asyncio.to_thread(client.submit, lambda link, m=method: link.call(m))
    calls = Counter(fake.calls)
    assert set(calls) <= READ_METHODS
    # Described once; a poll is one read per kind (plus the action's, and one cut
    # short by the stop); state and simulation time once a second.
    for method in (
        "get_model_file_path",
        "get_hw_info",
        "get_sim_step",
        "get_analog_signals",
        "get_digital_signals",
    ):
        assert calls[method] == 1, method
    assert (calls["get_model_variables"], calls["model_read"]) == (1, 3)
    assert calls["read_analog_signals"] <= client._poll_count + 2
    assert calls["read_digital_signals"] <= client._poll_count + 2
    ticks = time.monotonic() - started + 2
    assert calls["is_simulation_running"] <= ticks and calls["get_sim_time"] <= ticks


async def test_no_model_is_a_state_then_a_model_is_loaded(control_center, caplog):
    fake = control_center(loaded=False)
    client = thcc_client(include=["machine 1.*"])
    async with running(client) as (_, rows):
        await wait_until(lambda: client.state is State.NO_MODEL, 10.0)
        await asyncio.sleep(1.2)  # a health read passes with no model
        assert (health(rows)["connected"], health(rows)["state"]) == (True, "no_model")
        # Control Center warns on every call here: not a failure, and not logged.
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
        assert client.status()["errors"] == 0 and client.last_error is None
        assert set(fake.calls) == {"is_simulation_running"}
        # The model loads, and its first description fails: tried again, then traced.
        fake.fail_once = "get_analog_signals"
        fake.loaded = True
        await wait_until(lambda: len(rows.of("machine 1", "mechanical speed")) >= 3, 10.0)
        assert health(rows)["signals"] == 2
        assert health(rows)["last_error"] == "get_analog_signals: get_analog_signals failed"
        # Unloaded while polling: a refused read or, as here, an error reply; still
        # not a failure.
        fake.fail_once = "read_analog_signals"
        fake.loaded = False
        await wait_until(lambda: client.state is State.NO_MODEL, 10.0)
        assert client.status()["errors"] == 1
        assert fake.fail_once == ""  # the error reply was given
        assert not any("read_analog_signals" in r.getMessage() for r in caplog.records)
    # Nothing digital is selected: that call is never made.
    assert "read_digital_signals" not in fake.calls


async def test_model_swapped_while_running_is_described_again(control_center):
    """Unseen by the state read, the swap shows as a refused batch: Control Center's
    own text is the error, and the signal list is read again."""
    fake = control_center()
    client = thcc_client()
    async with running(client) as (_, rows):
        await wait_until(lambda: client._poll_count >= 3, 10.0)
        fake.model = r"C:\Users\dev\models\rebuilt.cpd"
        fake.analog = {("Ia filtered" if n == "Ia" else n): v for n, v in fake.analog.items()}
        await wait_until(lambda: len(rows.of("signals", "Ia filtered")) >= 3, 10.0)
        assert client.last_error == "[WARNING] Unable to find 'Ia' signal. Command ignored!"
        assert client.status()["errors"] == 1
        assert health(rows)["model"] == "rebuilt.cpd"
        assert rows.segments == 2  # a declared event gained a field: new segment
        assert fake.calls.count("get_analog_signals") == 2


async def test_stopped_model_swapped_is_described_again(control_center, caplog):
    fake = control_center(running=False)
    client = thcc_client()
    async with running(client) as (_, rows):
        await wait_until(lambda: len(rows.of("signals", "Ia")) >= 3, 10.0)  # reads answer
        assert (health(rows)["state"], health(rows)["sim_time"]) == ("stopped", 0.0)
        fake.model = r"C:\Users\dev\models\other.cpd"
        # `VDC` differs from `Vdc` only in case, which a trace cannot hold: renamed.
        fake.analog = {**fake.analog, "Vdc": 600.0, "VDC": 601.0}
        fake.digital = {**fake.digital, "Vdc": 1}  # a name both kinds hold: both traced
        await wait_until(lambda: rows.of("signals", "Vdc") and rows.of("signals", "Vdc_3"), 10.0)
        assert [rows.of("signals", f)[-1][1] for f in ("Vdc", "VDC_2", "Vdc_3")] == [
            600.0,
            601.0,
            1,
        ]
        assert actions.list_signals("Vdc")["count"] == 2
        assert health(rows)["model"] == "other.cpd" and client.status()["errors"] == 0
        # Closed from HIL SCADA: the simulation time read errors just before the
        # state says the model is gone. Not a failure.
        fake.fail_once = "get_sim_time"
        await wait_until(lambda: fake.fail_once == "", 5.0)
        fake.loaded = False
        await wait_until(lambda: client.state is State.NO_MODEL, 10.0)
        assert client.status()["errors"] == 0
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_a_refused_event_does_not_stop_the_next_model(control_center, monkeypatch):
    """Whatever makes the trace refuse a model's events (here: two names that differ only
    in case, left as they are), the model loaded after it is traced."""
    real = mdl.to_signals

    def as_listed(*lists):
        return [replace(s, field="IA") if s.name == "IA" else s for s in real(*lists)]

    monkeypatch.setattr(mdl, "to_signals", as_listed)
    fake = control_center(running=False)
    client = thcc_client()
    async with running(client) as (_, rows):
        await wait_until(lambda: len(rows.of("signals", "Ia")) >= 3, 10.0)
        fake.model, good = r"C:\Users\dev\models\refused.cpd", dict(fake.analog)
        fake.analog = {**good, "IA": 1.0}
        await wait_until(lambda: "differ only in case" in (client.last_error or ""), 10.0)
        fake.model, fake.analog = r"C:\Users\dev\models\next.cpd", {**good, "Vdc": 600.0}
        await wait_until(lambda: len(rows.of("signals", "Vdc")) >= 3, 15.0)
        assert health(rows)["model"] == "next.cpd"
        assert client.status()["traced_signals"] == len(fake.analog) + len(fake.digital)


async def test_no_simulation_time_does_not_stop_the_trace(control_center, caplog):
    """A Control Center that keeps refusing the simulation time is traced without it."""
    fake = control_center()
    fake.refuse = "get_sim_time"
    client = thcc_client()
    async with running(client) as (_, rows):
        await wait_until(lambda: len(rows.of("signals", "Ia")) >= 3, 10.0)
        asked = fake.calls.count("get_sim_time")
        await asyncio.sleep(1.2)
        assert fake.calls.count("get_sim_time") == asked == 3
        assert health(rows)["connected"] is True and math.isnan(health(rows)["sim_time"])
    assert sum("No simulation time" in r.getMessage() for r in caplog.records) == 1


async def test_control_center_closed_then_started_again(control_center):
    """Starts with nothing running: waits, attaches when Control Center appears, reports
    its loss, attaches again on its new port, and stops at once while listening."""
    client = thcc_client(timeout=0.5)
    async with running(client) as (runner, rows):
        await wait_until(lambda: rows.of(HEALTH_EVENT, "connected"), 10.0)
        assert health(rows)["connected"] is False
        assert health(rows)["last_error"] == "Control Center is not running on this computer"
        first = control_center()
        await wait_until(lambda: len(rows.of("signals", "Ia")) >= 3, 10.0)
        first.stop()
        await wait_until(lambda: health(rows)["connected"] is False, 10.0)
        assert health(rows)["state"] == "disconnected"
        seen = len(rows.of("signals", "Ia"))
        second = control_center()
        assert second.port != first.port
        await wait_until(lambda: len(rows.of("signals", "Ia")) > seen + 3, 10.0)
        assert health(rows)["connected"] is True
        second.stop()
        await wait_until(lambda: health(rows)["connected"] is False, 10.0)
        await asyncio.sleep(0.3)  # listening for the announcement again
        stopping = time.monotonic()
    assert time.monotonic() - stopping < 1.0 and not runner.wedged
    assert set(first.calls + second.calls) <= READ_METHODS


async def test_slow_calls_are_paced_and_a_silent_control_center_is_busy(control_center, caplog):
    """Beside a script every call takes Control Center's time from that script: the
    jobs take at most half of it. While a script loads a model Control Center
    announces but answers nobody: a state, not a failure."""
    caplog.set_level(logging.INFO)
    fake = control_center()
    fake.latency = 0.05
    client = thcc_client(timeout=0.5)
    async with running(client) as (_, rows):
        await wait_until(lambda: client._poll_count >= 2, 10.0)
        calls, started = len(fake.calls), time.monotonic()
        await wait_until(lambda: health(rows)["poll_rate"] > 0 and client._paced, 10.0)
        await asyncio.sleep(1.0)
        share = (len(fake.calls) - calls) * fake.latency / (time.monotonic() - started)
        assert share < 0.6, share
        assert 0 < client.status()["poll_rate"] < 0.5 / client.poll_interval
        assert sum("calls are slow" in r.getMessage() for r in caplog.records) == 1
        fake.latency = 0.0
        await wait_until(lambda: not client._paced, 10.0)

        fake.stalled = True
        await wait_until(lambda: health(rows)["state"] == "busy", 10.0)
        assert health(rows)["connected"] is False and client.status()["errors"] == 0
        with pytest.raises(RuntimeError, match="not answering"):
            await asyncio.to_thread(actions.read_signals, ["Ia"])
        seen = len(rows.of("signals", "Ia"))
        fake.stalled = False
        await wait_until(lambda: len(rows.of("signals", "Ia")) > seen + 3, 10.0)
        assert client.status()["errors"] == 0
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

        # One request unanswered, then answering at once: neither closed nor busy.
        fake.latency = 0.7
        await wait_until(lambda: not client._connected, 10.0)
        fake.latency = 0.0
        await wait_until(lambda: client.status()["errors"] == 1, 10.0)
        assert any("left a request unanswered" in r.getMessage() for r in caplog.records)
        assert client._connected and "no answer" in health(rows)["last_error"]


async def test_write_variable_is_checked_sent_once_and_read_back(control_center, caplog):
    caplog.set_level(logging.INFO)
    fake = control_center()
    client = thcc_client(timeout=0.5)

    def write(name: str, value: str):
        return asyncio.to_thread(actions.write_variable, name, value)

    async with running(client) as (_, rows):
        await wait_until(lambda: client._poll_count >= 1, 10.0)
        assert await write("Frequency", "41") == {
            "name": "Frequency",
            "value": 41.0,
            "read_back": 41.0,
            "confirmed": True,
        }
        assert (await write("Vgrid.use_harmonics", "true"))["read_back"] is True
        assert (await write("output.hil0.ao1.signal", "Ia"))["read_back"] == "Ia"
        # As an assistant sends it: a JSON number through the action's own field.
        run = actions.write_variable._action.execute
        done = await asyncio.to_thread(partial(run, name="Frequency", value=41))
        assert (done.value["value"], done.value["confirmed"]) == (41.0, True)
        with pytest.raises(ActionExecutionError, match="is a number, got 'true'"):
            await asyncio.to_thread(partial(run, name="Frequency", value=True))
        with pytest.raises(ValidationError, match="Must be text, a number"):
            await asyncio.to_thread(partial(run, name="Frequency", value={"v": 41}))
        assert (fake.variables["Frequency"], fake.calls.count("model_write")) == (41.0, 4)
        assert "Wrote Frequency = 41.0 (read back 41.0)" in caplog.text  # in the trace log
        # What does not fit the variable is refused here and never sent. Control Center
        # itself would take the NaN.
        for name, value, why in (
            ("Frequency", "150", "range"),
            ("Frequency", "nan", "finite"),
            ("Frequency", "fast", "is a number"),
            ("Cdc", "1", "read-only"),
            ("frequency", "1", "Unknown variable 'frequency'; did you mean 'Frequency'"),
        ):
            with pytest.raises(ValueError, match=why):
                await write(name, value)
        assert fake.calls.count("model_write") == 4
        # Control Center's own refusal is the error, its text included.
        with pytest.raises(ValueError, match="'Nope' analog signal cannot be found"):
            await write("output.hil0.ao1.signal", "Nope")
        assert fake.variables["Frequency"] == 41.0

        # Sent and not answered in time: reported as possibly applied, and it is.
        fake.slow = {"model_write": 0.7}
        with pytest.raises(TimeoutError, match="may still apply the write"):
            await write("Frequency", "43")
        await wait_until(lambda: fake.variables["Frequency"] == 43.0, 5.0)
        assert "Write Frequency = 43 unconfirmed" in caplog.text
        fake.slow = {}
        await wait_until(lambda: client._connected, 10.0)
        # A request's own verdict is not turned into "may still apply".
        late = TimeoutError("not sent: too slow")
        with pytest.raises(TimeoutError, match="^not sent: too slow$"):
            await asyncio.to_thread(
                client.submit, lambda _: (_ for _ in ()).throw(late), write=True
            )
        # Still queued when the wait ends: cancelled, never run.
        ran: list[int] = []
        held = asyncio.create_task(asyncio.to_thread(client.submit, lambda _: time.sleep(2.0)))
        await asyncio.sleep(0.2)
        with pytest.raises(NotSent):
            await asyncio.to_thread(client.submit, lambda _: ran.append(1), write=True)
        with pytest.raises(TimeoutError):
            await held
        await asyncio.sleep(0.6)
        assert ran == []
        # Not answering at all: refused before anything is sent.
        fake.stalled = True
        await wait_until(lambda: health(rows)["state"] == "busy", 10.0)
        sent = fake.calls.count("model_write")
        with pytest.raises(RuntimeError, match="not answering"):
            await write("Frequency", "44")
        fake.stalled = False
        await wait_until(lambda: client._connected, 10.0)
    assert fake.calls.count("model_write") == sent == 6
    assert fake.variables["Frequency"] == 43.0


async def test_auto_config_reports_the_running_control_center(control_center, monkeypatch):
    """Standalone, extension stopped: listens, reads only, changes no setting."""
    monkeypatch.setattr(actions, "_client", None)
    monkeypatch.setattr(actions, "ThccLink", lambda: ThccLink(1.0, PORTS, 0.5))
    found = await asyncio.to_thread(actions.auto_config)
    assert found["status"] == "error" and "not running" in found["message"]
    fake = control_center()
    found = await asyncio.to_thread(actions.auto_config)
    assert found["status"] == "success" and found["config"] == {}
    assert "2026.4 has im_open_loop.cpd running, 8 signals" in found["message"]
    fake.loaded = False
    assert "no model loaded" in (await asyncio.to_thread(actions.auto_config))["message"]
    assert set(fake.calls) <= READ_METHODS


async def test_shutdown_is_bounded_when_control_center_never_answers(control_center):
    fake = control_center()
    client = thcc_client(timeout=5.0)
    try:
        async with running(client) as (runner, _):
            await wait_until(lambda: client._poll_count >= 1, 10.0)
            fake.stalled = True
            await asyncio.sleep(0.3)  # a call is outstanding now, for up to 5 s
            started = time.monotonic()
        assert runner.wedged and time.monotonic() - started < 4.5
    finally:
        # `serve` leaves by os._exit here. The test process lives on: let the
        # abandoned call end, and close the sockets it left open.
        fake.stalled = False
        client._executor.shutdown(wait=True)
        client._link.close()


async def test_demo_model():
    client = TyphoonClient(poll_interval=0.02, link=DemoLink(DemoModel()))
    async with running(client) as (_, rows):
        await wait_until(lambda: len(rows.of("machine 1", "mechanical speed")) >= 20, 10.0)
        speeds = [v for _, v in rows.of("machine 1", "mechanical speed")]
        assert 0 <= speeds[0] < speeds[-1]  # spinning up; a coarse clock can give 0 first
        gates = [f for e, _, f in rows.rows if e == "3ph_inverter 1/Phase A/PWM_Modulator"]
        assert all(f["TOP_1"] + f["BOT_1"] == 1 for f in gates)
        status = client.status()
        assert (status["state"], status["traced_signals"], status["errors"]) == ("running", 18, 0)
        read = await asyncio.to_thread(actions.read_signals, ["Vdc", "Enable"])
        assert 500 < read["signals"][0]["value"] < 610 and read["signals"][1]["value"] == 1
        # A written variable holds, and the model follows it.
        wrote = await asyncio.to_thread(actions.write_variable, "Speed reference", "0.2")
        assert wrote["read_back"] == 0.2
        await wait_until(lambda: rows.of("signals", "Speed reference")[-1][1] == 0.2, 5.0)
        with pytest.raises(ValueError, match="range"):
            await asyncio.to_thread(actions.write_variable, "machine 1.load_torque", "400")


def test_config_resolution():
    kwargs, advanced = app.resolve({"include": ["machine 1.*"], "advanced": {"prefix": " "}})
    assert (advanced["prefix"], advanced["demo"]) == ("Typhoon", False)
    assert kwargs == {
        "poll_interval": 0.1,
        "include": ["machine 1.*"],
        "exclude": [],
        "timeout": 3.0,
    }
    with pytest.raises(SystemExit):
        app.build_client({**kwargs, "poll_interval": 0})
    # The form's defaults are the code's.
    schema = json.loads((Path(__file__).parent.parent / "config.schema.json").read_text())
    props = schema["properties"]
    assert {k: props[k]["default"] for k in app.DEFAULTS} == app.DEFAULTS
    advanced_props = props["advanced"]["properties"]
    assert {k: v["default"] for k, v in advanced_props.items()} == app.ADVANCED_DEFAULTS
