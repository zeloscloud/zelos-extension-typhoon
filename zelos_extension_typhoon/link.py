"""The one link a `TyphoonClient` drives: a running Control Center, or the demo model.

Attach only: Control Center is found by listening for its announcement, never
started. `ThccLink.call` sends nothing outside `READ_METHODS`; the one write,
`write_variable`, sends `WRITE_METHOD` and nothing else. Every method blocks and
is called from the client's one worker thread; `abort` alone is safe from any
thread.
"""

from __future__ import annotations

import contextlib
import logging
import re
import threading
import time
import warnings
from collections.abc import Sequence
from typing import Any, Protocol

import zmq

logger = logging.getLogger(__name__)

#: Control Center announces its API ports on one port of this range, about once a second.
ANNOUNCEMENT_PORTS = (50000, 50100)
ANNOUNCEMENT_HEADER = "typhoon-service-registry"
HIL_API = "hil_api"
# Long enough to hear two announcements.
PROBE_TIMEOUT = 2.5
# The probe waits in slices so `abort` ends it at once.
SLICE_MS = 200

#: The read surface. The Typhoon HIL API stub turns any attribute into a remote call,
#: so this list and `WRITE_METHOD` are what guarantee no model load, start or stop
#: can be sent.
READ_METHODS = frozenset(
    {
        "is_simulation_running",
        "get_model_file_path",
        "get_sim_time",
        "get_sim_step",
        "get_hw_info",
        "get_analog_signals",
        "get_digital_signals",
        "get_model_variables",
        "read_analog_signals",
        "read_digital_signals",
        "model_read",
    }
)

#: The one call that changes anything: a model variable, on a user's request.
WRITE_METHOD = "model_write"


class LinkError(Exception):
    """A Control Center request failed."""


class Disconnected(LinkError):
    """The attachment, not one request: listen for Control Center again."""


class NotRunning(Disconnected):
    """No announcement heard. Nothing was started."""


class RpcTimeout(Disconnected):
    """No answer within the timeout. Control Center does this for the whole of a
    script's model load."""


class RpcError(LinkError):
    """Control Center answered with an error."""


class ReadRefused(RpcError):
    """A batch read came back empty: an unknown name, or no model. Carries Control
    Center's own text."""


class Link(Protocol):
    """What the client needs from Control Center; see `ThccLink` and `demo.DemoLink`."""

    def open(self) -> str: ...
    def close(self) -> None: ...
    def abort(self) -> None: ...
    def running(self) -> bool | None: ...
    def sim_time(self) -> float | None: ...
    def model_path(self) -> str: ...
    def info(self) -> dict[str, Any]: ...
    def signals(self) -> tuple[list[list[str]], list[list[str]]]: ...
    def read(
        self, analog: Sequence[str], digital: Sequence[str]
    ) -> tuple[Sequence[float], Sequence[int]]: ...
    def variables(self) -> dict[str, dict[str, Any]]: ...
    def read_variable(self, name: str) -> Any: ...
    def write_variable(self, name: str, value: Any) -> None: ...


def strip_tags(text: str) -> str:
    """Control Center wraps its messages in HTML (`<font color=red>...</font>`)."""
    return " ".join(re.sub(r"<[^>]+>", "", str(text)).split())


def probe(
    timeout: float = PROBE_TIMEOUT,
    ports: tuple[int, int] = ANNOUNCEMENT_PORTS,
    stop: threading.Event | None = None,
) -> tuple[str, int] | None:
    """(Control Center version, HIL API port) from its announcement on this computer;
    None when none is heard within `timeout`. Only listens."""
    sock = zmq.Context.instance().socket(zmq.SUB)
    sock.setsockopt(zmq.LINGER, 0)
    sock.setsockopt_string(zmq.SUBSCRIBE, "")
    for port in range(ports[0], ports[1] + 1):
        sock.connect(f"tcp://localhost:{port}")
    end = time.monotonic() + timeout
    try:
        while time.monotonic() < end and not (stop and stop.is_set()):
            if not sock.poll(SLICE_MS):
                continue
            try:
                header, version, apis = sock.recv_json()["result"]
                port = int(apis[HIL_API]["server_rep_port"])
            except (ValueError, KeyError, TypeError):
                continue  # not a Control Center announcement
            if header == ANNOUNCEMENT_HEADER:
                return str(version), port
        return None
    finally:
        sock.close()


