"""Status helpers for installed tools and version reporting."""

import logging
import shutil
import subprocess
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, Dict, Optional, TypedDict

from code_aide.detection import (
    DetectedInstallInfo,
    PackageVersionInfo,
    detect_install_method,
    get_brew_package_info,
    get_pkg_package_info,
    get_system_package_info,
    is_install_method_deprecated,
)
from code_aide.install_types import (
    InstallMethod,
    parse_install_method,
    parse_install_type,
)
from code_aide.app_bundle import bundle_version, is_app_bundle_tool, tool_location
from code_aide.prereqs import is_tool_installed
from code_aide.self_update import get_self_update_args
from code_aide.status_print import (
    print_brew_version_status,  # noqa: F401  (re-exported)
    print_pkg_version_status,  # noqa: F401  (re-exported)
    print_system_version_status,  # noqa: F401  (re-exported)
)
from code_aide.versions import (
    extract_version_from_string,
    normalize_version,
    status_version_matches_latest,
    version_is_newer,
)

_logger = logging.getLogger(__name__)


class ToolStatus(TypedDict, total=False):
    """Observed runtime status for one tool."""

    installed: bool
    version: str | None
    user: str | None
    usage: str | None
    errors: list[str]
    # Why the installed tool's version could not be read, if it couldn't.
    version_error: str | None


InstallInfo = DetectedInstallInfo
PackageInfo = PackageVersionInfo


class UpgradeDecision(Enum):
    """Normalized upgrade decision used by status and upgrade selection."""

    CURRENT = auto()
    UPGRADE = auto()
    MIGRATION = auto()
    PACKAGE_MANAGED = auto()
    SELF_UPDATING = auto()
    NOT_INSTALLED = auto()
    UNKNOWN = auto()


class VersionDisplayState(Enum):
    """Version relationship for CLI display."""

    UP_TO_DATE = auto()
    OUTDATED = auto()
    UNAVAILABLE = auto()


@dataclass(frozen=True)
class ToolUpgradeAssessment:
    """Typed evaluation result for one tool."""

    decision: UpgradeDecision
    version_state: VersionDisplayState
    actionable_by_upgrade: bool
    latest_version: Optional[str]
    installed_version: Optional[str]
    install_method: Optional[InstallMethod]
    install_detail: Optional[str]
    status: ToolStatus
    package_info: Optional[PackageInfo] = None


