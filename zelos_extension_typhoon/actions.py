"""Typhoon actions, free functions registered under `<ACTION_PREFIX>/<name>`.

Free functions, not client methods: one surface whether or not a client runs.
Failures raise: the protocol reads its verdict from an exception, so
{"success": False} would report a successful run (`auto_config` answers the
config form's own shape instead). All of them read but `write_variable`, the only
code that changes anything in the simulation. Every Control Center request of a
running extension is made on the client's worker thread.
"""

from __future__ import annotations

import inspect
import logging
import math
import sys
import time
from pathlib import PureWindowsPath
from typing import TYPE_CHECKING, Any

import zelos_sdk
from zelos_sdk.actions import TextField, ValidationError
from zelos_sdk.actions.fields import register_field_type

from zelos_extension_typhoon import model as mdl
from zelos_extension_typhoon.client import MaybeApplied
from zelos_extension_typhoon.link import (
    Disconnected,
    Link,
    LinkError,
    NotRunning,
    RpcError,
    ThccLink,
)

if TYPE_CHECKING:
    from zelos_sdk.actions import ActionsRegistry

    from zelos_extension_typhoon.client import TyphoonClient

logger = logging.getLogger(__name__)

_client: TyphoonClient | None = None


def set_client(client: TyphoonClient | None) -> None:
    """Bind the client every action in this module operates on."""
    global _client
    _client = client


def _get_client() -> TyphoonClient:
    if _client is None:
        raise RuntimeError("the extension is not running")
    return _client


@zelos_sdk.action(
    "Get Status",
    "Connection, Control Center version, model file, simulation state and tracing counters",
    read_only=True,
)
def get_status() -> dict[str, Any]:
    return _get_client().status()


@zelos_sdk.action(
    "List Signals",
    "Every analog and digital signal the loaded model holds and where it is traced",
    read_only=True,
)
@zelos_sdk.action.text(
    "pattern",
    title="Pattern",
    required=False,
    default="",
    description="Name glob (`*` matches any text), e.g. machine 1.* or *.i_a; empty lists all",
)
def list_signals(pattern: str = "") -> dict[str, Any]:
    client = _get_client()
    pattern = pattern.strip()
    signals = [
        client.describe(s) for s in client.signals if not pattern or mdl.match(pattern, s.name)
    ]
    return {"signals": signals, "count": len(signals)}


@zelos_sdk.action(
    "Read Signals",
    "Read signals now, by their Control Center names",
    read_only=True,
)
@zelos_sdk.action.array(
    "names",
    item={"type": "string"},
    title="Names",
    description="Signal names as list_signals gives them, e.g. machine 1.mechanical speed",
    min_items=1,
)
def read_signals(names: list[str]) -> dict[str, Any]:
    client = _get_client()
    signals = [client.signal(name) for name in names]
    analog = [s.name for s in signals if not s.digital]
    digital = [s.name for s in signals if s.digital]

    def read(link: Link) -> dict[str, float | int]:
        a, d = link.read(analog, digital)
        return {**dict(zip(analog, a, strict=True)), **dict(zip(digital, d, strict=True))}

    values = _submit("Read", read)
    read_out = [{"name": s.name, "kind": s.kind, "value": values[s.name]} for s in signals]
    return {"signals": read_out, "count": len(read_out)}


#: `read_variables` is one Control Center call per name.
MAX_VARIABLES = 20


@register_field_type("typhoon_value")
class ValueField(TextField):
    """Text in the form. A caller's JSON number, boolean or list is taken as it is:
    an assistant writes a number to a numeric variable as a number."""

    def validate(self, value: Any, form_data: dict[str, Any] | None = None) -> Any:
        if isinstance(value, (bool, int, float, list)):
            return value
        if value is not None and not isinstance(value, str):
            raise ValidationError(self.name, "Must be text, a number, true / false or a list")
        return super().validate(value, form_data)


def _submit(what: str, fn: Any, *args: Any, write: bool = False) -> Any:
    """Run on the client's worker; Control Center's refusal is the caller's error."""
    try:
        return _get_client().submit(fn, *args, write=write)
    except RpcError as e:
        raise ValueError(f"{what}: {e}") from e
    except Disconnected as e:
        raise RuntimeError(f"{what}: {e}") from e


@zelos_sdk.action(
    "List Variables",
    "The loaded model's variables (settings of SCADA inputs, sources, machines, outputs) "
    "with type, access and allowed values, read now",
    read_only=True,
)
@zelos_sdk.action.text(
    "pattern",
    title="Pattern",
    required=False,
    default="",
    description="Name glob (`*` matches any text), e.g. Vgrid.* or *offset; empty lists all",
)
def list_variables(pattern: str = "") -> dict[str, Any]:
    pattern = pattern.strip()
    found = _submit("List", lambda link: link.variables())
    variables = [
        # Control Center's own attributes, less their `att_` prefix.
        {"name": name, **{k.removeprefix("att_"): v for k, v in attributes.items()}}
        for name, attributes in found.items()
        if not pattern or mdl.match(pattern, name)
    ]
    return {"variables": variables, "count": len(variables)}


