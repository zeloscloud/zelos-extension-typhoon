"""A simulated inverter and induction machine for demo mode: no Control Center, no sockets.

`DemoModel` is a three-phase inverter driving an induction machine open loop
(constant volts per hertz), with a speed reference and a load torque that step
on their own until one is written. It advances with wall time whenever it is
read. `DemoLink` answers as Control Center does, its refusals included.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Sequence
from typing import Any

from zelos_extension_typhoon.link import ReadRefused, RpcError

MODEL_FILE = "zelos_demo.cpd"
SIM_STEP = 1e-4
RATED_HZ = 50.0
POLE_PAIRS = 2
CARRIER_HZ = 2000.0
_PHASES = ("A", "B", "C")

ANALOG = [
    "Vdc",
    "Ia",
    "Ib",
    "Ic",
    "Speed reference",
    "machine 1.mechanical speed",
    "machine 1.electrical torque",
    "machine 1.load torque",
    "machine 1.Stator.i_a",
    "machine 1.Stator.i_b",
    "machine 1.Stator.i_c",
]
DIGITAL = [
    "Enable",
    *(f"3ph_inverter 1.Phase {p}.PWM_Modulator.{s}_1" for p in _PHASES for s in ("TOP", "BOT")),
]

#: Model variables, with the attributes Control Center gives them.
VARIABLES: dict[str, dict[str, Any]] = {
    "Speed reference": {
        "att_value_type": "float",
        "att_access_rights": "read_write",
        "att_hil_device": 0,
        "att_allowed_value_range": [0.0, 1.0],
        "att_default_value": 0.4,
    },
    "machine 1.load_torque": {
        "att_value_type": "float",
        "att_access_rights": "read_write",
        "att_hil_device": 0,
        "att_allowed_value_range": [0.0, 40.0],
    },
    "Vgrid.frequency": {
        "att_value_type": "float",
        "att_access_rights": "read_only",
        "att_hil_device": 0,
    },
}


class DemoModel:
    """The simulated drive; thread-safe (the link runs on a worker)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.sim_time = 0.0
        self._speed = 0.0  # mechanical, rad/s
        self._torque = 0.0  # electrical, Nm
        self._angle = 0.0  # electrical, rad
        self._last = time.monotonic()
        self.written: dict[str, float] = {}  # model variables set by a write

    def reference(self) -> float:
        """Speed reference, per unit: steps every 10 s until it is written."""
        stepped = (0.4, 0.7, 1.0, 0.7)[int(self.sim_time / 10) % 4]
        return self.written.get("Speed reference", stepped)

    def load(self) -> float:
        """Load torque, Nm: steps every 7 s until it is written."""
        stepped = 20.0 if int(self.sim_time / 7) % 2 else 5.0
        return self.written.get("machine 1.load_torque", stepped)

    def advance(self) -> None:
        now = time.monotonic()
        steps = min(int((now - self._last) / SIM_STEP), 100_000)
        self._last = now
        for _ in range(steps):
            synchronous = 2 * math.pi * RATED_HZ * self.reference() / POLE_PAIRS
            # Torque follows slip; the rotor follows torque less load.
            self._torque = 2.0 * (synchronous - self._speed)
            self._speed += (self._torque - self.load()) * SIM_STEP
            self._angle += 2 * math.pi * RATED_HZ * self.reference() * SIM_STEP
            self.sim_time += SIM_STEP

    def _current(self, phase: int) -> float:
        amplitude = math.hypot(4.0, 0.6 * self._torque)
        return amplitude * math.sin(self._angle - phase * 2 * math.pi / 3)

    def analog(self, name: str) -> float:
        currents = {f"I{p.lower()}": self._current(i) for i, p in enumerate(_PHASES)}
        values = {
            "Vdc": 600.0
            - 0.4 * abs(self._torque)
            + 2.0 * math.sin(2 * math.pi * 300 * self.sim_time),
            "Speed reference": self.reference(),
            "machine 1.mechanical speed": self._speed,
            "machine 1.electrical torque": self._torque,
            "machine 1.load torque": self.load(),
            **currents,
            **{f"machine 1.Stator.i_{k[1]}": v for k, v in currents.items()},
        }
        return values[name]

    def digital(self, name: str) -> int:
        if name == "Enable":
            return 1
        phase = _PHASES.index(name.split("Phase ")[1][0])
        modulation = self.reference() * math.sin(self._angle - phase * 2 * math.pi / 3)
        carrier = 4 * abs((self.sim_time * CARRIER_HZ) % 1 - 0.5) - 1
        top = int(modulation > carrier)
        return top if "TOP" in name else 1 - top


class DemoLink:
    """Control Center's answers from a `DemoModel`."""

    def __init__(self, model: DemoModel) -> None:
        self.model = model

    def open(self) -> str:
        return "demo"

    def close(self) -> None:
        pass

    def abort(self) -> None:
        pass

    def running(self) -> bool | None:
        return True

    def sim_time(self) -> float | None:
        with self.model.lock:
            self.model.advance()
            return self.model.sim_time

    def model_path(self) -> str:
        return MODEL_FILE

    def info(self) -> dict[str, Any]:
        return {"model": MODEL_FILE, "sim_step": SIM_STEP, "device": "demo"}

    def signals(self) -> tuple[list[list[str]], list[list[str]]]:
        return [list(ANALOG)], [list(DIGITAL)]

    def read(
        self, analog: Sequence[str], digital: Sequence[str]
    ) -> tuple[Sequence[float], Sequence[int]]:
        unknown = [n for n in analog if n not in ANALOG] + [n for n in digital if n not in DIGITAL]
        if unknown:
            raise ReadRefused(f"[WARNING] Unable to find '{unknown[0]}' signal. Command ignored!")
        with self.model.lock:
            m = self.model
            m.advance()
            return [m.analog(n) for n in analog], [m.digital(n) for n in digital]

    def variables(self) -> dict[str, dict[str, Any]]:
        return {name: dict(attributes) for name, attributes in VARIABLES.items()}

    def read_variable(self, name: str) -> Any:
        if name not in VARIABLES:
            raise RpcError(f"Model variable '{name}' cannot be found in loaded Model.")
        with self.model.lock:
            m = self.model
            m.advance()
            values = {"Speed reference": m.reference(), "machine 1.load_torque": m.load()}
            return values.get(name, RATED_HZ)

    def write_variable(self, name: str, value: Any) -> None:
        attributes = VARIABLES.get(name)
        if attributes is None:
            raise RpcError(f"Model variable '{name}' cannot be found in loaded Model.")
        if attributes["att_access_rights"] == "read_only":
            raise RpcError(f"Model variable '{name}' is read only and cannot be changed!")
        low, high = attributes["att_allowed_value_range"]
        if not low <= value <= high:
            raise RpcError(f"Model variable value must be in the range: [{low}, {high}]")
        with self.model.lock:
            self.model.advance()
            self.model.written[name] = float(value)
