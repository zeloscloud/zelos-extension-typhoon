"""What a Control Center model holds, as the trace addresses it.

Control Center lists analog and digital signals by name, grouped per device. This
module gives each a trace event and field, filters them by name and lays them
out without ever re-pointing a name.
"""

from __future__ import annotations

import difflib
import enum
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any

import zelos_sdk

HEALTH_EVENT = "_model"
#: Log event on the trace source (`<prefix>/log`).
LOG_EVENT = "log"
#: Event for a signal whose name has no `.`.
FLAT_EVENT = "signals"
#: Events the extension declares itself: a signal never lands in one.
RESERVED = frozenset({HEALTH_EVENT, LOG_EVENT})


class State(enum.Enum):
    """What `is_simulation_running` says, plus not attached and not answering."""

    DISCONNECTED = "disconnected"
    BUSY = "busy"  # announcing, not answering: a script is loading a model
    NO_MODEL = "no_model"
    STOPPED = "stopped"
    RUNNING = "running"

    @classmethod
    def of(cls, running: bool | None) -> State:
        """Control Center answers None while no model is loaded."""
        if running is None:
            return cls.NO_MODEL
        return cls.RUNNING if running else cls.STOPPED


@dataclass(frozen=True)
class Signal:
    """One analog or digital signal and its place in the trace."""

    name: str  # as Control Center reports it
    digital: bool
    device: int
    event: str
    field: str

    @property
    def kind(self) -> str:
        return "digital" if self.digital else "analog"


def trace_names(name: str) -> tuple[str, str]:
    """(event, field): split on the last `.`, earlier dots become `/`, the SDK's
    grammar applied (`machine 1.Stator.i_a` -> `machine 1/Stator`, `i_a`; `Ia` ->
    `signals`, `Ia`)."""
    head, _, last = name.rpartition(".")
    event = "/".join(p for p in head.split(".") if p.strip()) or FLAT_EVENT
    event = zelos_sdk.sanitize_name(event, kind="event")
    if event.lower() in RESERVED:
        event = f"{event}_2"
    return event, zelos_sdk.sanitize_name(last, kind="field")


def to_signals(analog: Sequence[Sequence[str]], digital: Sequence[Sequence[str]]) -> list[Signal]:
    """Flatten the per-device lists, analog first. A trace name taken twice gets
    `_2`, `_3` in list order: every signal is traced, none re-pointed.

    A trace matches names without regard to case: `Vabc` and `VABC` are one name
    taken twice, and events spelled `Bus` and `BUS` are one event, in the first
    spelling. `time_ns` is every row's own time column."""
    out: list[Signal] = []
    taken: set[tuple[str, str]] = set()
    spelled: dict[str, str] = {}
    for is_digital, groups in ((False, analog), (True, digital)):
        for device, names in enumerate(groups or ()):
            for name in names:
                event, base = trace_names(name)
                event = spelled.setdefault(event.lower(), event)
                field, n = base, 1
                while (event, field.lower()) in taken or field.lower() == "time_ns":
                    n += 1
                    field = f"{base}_{n}"
                taken.add((event, field.lower()))
                out.append(Signal(name, is_digital, device, event, field))
    return out


# ─── Model variables ────────────────────────────────────────────────────────

_BOOLEANS = {"true": True, "1": True, "false": False, "0": False}
_INTEGERS = ("unsigned_int", "int")


def _no_constant(token: str) -> float:
    raise ValueError(f"{token} is not a finite number")


def _finite(token: str) -> float:
    number = float(token)
    if not math.isfinite(number):  # 1e999
        _no_constant(token)
    return number


