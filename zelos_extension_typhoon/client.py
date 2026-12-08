"""Control Center client with Zelos SDK integration: one simulation, traced until shutdown.

Attach only. The jobs here only read; the one write is an action's (`submit` with
`write=True`). Every link call runs on the client's one worker thread (requests
serialized; the link's sockets belong to it). The event loop schedules the jobs and
logs; actions submit to the same worker.

Control Center serializes API calls across its clients, so every call made here can
delay the user's own script: a poll is at most two calls, state and simulation time
are read once a second, the model is described only when it may have changed, and
after each job Control Center is left alone for as long as the job took.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import math
import signal
import time
from collections.abc import Awaitable, Callable, Sequence
from functools import partial
from pathlib import PureWindowsPath
from typing import Any

import zelos_sdk
from zelos_sdk import schemas
from zelos_sdk.hooks.logging import TraceLoggingHandler

from zelos_extension_typhoon import model as mdl
from zelos_extension_typhoon.link import (
    Disconnected,
    Link,
    NotRunning,
    RpcError,
    RpcTimeout,
    ThccLink,
)
from zelos_extension_typhoon.model import HEALTH_EVENT, LOG_EVENT, NameFilter, Signal, State

logger = logging.getLogger(__name__)

# Pause between two listens for Control Center's announcement.
RETRY_INTERVAL = 3.0
# Ceiling on the detach at shutdown: a call that never returns must not make the
# process unkillable.
SHUTDOWN_TIMEOUT = 3.0
# Unclassified failures of one job in a row that force a re-attach.
FAILURES_BEFORE_REATTACH = 5
# An action waits three call timeouts (`action_wait`) and must answer inside the
# agent's 30 s action deadline: past it the caller is told of a timeout while a
# write could still go out.
MAX_TIMEOUT = 5.0
# Simulation time refused this many state reads in a row with a model loaded: this
# Control Center gives none, and the model is traced without it.
SIM_TIME_REFUSALS = 3
# The delivered rate is judged over at least this many poll intervals.
RATE_POLLS = 4
# The state read doubles as the liveness probe.
HEALTH_INTERVAL = 1.0
# Idle time after a job, as a multiple of what the job took: the jobs use at most
# 1 / (1 + IDLE_RATIO) of Control Center's API time. Calls are serialized across
# its clients: the slower they are, the more each one here costs the others.
IDLE_RATIO = 1.0
# Delivered poll rate, as a share of the configured one, where pacing is reported
# and where the report is withdrawn.
PACED_BELOW, PACED_ABOVE = 0.5, 0.8

HEALTH_FIELDS: list[tuple[str, zelos_sdk.DataType, str]] = [
    ("connected", zelos_sdk.DataType.Boolean, ""),
    ("state", zelos_sdk.DataType.String, ""),
    ("model", zelos_sdk.DataType.String, ""),
    ("signals", zelos_sdk.DataType.UInt32, ""),
    ("polls", zelos_sdk.DataType.UInt64, ""),
    ("errors", zelos_sdk.DataType.UInt32, ""),
    ("poll_ms", zelos_sdk.DataType.Float64, "ms"),
    ("poll_rate", zelos_sdk.DataType.Float64, "Hz"),
    ("sim_time", zelos_sdk.DataType.Float64, "s"),
    ("last_error", zelos_sdk.DataType.String, ""),
]

Declared = tuple[str, zelos_sdk.DataType, str]


def install_log_handler(source: zelos_sdk.TraceSource) -> TraceLoggingHandler:
    """Route INFO and above into the trace; DEBUG would flood it."""
    handler = TraceLoggingHandler(source)
    handler.setLevel(logging.INFO)
    logging.getLogger().addHandler(handler)
    return handler


def describe_error(error: BaseException) -> str:
    """One line for a log or an action result."""
    return str(error) or error.__class__.__name__


class NotSent(TimeoutError):
    """A request timed out still queued behind another: cancelled, never sent."""


class MaybeApplied(TimeoutError):
    """A write was sent and not answered in time: Control Center may still apply it."""


class _Job:
    """A periodic request: health, the signal poll."""

    def __init__(self, period: float, run: Callable[[], Awaitable[None]]) -> None:
        self.due = time.monotonic()
        self.period = period
        self.run = run
        self.failures = 0


class TyphoonClient:
    """Traces the signals of the simulation Control Center holds into a trace source."""

    def __init__(
        self,
        poll_interval: float = 0.1,
        include: Sequence[str] = (),
        exclude: Sequence[str] = (),
        timeout: float = 3.0,
        retry_interval: float = RETRY_INTERVAL,
        link: Link | None = None,
    ) -> None:
        """
        Args:
            poll_interval: Signal poll period, seconds
            include: Name globs to trace; empty traces everything
            exclude: Name globs not traced; win over include
            timeout: Wait for one Control Center call, seconds
            retry_interval: Pause between two listens for Control Center, seconds
            link: The link (demo, tests); default the Control Center on this computer

        Raises:
            ValueError: If an interval or a filter is invalid
        """
        if poll_interval <= 0:
            raise ValueError(f"poll_interval must be positive, got {poll_interval}")
        if not 0 < timeout <= MAX_TIMEOUT:
            raise ValueError(f"timeout must be within 0 to {MAX_TIMEOUT:g} s, got {timeout}")
        self.poll_interval = poll_interval
        self.filters = NameFilter.parse(include, exclude)
        self.timeout = timeout
        self.retry_interval = retry_interval
        self._link: Link = link if link is not None else ThccLink(timeout)

        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="thcc"
        )
        self.wedged = False  # shutdown gave up on a call that had not returned
        self._stop_event: asyncio.Event | None = None
        self._connected = False
        self._attach_error = ""  # the attach failure already logged for this wait
        self._timeout = ""  # a job's timeout, until the next attach explains it
        self.last_error: str | None = None
        self.version = ""
        self.info: dict[str, Any] = {}
        self.state = State.DISCONNECTED
        self.sim_time: float | None = None

        # What the model holds, and what is traced. An analog and a digital signal
        # can share a name.
        self.signals: list[Signal] = []
        self._traced: set[Signal] = set()
        self._analog: list[Signal] = []
        self._digital: list[Signal] = []
        self._described = False  # the model as it is now has been described
        self._logged: tuple[Any, ...] | None = None  # the model line last logged
        self._refusal = ""  # a refused read's text, judged at the next state read
        self._no_sim_time = 0  # simulation time refusals in a row
        self._health_job = _Job(HEALTH_INTERVAL, self._poll_health)
        self._poll_job = _Job(self.poll_interval, self._poll)
        self._poll_count = 0
        self._error_count = 0
        self._poll_ms = 0.0
        self._poll_rate = 0.0  # delivered, over the last health period
        self._rate_mark = (time.monotonic(), 0)  # (when, poll count) it was last taken
        self._paced = False  # delivering well under the configured rate
        self._idle_until = 0.0  # no job before this: see IDLE_RATIO

        # Trace plumbing; see start / _rotate_source.
        self._source: zelos_sdk.TraceSource | None = None
        self._log_handler: TraceLoggingHandler | None = None
        self._trace_events: dict[str, Any] = {}
        self._declared: dict[str, list[Declared]] = {}

    # ─── Trace source ───────────────────────────────────────────────────────

    def start(self, source: zelos_sdk.TraceSource, log_handler: TraceLoggingHandler | None) -> None:
        """Declare the health event on `source`; the log handler follows rotations."""
        self._source, self._log_handler = source, log_handler
        self._trace_events, self._declared = {}, {}
        self._declare(HEALTH_EVENT, list(HEALTH_FIELDS))

    def _declare(self, event: str, fields: list[Declared]) -> None:
        assert self._source is not None
        self._trace_events[event] = self._source.add_event(
            event, [zelos_sdk.TraceEventFieldMetadata(*f) for f in fields]
        )
        self._declared[event] = fields  # after: a refused schema is not declared

    def _declare_events(self, events: dict[str, list[Signal]]) -> list[str]:
        """Declare new events; a declared event whose fields changed takes the new set
        (a rotation follows: a declared schema is fixed per TraceSource instance).

        Returns:
            Fields added to or removed from declared events, as `+event/name` / `-event/name`
        """
        changed = []
        for event, declared in self._declared.items():
            if event != HEALTH_EVENT and event not in events and declared:
                changed += [f"-{event}/{f[0]}" for f in declared]
                self._declared[event] = []
        for event, signals in events.items():
            fields: list[Declared] = [
                (s.field, zelos_sdk.DataType.Int32 if s.digital else zelos_sdk.DataType.Float64, "")
                for s in signals
            ]
            declared = self._declared.get(event)
            if declared is None:
                self._declare(event, fields)
            elif set(fields) != set(declared):
                # By name and type: a name can move between analog and digital.
                changed += [f"+{event}/{f[0]}" for f in fields if f not in declared]
                changed += [f"-{event}/{f[0]}" for f in declared if f not in fields]
                self._declared[event] = fields
        return changed

    def _rotate_source(self) -> None:
        """Move to a new segment of the same source. Synchronous: no await between the
        last write and the switch."""
        assert self._source is not None
        handler = self._log_handler
        with handler.lock if handler else contextlib.nullcontext():
            name = self._source.name
            self._source.flush()
            self._source, self._trace_events = None, {}
            if handler:
                handler.trace_source = handler.trace_event = None
            try:
                source = zelos_sdk.TraceSource(name)
                events = {
                    event: source.add_event(
                        event, [zelos_sdk.TraceEventFieldMetadata(*f) for f in fs]
                    )
                    for event, fs in self._declared.items()
                    if fs
                }
                self._source, self._trace_events = source, events
            except Exception:
                # A refused schema must not leave the client without a source: start
                # over on a new one; the next description declares its events again.
                source = None
                self.start(zelos_sdk.TraceSource(name), handler)
                raise
            finally:
                if handler:
                    handler.trace_source = self._source
                    handler.trace_event = self._source.add_event(LOG_EVENT, schemas.Log)

    # ─── Worker thread ──────────────────────────────────────────────────────

    async def _call(self, fn: Callable[..., Any], *args: Any) -> Any:
        """Run a blocking link call on the worker, from the loop."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, partial(fn, *args))

    @property
    def action_wait(self) -> float:
        """How long an action waits for its answer: a slow call or two of its own
        and the request ahead of it."""
        return 3 * self.timeout

    def submit(self, fn: Callable[..., Any], *args: Any, write: bool = False) -> Any:
        """Run `fn(link, *args)` on the worker from an action thread.

        Raises:
            RuntimeError: If Control Center is not attached, or not answering
            NotSent: If the wait ran out with the request still queued (cancelled)
            MaybeApplied: If the wait ran out on a write that had started
            TimeoutError: If the wait ran out on a read
        """
        self._require_attached()
        wait = self.action_wait
        future = self._executor.submit(fn, self._link, *args)
        # Not `result(timeout=)`: a TimeoutError `fn` raises is its own verdict.
        if concurrent.futures.wait([future], timeout=wait).done:
            return future.result()
        if future.cancel():
            raise NotSent(f"not sent: Control Center busy for {wait:g} s with an earlier request")
        if write:
            raise MaybeApplied(
                f"no answer from Control Center within {wait:g} s; it may still apply "
                "the write, read the value to confirm"
            )
        raise TimeoutError(f"no answer from Control Center within {wait:g} s")

    # ─── Attachment and discovery ───────────────────────────────────────────

    async def connect(self) -> bool:
        """Find Control Center and read its state and model; False when it is not
        running or does not answer."""
        try:
            self.version = await self._call(self._link.open)
            self._connected, self._no_sim_time = True, 0
            await self._poll_health()
            now = time.monotonic()
            self._health_job.due, self._poll_job.due = now + HEALTH_INTERVAL, now
            stall, self._timeout = self._timeout, ""
            self.last_error, self._attach_error = stall or None, ""
            if stall:
                # Neither closed nor busy: one request went unanswered, and the trace
                # has a gap for it.
                self._error_count += 1
                logger.warning("Control Center left a request unanswered (%s)", stall)
            logger.info("Attached to Control Center %s (%s)", self.version, self.state.value)
            return True
        except Exception as e:
            self._timeout = ""  # explained: closed, busy, or failing
            self.last_error = describe_error(e)
            # Announcing but silent is what a model load looks like from here: a
            # state, like not running, and not a failure.
            busy = isinstance(e, RpcTimeout)
            if not isinstance(e, NotRunning) and not busy:
                self._error_count += 1
            # Once per reason: this repeats every few seconds while it lasts.
            if self.last_error != self._attach_error:
                self._attach_error = self.last_error
                if isinstance(e, NotRunning):
                    logger.info("%s: waiting for it (nothing is started)", self.last_error)
                elif busy:
                    logger.info("Control Center is busy (%s): waiting for it", self.last_error)
                else:
                    logger.warning("Attaching to Control Center failed: %s", self.last_error)
            self._connected = False  # never attached: nothing to report as detached
            await self.disconnect(State.BUSY if busy else State.DISCONNECTED)
            return False

    async def disconnect(self, state: State = State.DISCONNECTED) -> None:
        was = self._connected
        self._connected = False
        self.state, self.sim_time, self._poll_rate = state, None, 0.0
        self._forget()
        with contextlib.suppress(Exception):
            await self._call(self._link.close)
        self._log_health()
        if was:
            logger.info("Detached from Control Center")

    def _forget(self) -> None:
        """No model to speak of. Declared events stay: the same model loaded again
        continues its segment."""
        self.info, self.signals = {}, []
        self._logged = None
        self._traced, self._analog, self._digital = set(), [], []

    def _describe(self) -> tuple[dict[str, Any], list[Signal]]:
        """Worker thread: the model file and everything it holds."""
        info = self._link.info()
        return info, mdl.to_signals(*self._link.signals())

    async def _discover(self) -> None:
        """Describe the model, select and lay out what is traced, declare it."""
        if self.state is State.NO_MODEL:
            self._forget()
            self._described = True
            return
        self.info, self.signals = await self._call(self._describe)
        signals = self.signals
        events = mdl.layout(s for s in signals if self.filters.keeps(s.name))
        if signals and not events:
            logger.warning("Nothing left after include/exclude; nothing traced")
        changed = self._declare_events(events)
        if changed:
            logger.info("Fields changed %s: new trace segment", ", ".join(changed[:10]))
            self._rotate_source()
        traced = [s for group in events.values() for s in group]
        self._traced = set(traced)
        self._analog = [s for s in traced if not s.digital]
        self._digital = [s for s in traced if s.digital]
        self._described = True
        summary = (
            self._model_name(),
            self.info.get("device", ""),
            sum(1 for s in signals if not s.digital),
            sum(1 for s in signals if s.digital),
            len(self._traced),
            len(events),
        )
        if summary != self._logged:  # once: reads refused for a while describe it every second
            self._logged = summary
            logger.info(
                "Model %s (%s): %d analog and %d digital signals; tracing %d in %d events", *summary
            )

    def _model_name(self) -> str:
        """The model's file name; Control Center reports the path in its own OS's form."""
        return PureWindowsPath(self.info.get("model") or "").name

    # ─── Jobs ───────────────────────────────────────────────────────────────

    async def _poll_health(self) -> None:
        """State and simulation time; the model is described again when it may have
        changed. No model loaded is a state, not a failure."""
        previous, before = self.state, self.sim_time
        self.state = State.of(await self._call(self._link.running))
        loaded = self.state is not State.NO_MODEL
        if previous not in (self.state, State.DISCONNECTED, State.BUSY):
            logger.info("State %s -> %s", previous.value, self.state.value)
        refusal, self._refusal = self._refusal, ""
        if refusal and loaded:
            self._error_count += 1
            if refusal != self.last_error:  # a model that stays wrong is reported once
                logger.warning("Read refused (%s); describing the model again", refusal)
            self.last_error = refusal
        if not loaded:
            self._no_sim_time = 0
        ask = loaded and self._no_sim_time < SIM_TIME_REFUSALS
        try:
            self.sim_time = await self._call(self._link.sim_time) if ask else None
            if ask:
                self._no_sim_time = 0
        except RpcError as e:
            self.sim_time, self._no_sim_time = None, self._no_sim_time + 1
            if self._no_sim_time < SIM_TIME_REFUSALS:
                # A model being unloaded answers so before the state says it is gone:
                # judged, like a refused signal read, at the next state read, and
                # nothing more is asked of it until then.
                self._refusal = describe_error(e)
                self._log_health()
                return
            logger.warning("No simulation time from Control Center (%s): tracing without it", e)
        restarted = None not in (before, self.sim_time) and self.sim_time < before
        # Polled all through the period just ended: its rate can be judged.
        steady = self._described and self.state == previous and not refusal
        if self.state != previous or refusal or restarted:
            self._described = False
        elif self._described and self.state is State.STOPPED:
            # A stopped simulation can be swapped for another model unseen.
            path = await self._call(self._link.model_path)
            self._described = path == self.info.get("model")
        # The flag outlives a failed description: the next state read tries again.
        if not self._described:
            await self._discover()
        self._measure_rate(steady)
        self._log_health()

    def _measure_rate(self, steady: bool) -> None:
        """Delivered poll rate since the last health read. Over a `steady` period,
        says so once when the pacing holds it well under the configured rate, and
        once when it is back."""
        (then, polls), now = self._rate_mark, time.monotonic()
        if steady and now - then < RATE_POLLS * self.poll_interval:
            return  # too few polls were due to tell a rate
        self._rate_mark = (now, self._poll_count)
        self._poll_rate = (self._poll_count - polls) / max(now - then, 1e-3)
        if not steady or not self._traced:
            return
        share = self._poll_rate * self.poll_interval
        if not self._paced and share < PACED_BELOW:
            self._paced = True
            logger.info(
                "Control Center calls are slow (poll %.0f ms): reading at %.1f Hz, not "
                "%.1f Hz, to leave it time for its other clients",
                self._poll_ms,
                self._poll_rate,
                1 / self.poll_interval,
            )
        elif self._paced and share > PACED_ABOVE:
            self._paced = False
            logger.info("Reading at the configured %.1f Hz again", 1 / self.poll_interval)

    async def _poll(self) -> None:
        """Every traced signal in at most two calls (analog, digital), one row per event."""
        if not self._traced:
            return
        started = time.time_ns()
        try:
            analog, digital = await self._call(
                self._link.read, [s.name for s in self._analog], [s.name for s in self._digital]
            )
        except RpcError as e:
            # Refused, or an error reply (a model being unloaded gives one): the model
            # changed or went away since it was described. Read the state now, and
            # hold the poll back so a list that stays wrong is not a discovery per poll.
            self._refusal = describe_error(e)
            now = time.monotonic()
            self._health_job.due, self._poll_job.due = now, now + HEALTH_INTERVAL
            return
        ended = time.time_ns()
        rows: dict[str, dict[str, float | int]] = {}
        # A short reply would shift every value onto the wrong field: raise.
        for s, value in zip(self._analog, analog, strict=True):
            rows.setdefault(s.event, {})[s.field] = float(value)
        for s, value in zip(self._digital, digital, strict=True):
            rows.setdefault(s.event, {})[s.field] = int(value)
        # Stamped mid-request: Control Center gives no sample time on this path.
        stamp = (started + ended) // 2
        for event, values in rows.items():
            trace_event = self._trace_events.get(event)
            if trace_event is not None:
                trace_event.log_at(stamp, **values)
        self._poll_ms = (ended - started) / 1e6
        self._poll_count += 1

    def _log_health(self) -> None:
        event = self._trace_events.get(HEALTH_EVENT)
        if event is None:
            return
        event.log(
            connected=self._connected,
            state=self.state.value,
            model=self._model_name(),
            signals=len(self._traced),
            polls=self._poll_count,
            errors=self._error_count,
            poll_ms=self._poll_ms,
            poll_rate=self._poll_rate,
            sim_time=math.nan if self.sim_time is None else float(self.sim_time),
            last_error=self.last_error or "",
        )

    # ─── Lifecycle ──────────────────────────────────────────────────────────

    async def run_async(self, stop_event: asyncio.Event) -> None:
        """Run the jobs, one request at a time, until `stop_event`. While Control
        Center is not running, keep listening for it."""
        self._stop_event = stop_event
        try:
            while not stop_event.is_set():
                if not self._connected:
                    stopped, connected = await self._or_stop(self.connect())
                    if stopped or (not connected and await self._wait_or_stop(self.retry_interval)):
                        break
                    continue
                job = min(self._health_job, self._poll_job, key=lambda j: j.due)
                start = max(job.due, self._idle_until)
                if await self._wait_or_stop(max(0.0, start - time.monotonic())):
                    break
                # Behind schedule, the next run starts from now rather than bursting.
                started = time.monotonic()
                job.due = max(job.due + job.period, started)
                try:
                    if (await self._or_stop(job.run()))[0]:
                        break
                    job.failures = 0
                    now = time.monotonic()
                    self._idle_until = now + IDLE_RATIO * (now - started)
                except Exception as e:
                    self.last_error = describe_error(e)
                    if isinstance(e, (RpcTimeout, NotRunning)):
                        # Closed, or busy loading a model (or an action's request was
                        # the one left unanswered): the next attach says which, and
                        # counts it as an error when it is neither.
                        self._timeout = self.last_error
                        logger.info("Control Center stopped answering (%s)", self.last_error)
                        await self.disconnect()
                        continue
                    self._error_count += 1
                    if isinstance(e, Disconnected):
                        logger.warning("Control Center lost: %s", self.last_error)
                        await self.disconnect()
                        continue
                    logger.error("Request failed: %s", self.last_error)
                    job.failures += 1
                    if job.failures >= FAILURES_BEFORE_REATTACH:
                        logger.warning("%d failures in a row, attaching again", job.failures)
                        await self.disconnect()
                        job.failures = 0
                        # A failure that survives the re-attach must not flood the log.
                        if await self._wait_or_stop(self.retry_interval):
                            break
        finally:
            self._link.abort()
            try:
                await asyncio.wait_for(self.disconnect(), SHUTDOWN_TIMEOUT)
            except TimeoutError:
                # The link stays open behind the call: only a forced exit is safe now.
                self.wedged = True
                logger.warning(
                    "Control Center call exceeded %.0fs, abandoning it", SHUTDOWN_TIMEOUT
                )
            self._executor.shutdown(wait=False, cancel_futures=True)

    async def _or_stop(self, coro: Awaitable[Any]) -> tuple[bool, Any]:
        """(True, None) if shutdown wins, `coro` cancelled; else (False, its result)."""
        assert self._stop_event is not None
        work = asyncio.ensure_future(coro)
        stop = asyncio.ensure_future(self._stop_event.wait())
        try:
            await asyncio.wait({work, stop}, return_when=asyncio.FIRST_COMPLETED)
            if work.done():
                return False, work.result()
            return True, None
        finally:
            stop.cancel()
            if not work.done():
                work.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await work

    async def _wait_or_stop(self, seconds: float) -> bool:
        """Wait up to `seconds`; True if shutdown was requested meanwhile."""
        assert self._stop_event is not None
        try:
            await asyncio.wait_for(self._stop_event.wait(), seconds)
        except TimeoutError:
            return False
        return True

    # ─── Action support ─────────────────────────────────────────────────────

    def _require_attached(self) -> None:
        # Busy until a state read answers, also while an attach is being tried.
        if self.state is State.BUSY:
            raise RuntimeError("Control Center is not answering")
        if not self._connected:
            raise RuntimeError("not attached to Control Center")

    def signal(self, name: str) -> Signal:
        self._require_attached()
        found = next((s for s in self.signals if s.name in (name, name.strip())), None)
        if found is None:
            raise mdl.unknown("signal", name, (s.name for s in self.signals))
        return found

    def describe(self, signal: Signal) -> dict[str, Any]:
        traced = signal in self._traced
        return {
            "name": signal.name,
            "kind": signal.kind,
            "device": signal.device,
            "event": signal.event if traced else "",
            "field": signal.field if traced else "",
        }

    def status(self) -> dict[str, Any]:
        digital = sum(1 for s in self.signals if s.digital)
        return {
            "connected": self._connected,
            "control_center_version": self.version,
            "model": self.info.get("model", ""),
            "device": self.info.get("device", ""),
            "state": self.state.value,
            "sim_time": self.sim_time,
            "sim_step": self.info.get("sim_step"),
            "analog_signals": len(self.signals) - digital,
            "digital_signals": digital,
            "traced_signals": len(self._traced),
            "poll_interval": self.poll_interval,
            "polls": self._poll_count,
            "poll_ms": round(self._poll_ms, 3),
            "poll_rate": round(self._poll_rate, 2),
            "errors": self._error_count,
            "last_error": self.last_error,
        }