class ThccLink:
    """The Typhoon HIL API client, attached to the Control Center running on this
    computer."""

    def __init__(
        self,
        timeout: float = 3.0,
        ports: tuple[int, int] = ANNOUNCEMENT_PORTS,
        probe_timeout: float = PROBE_TIMEOUT,
    ) -> None:
        self.timeout = timeout
        self.ports = ports
        self.probe_timeout = probe_timeout
        self._stub: Any = None
        self._stop = threading.Event()

    def open(self) -> str:
        """Attach to the announced HIL API port; returns Control Center's version.

        Raises:
            NotRunning: If no Control Center announces itself
        """
        self.close()
        heard = probe(self.probe_timeout, self.ports, self._stop)
        if heard is None:
            raise NotRunning("Control Center is not running on this computer")
        version, port = heard
        # Imported here: demo mode and --help never load the package (numpy), and
        # its import writes its settings.conf to the user's config directory.
        from typhoon.api.hil.stub import ClientAPIStub

        # Held from here on, so `close` releases its sockets whatever follows.
        stub = self._stub = ClientAPIStub(("localhost", port))
        stub.raise_exceptions = True  # else an error is printed and returned as False
        # The stub sets no timeouts: a Control Center that stops answering would hold
        # this thread for good. `_req_socket` (here) and `_context` (close) are the
        # only private attributes touched.
        ms = int(self.timeout * 1000)
        stub._req_socket.setsockopt(zmq.RCVTIMEO, ms)
        stub._req_socket.setsockopt(zmq.SNDTIMEO, ms)
        stub._req_socket.setsockopt(zmq.LINGER, 0)
        # Never connect(), reconnect() or the module-level typhoon.api.hil functions:
        # those ping first and start Control Center when none answers.
        stub.connect_to_api_server()
        logger.debug("HIL API on port %d", port)
        return version

    def close(self) -> None:
        stub, self._stub = self._stub, None
        if stub is not None:
            with contextlib.suppress(zmq.ZMQError):
                stub._context.destroy(linger=0)

    def abort(self) -> None:
        """Any thread: end the announcement wait now. The link is done after this."""
        self._stop.set()

    def call(self, method: str, **params: Any) -> tuple[Any, list[str]]:
        """One remote call: (result, Control Center's warnings as plain text).

        Raises:
            PermissionError: If `method` is not a read method (never sent)
            RpcTimeout: If no answer came in `timeout`; the stub is dropped
            RpcError: If Control Center answered with an error
        """
        if method not in READ_METHODS:
            raise PermissionError(f"{method}: not a read method, never sent")
        return self._request(method, params)

    def _request(self, method: str, params: dict[str, Any]) -> tuple[Any, list[str]]:
        if method not in READ_METHODS and method != WRITE_METHOD:
            raise PermissionError(f"{method}: never sent")
        stub = self._stub
        if stub is None:
            raise NotRunning("not attached to Control Center")
        try:
            # The stub reports a reply's warnings through `warnings.warn`.
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                # Keyword arguments only: the stub drops positional ones.
                result = getattr(stub, method)(**params)
        except zmq.Again:
            self.close()  # a REQ socket cannot send again until it has received
            raise RpcTimeout(
                f"{method}: no answer from Control Center in {self.timeout:g} s"
            ) from None
        except zmq.ZMQError as e:
            self.close()
            raise Disconnected(f"{method}: {e}") from None
        except Exception as e:
            if type(e) is not Exception:
                # Not the stub's error reply (a bare Exception): the answer, if any,
                # could not be read, and the request may have been carried out.
                self.close()
                raise Disconnected(f"{method}: {e!r}") from None
            raise RpcError(f"{method}: {strip_tags(str(e))}") from None
        return result, [strip_tags(str(w.message)) for w in caught]

    def running(self) -> bool | None:
        """True running, False loaded and stopped, None no model loaded."""
        return self.call("is_simulation_running")[0]

    def sim_time(self) -> float | None:
        return self.call("get_sim_time", device=0)[0]

    def model_path(self) -> str:
        return str(self.call("get_model_file_path")[0] or "")

    def info(self) -> dict[str, Any]:
        hw = self.call("get_hw_info")[0] or []
        return {
            "model": self.model_path(),
            "sim_step": self.call("get_sim_step", device=0)[0],
            "device": str(hw[0]) if hw else "",
        }

    def signals(self) -> tuple[list[list[str]], list[list[str]]]:
        """(analog, digital) names, each grouped per device; empty with no model."""
        return (
            self.call("get_analog_signals")[0] or [],
            self.call("get_digital_signals")[0] or [],
        )

    def read(
        self, analog: Sequence[str], digital: Sequence[str]
    ) -> tuple[Sequence[float], Sequence[int]]:
        """One call per kind that has names; analog and digital are separate
        namespaces for reads.

        Raises:
            ReadRefused: If a batch came back empty (one unknown name fails all of it)
        """
        out: list[Sequence[Any]] = []
        for method, names in (("read_analog_signals", analog), ("read_digital_signals", digital)):
            if not names:
                out.append(())
                continue
            values, warned = self.call(method, signals=list(names))
            if values is None or len(values) != len(names):
                raise ReadRefused("; ".join(warned) or f"{method}: no values returned")
            out.append(values)
        return out[0], out[1]

    def variables(self) -> dict[str, dict[str, Any]]:
        """Model variables (the settings of SCADA inputs, sources, machines, outputs
        ...) by name, each with Control Center's attributes; empty with no model."""
        return self.call("get_model_variables")[0] or {}

    def read_variable(self, name: str) -> Any:
        """One model variable's value; one call each, Control Center has no batch.

        Raises:
            RpcError: If Control Center does not know the name, or gave no value
        """
        value, warned = self.call("model_read", model_variable=name)
        if value is None:
            raise RpcError("; ".join(warned) or f"model_read: no value for '{name}'")
        return value

    def write_variable(self, name: str, value: Any) -> None:
        """Set one model variable. Control Center checks the name, access, type and
        range itself and answers a refusal with an error.

        Raises:
            RpcTimeout: If no answer came: Control Center may still apply the write
            RpcError: If Control Center refused it
        """
        result, warned = self._request(WRITE_METHOD, {"model_variable": name, "new_value": value})
        if result is False:  # the API's other way to say no; success answers None
            raise RpcError("; ".join(warned) or f"{WRITE_METHOD}: refused")