def new_value(name: str, value: Any, attributes: Mapping[str, Any]) -> Any:
    """The value to write to model variable `name`: what a user typed, or the JSON
    number, boolean or list a caller sent, as the type Control Center lists for the
    variable (`att_value_type`), checked against its `att_access_rights`,
    `att_allowed_value_range` and `att_allowed_values`.

    A JSON value is read as the text a user would type for it, so both go through
    the same checks; a whole float reads as its integer (40 may arrive as 40.0).

    Control Center checks access, range, allowed values, signal names and list
    shapes itself. It also takes NaN, a boolean for a number, a fraction-less
    float for an integer, and keeps a list sent to a number: what is sent here
    always has the variable's own type.

    Raises:
        ValueError: If the variable cannot be written, or the value does not fit it
    """
    kind = attributes.get("att_value_type")
    if "write" not in str(attributes.get("att_access_rights")):
        raise ValueError(f"'{name}' is read-only")
    if isinstance(value, str):
        text = value.strip()
    elif isinstance(value, float) and value.is_integer():
        text = str(int(value))
    else:
        text = json.dumps(value)
    if kind == "string":
        if not isinstance(value, str):
            raise ValueError(f"'{name}' is text, got {text}")
        return text
    if kind == "boolean":
        if text.lower() not in _BOOLEANS:
            raise ValueError(f"'{name}' is a boolean: true or false, got '{text}'")
        return _BOOLEANS[text.lower()]
    if kind == "list":
        try:
            items = json.loads(text, parse_constant=_no_constant, parse_float=_finite)
        except ValueError as e:
            raise ValueError(f"'{name}' is a list, e.g. [[3, 0.1, 0]]: {e}") from None
        if not isinstance(items, list):
            raise ValueError(f"'{name}' is a list, e.g. [[3, 0.1, 0]], got '{text}'")
        return items
    if kind != "float" and kind not in _INTEGERS:
        raise ValueError(f"'{name}' has type {kind}, which this extension cannot write")
    try:
        if "_" in text or not text.isascii():  # float() and int() would take both
            raise ValueError
        try:
            value: int | float = int(text, 0)  # exact; decimal, or hex as 0x...
        except ValueError:
            value = float(text)
        if kind == "float":
            value = float(value)
    except (ValueError, OverflowError):
        raise ValueError(f"'{name}' is a number, got '{text}'") from None
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"'{name}' needs a finite number, got '{text}'")
    if kind in _INTEGERS:
        if value != int(value) or (kind == "unsigned_int" and value < 0):
            raise ValueError(f"'{name}' is an {kind.replace('_', ' ')}, got '{text}'")
        value = int(value)
    bounds = attributes.get("att_allowed_value_range")
    if bounds and not bounds[0] <= value <= bounds[1]:
        raise ValueError(f"'{name}' must be in the range {list(bounds)}, got {value:g}")
    allowed = attributes.get("att_allowed_values")
    if allowed and value not in allowed:
        raise ValueError(f"'{name}' must be one of {list(allowed)}, got {value:g}")
    return value


def unknown(what: str, name: str, known: Iterable[str]) -> ValueError:
    """The error for a name the model does not hold, with the closest it does
    (case aside: `ia` finds `Ia`)."""
    folded = {k.casefold(): k for k in known}
    close = [folded[c] for c in difflib.get_close_matches(name.casefold(), folded, 3, 0.7)]
    hint = f"did you mean {', '.join(map(repr, close))}? " if close else ""
    return ValueError(f"Unknown {what} '{name}'; {hint}use list_{what}s")


# ─── Filters and layout ─────────────────────────────────────────────────────


def match(pattern: str, name: str) -> bool:
    """Glob over the whole Control Center name: `*` any text (dots included), `?`
    one character. Brackets are literal, so a name like `Probe1[0]` matches
    itself. Case-sensitive on every OS."""
    return fnmatchcase(name, pattern.replace("[", "[[]"))


@dataclass(frozen=True)
class NameFilter:
    """Include and exclude globs over the Control Center name. Empty include keeps
    everything; exclude wins."""

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    @classmethod
    def parse(cls, include: Sequence[str] = (), exclude: Sequence[str] = ()) -> NameFilter:
        """Raises ValueError on an empty pattern."""
        for raw in (*include, *exclude):
            if not str(raw).strip():
                raise ValueError("empty name pattern")
        return cls(tuple(str(p).strip() for p in include), tuple(str(p).strip() for p in exclude))

    def keeps(self, name: str) -> bool:
        if any(match(p, name) for p in self.exclude):
            return False
        return not self.include or any(match(p, name) for p in self.include)


def layout(signals: Iterable[Signal]) -> dict[str, list[Signal]]:
    """Signals by event, in model order."""
    events: dict[str, list[Signal]] = {}
    for signal in signals:
        events.setdefault(signal.event, []).append(signal)
    return events