class ToolUpgradeEvaluator:
    """Evaluate one tool consistently for status and default upgrade."""

    def __init__(
        self,
        tool_name: str,
        tool_config: Dict[str, Any],
        *,
        status: Optional[ToolStatus] = None,
        install_info: Optional[InstallInfo] = None,
        package_info: Optional[PackageInfo] = None,
        tool_path: Optional[str] = None,
    ) -> None:
        self.tool_name = tool_name
        self.tool_config = tool_config
        self._status = status
        self._install_info = install_info
        self._package_info = package_info
        self._tool_path = tool_path

    def evaluate(self) -> ToolUpgradeAssessment:
        """Return the normalized typed result for this tool."""
        status = self._get_status()
        if not status.get("installed", True):
            return self._result(
                decision=UpgradeDecision.NOT_INSTALLED,
                version_state=VersionDisplayState.UNAVAILABLE,
                status=status,
            )

        install_info = self._get_install_info()
        method = parse_install_method(install_info.get("method"))
        configured = parse_install_type(self.tool_config.get("install_type"))
        package_info = self._get_package_info(method, install_info)
        version_state = self._catalog_version_state(status.get("version"))

        if is_install_method_deprecated(method, configured):
            return self._result(
                decision=UpgradeDecision.MIGRATION,
                version_state=version_state,
                status=status,
                install_info=install_info,
                package_info=package_info,
            )

        if method in (InstallMethod.BREW_FORMULA, InstallMethod.BREW_CASK):
            return self._evaluate_brew(status, install_info, package_info)

        if method == InstallMethod.PKG:
            return self._evaluate_brew(status, install_info, package_info)

        if method == InstallMethod.SYSTEM:
            return self._result(
                decision=UpgradeDecision.PACKAGE_MANAGED,
                version_state=self._system_version_state(
                    status.get("version"), package_info
                ),
                status=status,
                install_info=install_info,
                package_info=package_info,
            )

        return self._evaluate_catalog(status, install_info, package_info)

    def _evaluate_brew(
        self,
        status: ToolStatus,
        install_info: InstallInfo,
        package_info: Optional[PackageInfo],
    ) -> ToolUpgradeAssessment:
        cli_version = status.get("version")
        if cli_version and package_info and package_info.get("outdated") is True:
            return self._result(
                decision=UpgradeDecision.UPGRADE,
                version_state=VersionDisplayState.OUTDATED,
                status=status,
                install_info=install_info,
                package_info=package_info,
            )

        if cli_version and package_info and package_info.get("outdated") is False:
            return self._result(
                decision=UpgradeDecision.CURRENT,
                version_state=VersionDisplayState.UP_TO_DATE,
                status=status,
                install_info=install_info,
                package_info=package_info,
            )

        return self._evaluate_catalog(status, install_info, package_info)

    def _evaluate_catalog(
        self,
        status: ToolStatus,
        install_info: InstallInfo,
        package_info: Optional[PackageInfo],
    ) -> ToolUpgradeAssessment:
        version_state = self._catalog_version_state(status.get("version"))
        # A self-updating tool with its own update command is upgraded like
        # any other tool; without one, code-aide can only wait for it.
        if (
            self.tool_config.get("self_updates")
            and get_self_update_args(self.tool_config) is None
        ):
            decision = (
                UpgradeDecision.CURRENT
                if version_state == VersionDisplayState.UP_TO_DATE
                else UpgradeDecision.SELF_UPDATING
            )
            return self._result(
                decision=decision,
                version_state=version_state,
                status=status,
                install_info=install_info,
                package_info=package_info,
            )

        if version_state == VersionDisplayState.UP_TO_DATE:
            decision = UpgradeDecision.CURRENT
        elif version_state == VersionDisplayState.OUTDATED:
            decision = UpgradeDecision.UPGRADE
        else:
            decision = UpgradeDecision.UNKNOWN

        return self._result(
            decision=decision,
            version_state=version_state,
            status=status,
            install_info=install_info,
            package_info=package_info,
        )

    def _result(
        self,
        *,
        decision: UpgradeDecision,
        version_state: VersionDisplayState,
        status: ToolStatus,
        install_info: Optional[InstallInfo] = None,
        package_info: Optional[PackageInfo] = None,
    ) -> ToolUpgradeAssessment:
        if install_info is None:
            install_info = {"method": None, "detail": None}

        return ToolUpgradeAssessment(
            decision=decision,
            version_state=version_state,
            actionable_by_upgrade=decision
            in (UpgradeDecision.UPGRADE, UpgradeDecision.MIGRATION),
            latest_version=self.tool_config.get("latest_version"),
            installed_version=status.get("version"),
            install_method=parse_install_method(install_info.get("method")),
            install_detail=install_info.get("detail"),
            status=status,
            package_info=package_info,
        )

    def _get_status(self) -> ToolStatus:
        if self._status is None:
            self._status = get_tool_status(self.tool_name, self.tool_config)
        self._status.setdefault("installed", True)
        self._status.setdefault("errors", [])
        return self._status

    def _get_install_info(self) -> InstallInfo:
        if self._install_info is None:
            self._install_info = detect_install_method(self.tool_name)
        return {
            "method": parse_install_method(self._install_info.get("method")),
            "detail": self._install_info.get("detail"),
        }

    def _get_package_info(
        self, method: Optional[InstallMethod], install_info: InstallInfo
    ) -> Optional[PackageInfo]:
        if self._package_info is not None:
            return {
                "package": self._package_info.get("package"),
                "installed_version": self._package_info.get("installed_version"),
                "available_version": self._package_info.get("available_version"),
                "available_date": self._package_info.get("available_date"),
                "outdated": self._package_info.get("outdated"),
            }

        if method in (InstallMethod.BREW_FORMULA, InstallMethod.BREW_CASK):
            self._package_info = get_brew_package_info(
                method, install_info.get("detail")
            )
        elif method == InstallMethod.PKG:
            pkg_name = install_info.get("detail") or self.tool_config.get(
                "freebsd_port"
            )
            pkg_repo = self.tool_config.get("freebsd_pkg_repo")
            self._package_info = (
                get_pkg_package_info(pkg_name, repo=pkg_repo) if pkg_name else None
            )
        elif method == InstallMethod.SYSTEM:
            tool_path = self._tool_path or (
                tool_location(self.tool_config)
                if is_app_bundle_tool(self.tool_config)
                else shutil.which(self.tool_config["command"])
            )
            self._package_info = (
                get_system_package_info(tool_path) if tool_path else None
            )
        else:
            self._package_info = None

        return self._package_info

    def _catalog_version_state(self, cli_version: Optional[str]) -> VersionDisplayState:
        latest_version = self.tool_config.get("latest_version")
        if not cli_version or not latest_version:
            return VersionDisplayState.UNAVAILABLE

        if _version_matches_or_exceeds_latest(cli_version, latest_version):
            return VersionDisplayState.UP_TO_DATE

        return VersionDisplayState.OUTDATED

    @staticmethod
    def _system_version_state(
        cli_version: Optional[str], package_info: Optional[PackageInfo]
    ) -> VersionDisplayState:
        if not cli_version:
            return VersionDisplayState.UNAVAILABLE

        if not package_info:
            return VersionDisplayState.UP_TO_DATE

        avail_ver = package_info.get("available_version")
        installed_ver = extract_version_from_string(cli_version)
        if not avail_ver or not installed_ver:
            return VersionDisplayState.UP_TO_DATE

        normalized_available = normalize_version(avail_ver)
        if installed_ver == normalized_available or version_is_newer(
            installed_ver, normalized_available
        ):
            return VersionDisplayState.UP_TO_DATE

        return VersionDisplayState.OUTDATED