class TyphoonRunner:
    """The event loop the client runs in: signals and stop."""

    def __init__(self, client: TyphoonClient) -> None:
        self.client = client
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event = asyncio.Event()
        self.wedged = False  # shutdown gave up on a call: the process must be forced out

    def run(self) -> None:
        """Run the client until shutdown (blocking)."""
        asyncio.run(self.run_async())

    async def run_async(self) -> None:
        self._loop = asyncio.get_running_loop()
        remove_signal_handlers = self._install_signal_handlers()
        try:
            await self.client.run_async(self._stop_event)
        finally:
            remove_signal_handlers()
            self.wedged = self.client.wedged

    def stop(self) -> None:
        """Request shutdown. Safe from any thread, including a signal handler."""
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._stop_event.set)
        else:
            self._stop_event.set()

    def _install_signal_handlers(self) -> Callable[[], None]:
        """Set the stop event on SIGTERM/SIGINT/SIGBREAK; returns the uninstaller."""
        loop, event = self._loop, self._stop_event
        if loop is None:
            return lambda: None

        def request_stop() -> None:
            logger.info("Shutdown signal received, stopping")
            event.set()

        installed: list[int] = []
        replaced: dict[int, Any] = {}
        sigs = [signal.SIGTERM, signal.SIGINT]
        if hasattr(signal, "SIGBREAK"):  # Windows: CTRL_BREAK_EVENT
            sigs.append(signal.SIGBREAK)
        for sig in sigs:
            try:
                loop.add_signal_handler(sig, request_stop)
                installed.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                # Windows (the agent stops an extension there with Ctrl+C), or off
                # the main thread.
                with contextlib.suppress(ValueError, OSError):
                    replaced[sig] = signal.signal(
                        sig, lambda *_: loop.call_soon_threadsafe(request_stop)
                    )

        def remove() -> None:
            for sig in installed:
                with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                    loop.remove_signal_handler(sig)
            for sig, prior in replaced.items():
                with contextlib.suppress(ValueError, OSError, TypeError):
                    signal.signal(sig, prior if prior is not None else signal.SIG_DFL)

        return remove
