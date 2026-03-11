from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml
from click.testing import CliRunner

from astrbot_sdk.cli import cli


class CreateCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        self.runner = CliRunner()

    def test_create_help_mentions_prefix_behavior(self) -> None:
        result = self.runner.invoke(cli, ["create", "--help"])

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("short name like `weather`", result.output)
        self.assertIn("astrbot_plugin_<name>", result.output)
        self.assertIn("metadata interactively", result.output)

    def test_create_scaffolds_plugin_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            plugins_dir = Path(temp_dir) / "plugins"

            result = self.runner.invoke(
                cli,
                ["create", "weather", "--plugins-dir", str(plugins_dir)],
            )

            self.assertEqual(result.exit_code, 0, result.output)
            plugin_dir = plugins_dir / "astrbot_plugin_weather"
            self.assertTrue((plugin_dir / "plugin.yaml").exists())
            self.assertTrue((plugin_dir / "requirements.txt").exists())
            self.assertTrue((plugin_dir / "commands" / "__init__.py").exists())
            self.assertTrue((plugin_dir / "commands" / "weather.py").exists())

            manifest = yaml.safe_load(
                (plugin_dir / "plugin.yaml").read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["name"], "astrbot_plugin_weather")
            self.assertEqual(
                manifest["components"][0]["class"],
                "commands.weather:WeatherCommand",
            )
            self.assertEqual(manifest["components"][0]["name"], "weather")
            self.assertIn(
                "Hello from the weather plugin.",
                (plugin_dir / "commands" / "weather.py").read_text(encoding="utf-8"),
            )

    def test_create_preserves_prefixed_plugin_name(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            plugins_dir = Path(temp_dir) / "plugins"

            result = self.runner.invoke(
                cli,
                [
                    "create",
                    "astrbot_plugin_echo",
                    "--plugins-dir",
                    str(plugins_dir),
                ],
            )

            self.assertEqual(result.exit_code, 0, result.output)
            self.assertTrue((plugins_dir / "astrbot_plugin_echo").exists())
            self.assertFalse(
                (plugins_dir / "astrbot_plugin_astrbot_plugin_echo").exists()
            )

    def test_create_interactively_collects_plugin_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            plugins_dir = Path(temp_dir) / "plugins"

            result = self.runner.invoke(
                cli,
                ["create", "--plugins-dir", str(plugins_dir)],
                input="weather\nalice\nA weather helper\n",
            )

            self.assertEqual(result.exit_code, 0, result.output)
            plugin_dir = plugins_dir / "astrbot_plugin_weather"
            manifest = yaml.safe_load(
                (plugin_dir / "plugin.yaml").read_text(encoding="utf-8")
            )
            self.assertIn("plugin_name:", result.output)
            self.assertIn("author:", result.output)
            self.assertIn("desc:", result.output)
            self.assertEqual(manifest["author"], "alice")
            self.assertEqual(manifest["desc"], "A weather helper")

    def test_create_interactively_allows_skipping_optional_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            plugins_dir = Path(temp_dir) / "plugins"

            result = self.runner.invoke(
                cli,
                ["create", "--plugins-dir", str(plugins_dir)],
                input="weather\n\n\n",
            )

            self.assertEqual(result.exit_code, 0, result.output)
            plugin_dir = plugins_dir / "astrbot_plugin_weather"
            manifest = yaml.safe_load(
                (plugin_dir / "plugin.yaml").read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["author"], "your_name")
            self.assertEqual(manifest["desc"], "A simple weather plugin example")

    def test_create_rejects_existing_directory_without_force(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            plugins_dir = Path(temp_dir) / "plugins"
            plugin_dir = plugins_dir / "astrbot_plugin_weather"
            plugin_dir.mkdir(parents=True, exist_ok=True)

            result = self.runner.invoke(
                cli,
                ["create", "weather", "--plugins-dir", str(plugins_dir)],
            )

            self.assertNotEqual(result.exit_code, 0)
            self.assertIn("Plugin directory already exists", result.output)