def _version_matches_or_exceeds_latest(
    cli_version: Optional[str], latest_version: Optional[str]
) -> bool:
    """Return True when the installed version should be treated as current."""
    if not cli_version or not latest_version:
        return False

    if status_version_matches_latest(cli_version, latest_version):
        return True

    installed_ver = extract_version_from_string(cli_version)
    return bool(installed_ver and version_is_newer(installed_ver, latest_version))


def get_tool_status(tool_name: str, tool_config: Dict[str, Any]) -> ToolStatus:
    """Get status information for a specific tool."""
    status_info: ToolStatus = {
        "installed": is_tool_installed(tool_name),
        "version": None,
        "user": None,
        "usage": None,
        "errors": [],
        "version_error": None,
    }

    if not status_info["installed"]:
        return status_info

    if is_app_bundle_tool(tool_config):
        bundle = tool_location(tool_config)
        status_info["version"] = bundle_version(bundle) if bundle else None
        if not status_info["version"]:
            status_info["version_error"] = "could not read the app's Info.plist"
        return status_info

    command = tool_config["command"]
    version_args = tool_config.get("version_args", ["--version"])
    cmd = [command] + version_args
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        # Some tools print their version to stderr; prefer stdout.
        output = result.stdout.strip() or result.stderr.strip()
        if result.returncode == 0 and output:
            status_info["version"] = output.split("\n")[0]
        elif result.returncode == 0:
            status_info["version_error"] = "printed no version"
        else:
            last_line = output.splitlines()[-1].strip() if output else ""
            status_info["version_error"] = (
                last_line or f"exited with status {result.returncode}"
            )
    except subprocess.TimeoutExpired:
        status_info["errors"].append("Version check timed out after 10s")
        status_info["version_error"] = "timed out after 10s"
    except Exception as exc:
        _logger.debug(
            "Version check failed for %s (%s)",
            tool_name,
            " ".join(cmd),
            exc_info=True,
        )
        status_info["version_error"] = str(exc) or type(exc).__name__

    return status_info
