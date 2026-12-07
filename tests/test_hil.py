"""Against the Control Center running on this computer: ZELOS_TYPHOON_HIL=1.

Attaches as the extension does: announcement, state, signal lists, reads. With no
model loaded the signal part is skipped. Nothing is started or loaded, and nothing is
written unless ZELOS_TYPHOON_HIL_WRITE names a model variable: that one is then
written with the value it already holds.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from tests.conftest import running, wait_until
from zelos_extension_typhoon import actions
from zelos_extension_typhoon.client import TyphoonClient
from zelos_extension_typhoon.link import probe
from zelos_extension_typhoon.model import HEALTH_EVENT, State

pytestmark = pytest.mark.skipif(
    os.environ.get("ZELOS_TYPHOON_HIL") != "1", reason="ZELOS_TYPHOON_HIL not set"
)


async def test_real_control_center_traces_read_only():
    heard = await asyncio.to_thread(probe)
    assert heard is not None, "no Control Center announcement on this computer"
    client = TyphoonClient(poll_interval=0.1)
    async with running(client) as (_, rows):
        await wait_until(lambda: client._connected, 15.0)
        assert client.version == heard[0]
        await wait_until(lambda: rows.of(HEALTH_EVENT, "state"), 10.0)
        if client.state is State.NO_MODEL:
            pytest.skip("no model loaded: signal reads need one")
        assert client.signals, "the model lists no signals"
        await wait_until(lambda: client._poll_count >= 10, 60.0)
        signal = (client._analog or client._digital)[0]
        assert rows.of(signal.event, signal.field)
        read = await asyncio.to_thread(actions.read_signals, [signal.name])
        assert read["count"] == 1
        variables = (await asyncio.to_thread(actions.list_variables))["variables"]
        assert variables and all("value_type" in v for v in variables)
        number = next(v["name"] for v in variables if v["value_type"] == "float")
        value = (await asyncio.to_thread(actions.read_variables, [number]))["variables"][0]
        assert isinstance(value["value"], float)
        await wait_until(lambda: client.status()["poll_rate"] > 0, 10.0)  # a health read later
        assert client.status()["errors"] == 0


@pytest.mark.skipif(
    not os.environ.get("ZELOS_TYPHOON_HIL_WRITE"), reason="ZELOS_TYPHOON_HIL_WRITE not set"
)
async def test_real_control_center_takes_a_write_of_the_value_it_holds():
    name = os.environ["ZELOS_TYPHOON_HIL_WRITE"]
    client = TyphoonClient(poll_interval=0.1)
    async with running(client):
        await wait_until(lambda: client.state in (State.RUNNING, State.STOPPED), 30.0)
        held = (await asyncio.to_thread(actions.read_variables, [name]))["variables"][0]["value"]
        wrote = await asyncio.to_thread(actions.write_variable, name, str(held))
        assert wrote == {"name": name, "value": held, "read_back": held, "confirmed": True}
        assert client.status()["errors"] == 0
