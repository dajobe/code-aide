"""Tests for upgrading self-updating tools through their own update command."""

import argparse
import contextlib
import io
import subprocess
import unittest
from unittest import mock

from code_aide import commands_actions, constants
from code_aide import config as code_aide_config
from code_aide import operations as cli_operations
from code_aide import self_update
from code_aide import status as cli_status
from code_aide.operations import UpgradeResult


def _self_updating_config(**extra):
    config = {
        "name": "Self-updating Tool",
        "command": "selfup",
        "install_type": "script",
        "install_url": "https://example.com/install.sh",
        "latest_version": "2.0.0",
        "self_updates": True,
    }
    config.update(extra)
    return config


def _snapshot(version):
    return {"method": "script", "detail": "native installer", "version": version}


class TestGetSelfUpdateArgs(unittest.TestCase):
    """Tests for get_self_update_args."""

    def test_returns_configured_args(self):
        cfg = _self_updating_config(self_update_args=["update", "--yes"])
        self.assertEqual(self_update.get_self_update_args(cfg), ["update", "--yes"])

    def test_none_without_args(self):
        self.assertIsNone(self_update.get_self_update_args(_self_updating_config()))
        cfg = _self_updating_config(self_update_args=[])
        self.assertIsNone(self_update.get_self_update_args(cfg))

    def test_none_when_tool_does_not_self_update(self):
        cfg = _self_updating_config(self_updates=False, self_update_args=["update"])
        self.assertIsNone(self_update.get_self_update_args(cfg))

    def test_rejects_non_list(self):
        cfg = _self_updating_config(self_update_args="update")
        with self.assertRaises(ValueError):
            self_update.get_self_update_args(cfg)

    def test_bundled_tools_use_valid_self_update_args(self):
        tools = code_aide_config.load_bundled_tools()["tools"]
        for name, cfg in tools.items():
            if "self_update_args" not in cfg:
                continue
            with self.subTest(tool=name):
                self.assertTrue(cfg.get("self_updates"))
                self.assertTrue(self_update.get_self_update_args(cfg))
        self.assertEqual(
            self_update.get_self_update_args(tools["antigravity"]), ["update"]
        )


