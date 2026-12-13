"""Upgrades for tools that ship their own update command.

A tool marked ``self_updates`` updates itself, but some only do so when run
interactively. When the tool also names ``self_update_args``, code-aide runs
that command (for example ``agy update``) instead of re-running the installer.
"""

import shutil
from typing import Any, Dict, List, Optional

from code_aide import macos_quarantine
from code_aide.console import error, run_command

# The update command downloads and verifies a release, so allow it far
# longer than a version probe.
SELF_UPDATE_TIMEOUT_SECONDS = 600


def get_self_update_args(tool_config: Dict[str, Any]) -> Optional[List[str]]:
    """Return the arguments of a self-updating tool's update command, if any.

    Only tools marked ``self_updates`` qualify; an empty or missing
    ``self_update_args`` means code-aide cannot trigger the update itself.
    """
    if not tool_config.get("self_updates"):
        return None
    args = tool_config.get("self_update_args")
    if not args:
        return None
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ValueError(
            f"self_update_args for {tool_config.get('name')} must be a list of strings"
        )
    return list(args)


def run_self_update(_name: str, cfg: Dict[str, Any], _detail: Optional[str]) -> bool:
    """Run the tool's own update command, then clear macOS quarantine.

    Matches the upgrade handler signature in
    :mod:`code_aide.operation_handlers`. A non-zero exit raises
    ``CalledProcessError`` for the caller to report.
    """
    args = get_self_update_args(cfg)
    if args is None:
        error(f"{cfg['name']} has no self-update command configured")
        return False
    command = shutil.which(cfg["command"])
    if not command:
        error(f"Could not find {cfg['command']} on PATH to run its update command")
        return False
    run_command(
        [command, *args],
        capture=False,
        timeout=SELF_UPDATE_TIMEOUT_SECONDS,
    )
    return macos_quarantine.clear_script_quarantine(cfg)


def describe_self_update(cfg: Dict[str, Any]) -> str:
    """Return the update command line for display, such as ``agy update``."""
    return " ".join([cfg["command"], *(get_self_update_args(cfg) or [])])