@zelos_sdk.action(
    "Read Variables",
    "Read model variables now, by their Control Center names",
    read_only=True,
)
@zelos_sdk.action.array(
    "names",
    item={"type": "string"},
    title="Names",
    description="Variable names as list_variables gives them, e.g. Vgrid.rms",
    min_items=1,
    max_items=MAX_VARIABLES,
)
def read_variables(names: list[str]) -> dict[str, Any]:
    if len(names) > MAX_VARIABLES:
        raise ValueError(f"At most {MAX_VARIABLES} variables per read, got {len(names)}")

    give_up = time.monotonic() + _get_client().action_wait

    def read(link: Link) -> list[dict[str, Any]]:
        values = []
        for name in names:
            if time.monotonic() > give_up:  # nobody is waiting any more
                raise TimeoutError(f"read {len(values)} of {len(names)} variables in time")
            values.append({"name": name, "value": link.read_variable(name)})
        return values

    values = _submit("Read", read)
    return {"variables": values, "count": len(values)}


@zelos_sdk.action(
    "Write Variable",
    "Set one model variable (a SCADA input, or a source, machine or output setting) and "
    "read it back. The value is converted to the variable's own type. The extension never "
    "writes on its own.",
)
@zelos_sdk.action.text("name", title="Name", description="A writable variable; see list_variables")
@zelos_sdk.action.input(
    "value",
    type="typhoon_value",
    title="Value",
    description="Converted to the variable's type. Text or a JSON value: a number (1.23, "
    "or hex as the text 0x...), true / false, text, or a list ([[3, 0.1, 0]])",
)
def write_variable(name: str, value: Any) -> dict[str, Any]:
    client = _get_client()
    name = name.strip()
    # The write is sent only while its answer can still reach whoever asked.
    send_by = time.monotonic() + client.action_wait - client.timeout

    def write(link: Link) -> tuple[Any, Any, str]:
        try:
            variables = link.variables()
        except Disconnected as e:
            raise RuntimeError(f"Write to '{name}' not sent: {e}") from None
        if name not in variables:
            raise mdl.unknown("variable", name, variables)
        new = mdl.new_value(name, value, variables[name])
        if time.monotonic() > send_by:
            raise TimeoutError(f"Write to '{name}' not sent: Control Center answered too slowly")
        try:
            link.write_variable(name, new)
        except Disconnected as e:
            raise MaybeApplied(
                f"{e}; it may still apply the write, read the value to confirm"
            ) from None
        # Once the write returned, a failing read-back is reported with the write
        # applied: reporting the write as failed would invite a second one.
        try:
            return new, link.read_variable(name), ""
        except (RpcError, Disconnected) as e:
            return new, None, str(e)

    try:
        new, read_back, error = _submit(f"Write to '{name}'", write, write=True)
    except MaybeApplied as e:
        logger.warning("Write %s = %s unconfirmed: %s", name, value, e)  # for the record
        raise
    result = {"name": name, "value": new, "read_back": read_back, "confirmed": False}
    if error:
        logger.warning("Wrote %s = %r; read-back failed: %s", name, new, error)
        return {**result, "read_back_error": error}
    numbers = all(isinstance(v, (int, float)) for v in (read_back, new))
    same = read_back == new or (numbers and math.isclose(read_back, new, rel_tol=1e-6))
    (logger.info if same else logger.warning)("Wrote %s = %r (read back %r)", name, new, read_back)
    return {**result, "confirmed": same}


# ─── Config-form hook (standalone: runs with the extension stopped) ─────────


@zelos_sdk.action(
    "Auto-configure",
    "Look for the Control Center running on this computer and report its model. Reads "
    "only. There is nothing to fill in: save and start.",
    read_only=True,
    standalone=True,
    hidden=True,
)
def auto_config() -> dict[str, Any]:
    """`config` is empty: the form keeps every setting."""
    if _client is not None and _client._connected:
        s = _client.status()  # running: Control Center belongs to the worker thread
        version, state = s["control_center_version"], mdl.State(s["state"])
        model, signals = s["model"], s["analog_signals"] + s["digital_signals"]
    else:
        link = ThccLink()
        try:
            version = link.open()
            state = mdl.State.of(link.running())
            model, signals = "", 0
            if state is not mdl.State.NO_MODEL:
                model = link.model_path()
                signals = sum(len(names) for kind in link.signals() for names in kind)
        except NotRunning as e:
            hint = "open it and load a model, or turn on Advanced > Demo"
            return {"status": "error", "message": f"{e}: {hint}"}
        except LinkError as e:
            return {"status": "error", "message": str(e)}
        finally:
            link.close()
    if state is mdl.State.NO_MODEL:
        found = "no model loaded; tracing starts when one is"
    else:
        found = f"{PureWindowsPath(model).name} {state.value}, {signals} signals"
    return {
        "status": "success",
        "message": f"Control Center {version} has {found}. No settings are needed.",
        "config": {},
    }


# ─── Registration helper ────────────────────────────────────────────────────


def register_actions(registry: ActionsRegistry) -> list[str]:
    """Register every @action function here by bare name; `init(name=ACTION_PREFIX)`
    adds the prefix. Returns the registered names."""
    module = sys.modules[__name__]
    registered: list[str] = []
    for name, obj in inspect.getmembers(module):
        if name.startswith("_"):
            continue
        if inspect.isfunction(obj) and hasattr(obj, "_action"):
            registry.register(obj, name=name)
            registered.append(name)
    logger.info("Registered %d Typhoon actions", len(registered))
    return registered