class TestUpgradeSelfUpdatingTool(unittest.TestCase):
    """Tests for upgrade_tool on tools marked self_updates."""

    def _upgrade(self, tool_config, *, snapshots=None, run_side_effect=None):
        with (
            mock.patch.dict(constants._TOOLS_DATA, {"selfup": tool_config}),
            mock.patch.object(cli_operations, "is_tool_installed", return_value=True),
            mock.patch.object(
                cli_operations, "is_deprecated_install", return_value=False
            ),
            mock.patch.object(
                cli_operations,
                "detect_install_method",
                return_value={"method": "script", "detail": "native installer"},
            ),
            mock.patch.object(
                cli_operations, "_get_upgrade_snapshot", side_effect=snapshots or []
            ),
            mock.patch.object(cli_operations, "_warn_duplicate_installs"),
            mock.patch.object(
                self_update.shutil, "which", return_value="/opt/bin/selfup"
            ),
            mock.patch.object(
                self_update, "run_command", side_effect=run_side_effect
            ) as run,
            mock.patch.object(
                self_update.macos_quarantine,
                "clear_script_quarantine",
                return_value=True,
            ) as clear,
            # No install-method handler may run: the update command replaces it.
            mock.patch.object(cli_operations, "UPGRADE_HANDLERS", {}),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            result = cli_operations.upgrade_tool("selfup")
        return result, run, clear, output.getvalue()

    def test_version_change_is_changed_and_clears_quarantine(self):
        cfg = _self_updating_config(self_update_args=["update"])
        result, run, clear, output = self._upgrade(
            cfg, snapshots=[_snapshot("1.0.0"), _snapshot("2.0.0")]
        )

        self.assertEqual(result, UpgradeResult.CHANGED)
        run.assert_called_once_with(
            ["/opt/bin/selfup", "update"],
            capture=False,
            timeout=self_update.SELF_UPDATE_TIMEOUT_SECONDS,
        )
        clear.assert_called_once_with(cfg)
        self.assertIn("with 'selfup update'", output)
        self.assertIn("upgraded successfully", output)

    def test_same_version_is_unchanged(self):
        cfg = _self_updating_config(self_update_args=["update"])
        result, run, clear, output = self._upgrade(
            cfg, snapshots=[_snapshot("2.0.0"), _snapshot("2.0.0")]
        )

        self.assertEqual(result, UpgradeResult.UNCHANGED)
        run.assert_called_once()
        clear.assert_called_once_with(cfg)
        self.assertIn("did not change after the upgrade attempt", output)

    def test_failed_update_command_is_failed_without_quarantine_clear(self):
        cfg = _self_updating_config(self_update_args=["update"])
        failure = subprocess.CalledProcessError(1, ["/opt/bin/selfup", "update"])
        result, run, clear, output = self._upgrade(
            cfg, snapshots=[_snapshot("1.0.0")], run_side_effect=failure
        )

        self.assertEqual(result, UpgradeResult.FAILED)
        run.assert_called_once()
        clear.assert_not_called()
        self.assertIn("Failed to upgrade Self-updating Tool", output)

    def test_update_command_exception_is_failed(self):
        cfg = _self_updating_config(self_update_args=["update"])
        timeout = subprocess.TimeoutExpired(["/opt/bin/selfup", "update"], 600)
        result, _run, clear, output = self._upgrade(
            cfg, snapshots=[_snapshot("1.0.0")], run_side_effect=timeout
        )

        self.assertEqual(result, UpgradeResult.FAILED)
        clear.assert_not_called()
        self.assertIn("Failed to upgrade Self-updating Tool", output)

    def test_without_args_keeps_background_update_message(self):
        result, run, clear, output = self._upgrade(_self_updating_config())

        self.assertEqual(result, UpgradeResult.UNCHANGED)
        run.assert_not_called()
        clear.assert_not_called()
        self.assertIn("updates itself in the background when it runs", output)
        self.assertIn("launch 'selfup' to allow it to update", output)


class TestSelfUpdatingUpgradeSelection(unittest.TestCase):
    """Status assessment and bare `upgrade` selection for self-updating tools."""

    def test_outdated_tool_with_args_is_actionable(self):
        assessment = cli_status.ToolUpgradeEvaluator(
            "selfup",
            _self_updating_config(self_update_args=["update"]),
            status={"installed": True, "version": "1.0.0", "errors": []},
            install_info={"method": "script", "detail": None},
        ).evaluate()

        self.assertEqual(assessment.decision, cli_status.UpgradeDecision.UPGRADE)
        self.assertTrue(assessment.actionable_by_upgrade)

    def test_current_tool_with_args_is_current(self):
        assessment = cli_status.ToolUpgradeEvaluator(
            "selfup",
            _self_updating_config(self_update_args=["update"]),
            status={"installed": True, "version": "2.0.0", "errors": []},
            install_info={"method": "script", "detail": None},
        ).evaluate()

        self.assertEqual(assessment.decision, cli_status.UpgradeDecision.CURRENT)
        self.assertFalse(assessment.actionable_by_upgrade)

    def _bare_upgrade(self, tool_config):
        args = argparse.Namespace(tools=[])
        with (
            mock.patch.dict(constants._TOOLS_DATA, {"selfup": tool_config}, clear=True),
            mock.patch.object(commands_actions, "ensure_versions_cache"),
            mock.patch.object(commands_actions, "is_tool_installed", return_value=True),
            mock.patch(
                "code_aide.status.detect_install_method",
                return_value={"method": "script", "detail": None},
            ),
            mock.patch(
                "code_aide.status.get_tool_status",
                return_value={"installed": True, "version": "1.0.0"},
            ),
            mock.patch.object(
                commands_actions,
                "upgrade_tool",
                return_value=UpgradeResult.CHANGED,
            ) as mock_upgrade,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            commands_actions.cmd_upgrade(args)
        return mock_upgrade, output.getvalue()

    def test_bare_upgrade_selects_outdated_tool_with_args(self):
        mock_upgrade, output = self._bare_upgrade(
            _self_updating_config(self_update_args=["update"])
        )

        mock_upgrade.assert_called_once_with("selfup")
        self.assertIn("Upgrading out-of-date tools: selfup", output)

    def test_bare_upgrade_skips_outdated_tool_without_args(self):
        mock_upgrade, output = self._bare_upgrade(_self_updating_config())

        mock_upgrade.assert_not_called()
        self.assertIn("No tools are eligible for automatic upgrade", output)


if __name__ == "__main__":
    unittest.main()
