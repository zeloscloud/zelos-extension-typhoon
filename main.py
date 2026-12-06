#!/usr/bin/env python3
"""Zelos Typhoon HIL Extension - CLI entry point.

Modes:

1. App mode (default): configuration comes from the Zelos App
2. Demo mode: built-in demo model, no Control Center
3. CLI trace mode: settings on the command line

Examples:
    uv run main.py                                   # app mode
    uv run main.py demo                              # demo model
    uv run main.py trace                             # the running Control Center
    uv run main.py trace --include 'machine 1.*' -i 0.05
"""

from __future__ import annotations

import logging
import time

import rich_click as click

from zelos_extension_typhoon import ACTION_PREFIX as _ACTION_PREFIX
from zelos_extension_typhoon.cli import app as app_mode

#: Re-exported so a packaging-time action inventory - which reads this entry
#: module - sees the same namespace the live registration uses. See the
#: definition in `zelos_extension_typhoon/__init__.py`.
ACTION_PREFIX = _ACTION_PREFIX

# UTC ISO 8601 with ms, matching the SDK's Rust tracing lines in the same log stream
logging.Formatter.converter = time.gmtime
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s.%(msecs)03dZ %(levelname)5s %(name)s: %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logger = logging.getLogger(__name__)


@click.group(invoke_without_command=True)
@click.option("--demo", is_flag=True, help="Run in demo mode with the built-in demo model")
@click.pass_context
def cli(ctx: click.Context, demo: bool) -> None:
    """Zelos Typhoon HIL Extension - trace the signals of a running simulation.

    Without a subcommand this starts in app mode using the configuration saved
    by the Zelos App. Use --demo or the 'demo' subcommand for the demo model,
    and 'trace' for direct CLI access.
    """
    if ctx.invoked_subcommand is None:
        app_mode.run_app_mode(demo=demo)


@cli.command()
def demo() -> None:
    """Run against the built-in demo model.

    A simulated inverter driving an induction machine, traced in-process. No
    Control Center required.
    """
    app_mode.run_app_mode(demo=True)


@cli.command()
@click.option(
    "--poll-interval", "-i", type=float, default=0.1, show_default=True, help="Signal poll (s)"
)
@click.option("--include", multiple=True, help="Name glob to trace (repeatable)")
@click.option("--exclude", multiple=True, help="Name glob not traced (repeatable)")
@click.option("--timeout", type=float, default=3.0, show_default=True, help="Wait for one call (s)")
@click.option("--prefix", default="Typhoon", show_default=True, help="Trace source")
def trace(
    poll_interval: float,
    include: tuple[str, ...],
    exclude: tuple[str, ...],
    timeout: float,
    prefix: str,
) -> None:
    """Trace the simulation of the Control Center running on this computer.

    Attaches to it; nothing is started or loaded, and tracing only reads.

    \b
    Examples:
        uv run main.py trace
        uv run main.py trace --include 'machine 1.*' --exclude '*PWM*' -i 0.05
    """
    logger.info("Starting Typhoon HIL trace")
    app_mode.run_config(
        {
            "poll_interval": poll_interval,
            "include": list(include),
            "exclude": list(exclude),
            "advanced": {"prefix": prefix, "timeout": timeout},
        }
    )


if __name__ == "__main__":
    cli()
