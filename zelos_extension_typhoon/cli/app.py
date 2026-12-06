"""App mode: run from the Zelos App's saved config, or demo mode.

Startup problems are one logger.error line plus exit 1; tracebacks are for bugs.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
from typing import Any

import zelos_sdk
from zelos_sdk.extensions import ConfigValidationError, load_config

from zelos_extension_typhoon import ACTION_PREFIX
from zelos_extension_typhoon import actions as typhoon_actions
from zelos_extension_typhoon.client import TyphoonClient, TyphoonRunner, install_log_handler

logger = logging.getLogger(__name__)

# A forced exit flushes the trace this long, then leaves; the bound on shutdown is ~3 s.
FORCED_FLUSH_TIMEOUT = 0.3

DEFAULT_PREFIX = "Typhoon"

#: Defaults of the schema's `advanced` object.
ADVANCED_DEFAULTS: dict[str, Any] = {
    "prefix": DEFAULT_PREFIX,
    "timeout": 3.0,
    "log_level": "INFO",
    "demo": False,
}

#: Defaults of the top-level settings.
DEFAULTS: dict[str, Any] = {
    "poll_interval": 0.1,
    "include": [],
    "exclude": [],
}


def resolve(config: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """(TyphoonClient arguments, advanced) from an app-shaped config."""
    advanced = {**ADVANCED_DEFAULTS, **(config.get("advanced") or {})}
    settings = {**DEFAULTS, **{k: v for k, v in config.items() if k != "advanced"}}
    prefix = str(advanced["prefix"]).strip()
    advanced["prefix"] = (
        zelos_sdk.sanitize_name(prefix, kind="source") if prefix else DEFAULT_PREFIX
    )
    return (
        {
            "poll_interval": float(settings["poll_interval"]),
            "include": list(settings["include"]),
            "exclude": list(settings["exclude"]),
            "timeout": float(advanced["timeout"]),
        },
        advanced,
    )


def build_client(kwargs: dict[str, Any]) -> TyphoonClient:
    try:
        return TyphoonClient(**kwargs)
    except ValueError as e:
        logger.error("Invalid configuration: %s", e)
        sys.exit(1)


def apply_log_level(level_name: str) -> None:
    """Apply the configured log level, falling back to INFO on a bad value."""
    level = getattr(logging, str(level_name).upper(), None)
    if not isinstance(level, int):
        logger.warning("Invalid log level '%s', using INFO", level_name)
        level = logging.INFO
    logging.getLogger().setLevel(level)


def serve(client: TyphoonClient, prefix: str) -> None:
    """Publish the action surface, then trace the simulation until shutdown.

    Actions register before `init()`: registered later they may never be
    advertised. The source is a plain TraceSource, not init's global one, which
    the SDK holds for the process: rotation must be able to drop it.
    """
    runner = TyphoonRunner(client)
    typhoon_actions.set_client(client)
    typhoon_actions.register_actions(zelos_sdk.actions_registry)
    source = zelos_sdk.TraceSource(prefix)
    handler = install_log_handler(source)
    logger.info("Trace source: %s", prefix)
    zelos_sdk.init(name=ACTION_PREFIX, actions=True)

    client.start(source, handler)
    runner.run()
    if runner.wedged:
        # A Control Center call did not return in time; a normal exit would join
        # the worker (atexit) and then finalize sockets it left open, for as long
        # as that takes. Flush what we can and leave.
        logger.warning("Control Center call did not return; forcing exit")
        flushed = _flush_trace(client)
        logger.warning("Forced exit; trace flush %s", "completed" if flushed else "timed out")
        logging.shutdown()
        os._exit(0)


def _flush_trace(client: TyphoonClient) -> bool:
    """Flush the trace source for at most FORCED_FLUSH_TIMEOUT; True if that finished.

    On a daemon thread: a flush has no timeout of its own.
    """
    source = client._source
    done = threading.Event()

    def flush() -> None:
        if source is not None:
            source.flush()
        done.set()

    threading.Thread(target=flush, daemon=True).start()
    return done.wait(FORCED_FLUSH_TIMEOUT)


def run_config(config: dict[str, Any], demo: bool = False) -> None:
    """Resolve an app-shaped config and serve it; `demo` (the CLI's `demo` / `--demo`,
    or Advanced > Demo) replaces Control Center with the built-in demo model."""
    kwargs, advanced = resolve(config)
    apply_log_level(advanced["log_level"])
    if demo or advanced["demo"]:
        from zelos_extension_typhoon.demo import DemoLink, DemoModel

        logger.info("Demo mode: using the built-in demo model")
        kwargs["link"] = DemoLink(DemoModel())
    serve(build_client(kwargs), advanced["prefix"])


def run_app_mode(demo: bool = False) -> None:
    """Run the extension with configuration from the Zelos App.

    Args:
        demo: If True, run the built-in demo model instead of attaching to Control Center
    """
    try:
        config = load_config()
    except ConfigValidationError as e:
        logger.error("Invalid configuration: %s", "; ".join(m.strip(" •") for m in e.errors))
        sys.exit(1)
    run_config(config, demo)
