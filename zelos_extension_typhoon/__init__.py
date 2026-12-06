"""Zelos Typhoon HIL Extension - Typhoon HIL Control Center support for Zelos.

This extension provides:
- The running simulation traced: every analog and digital signal, polled by name
- Attach only: Control Center is never started, no model is loaded, started or stopped
- Re-discovery when the model is loaded, changed or unloaded
- Zelos SDK integration for trace events, read actions and one write action
- Demo model for testing without Control Center
"""

from zelos_extension_typhoon.client import TyphoonClient

#: Action namespace for this extension. Single source for both surfaces - the
#: live registration (`zelos_sdk.init(name=ACTION_PREFIX)`) and the at-rest
#: inventory the packaging step dumps from `main.py`, which re-exports this.
#: A mismatch would silently produce two unrelated action trees.
#:
#: Matches `name` in `extension.toml`, which is what a user sees in the
#: extension list, so the address they read there is the address they type.
ACTION_PREFIX = "Typhoon HIL"

__all__ = ["ACTION_PREFIX", "TyphoonClient"]

__version__ = "0.1.0"
