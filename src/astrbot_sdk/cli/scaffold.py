from __future__ import annotations

import re
from pathlib import Path

import click

PLUGIN_NAME_PREFIX = "astrbot_plugin_"
TEMPLATE_SUFFIX = ".tpl"


def normalize_plugin_slug(raw_name: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9_]+", "_", raw_name.strip().replace("-", "_"))
    normalized = re.sub(r"_+", "_", normalized).strip("_").lower()
    if not normalized:
        raise click.BadParameter(
            "plugin name must contain letters, numbers, or underscores"
        )
    return normalized


def resolve_plugin_names(raw_name: str) -> tuple[str, str]:
    normalized = normalize_plugin_slug(raw_name)
    short_name = (
        normalized.removeprefix(PLUGIN_NAME_PREFIX)
        if normalized.startswith(PLUGIN_NAME_PREFIX)
        else normalized
    )
    if not short_name:
        raise click.BadParameter("plugin name suffix cannot be empty")
    if short_name[0].isdigit():
        raise click.BadParameter("plugin name must start with a letter or underscore")

    plugin_name = (
        normalized
        if normalized.startswith(PLUGIN_NAME_PREFIX)
        else f"{PLUGIN_NAME_PREFIX}{normalized}"
    )
    return plugin_name, short_name


def display_name_from_short_name(short_name: str) -> str:
    return " ".join(part.capitalize() for part in short_name.split("_")) + " Plugin"


def class_name_from_short_name(short_name: str) -> str:
    return "".join(part.capitalize() for part in short_name.split("_")) + "Command"


def default_plugin_author() -> str:
    return "your_name"


def default_plugin_description(short_name: str) -> str:
    return f"A simple {short_name.replace('_', ' ')} plugin example"


def template_root() -> Path:
    return Path(__file__).resolve().parent / "templates" / "plugin"


def create_plugin_scaffold(
    raw_name: str,
    plugins_dir: str | Path = "plugins",
    *,
    author: str | None = None,
    desc: str | None = None,
    force: bool = False,
) -> Path:
    plugin_name, short_name = resolve_plugin_names(raw_name)
    plugins_path = Path(plugins_dir).resolve()
    plugin_dir = plugins_path / plugin_name

    if plugin_dir.exists() and not plugin_dir.is_dir():
        raise click.ClickException(f"Plugin path is not a directory: {plugin_dir}")
    if plugin_dir.exists() and not force:
        raise click.ClickException(
            f"Plugin directory already exists: {plugin_dir}. Use --force to overwrite."
        )

    replacements = {
        "__PLUGIN_NAME__": plugin_name,
        "__SHORT_NAME__": short_name,
        "__CLASS_NAME__": class_name_from_short_name(short_name),
        "__DISPLAY_NAME__": display_name_from_short_name(short_name),
        "__PLUGIN_DESC__": desc or default_plugin_description(short_name),
        "__PLUGIN_AUTHOR__": author or default_plugin_author(),
    }

    for source in template_root().rglob("*"):
        if source.is_dir():
            continue

        relative_path = source.relative_to(template_root())
        target_relative_path = Path(
            *[
                short_name + ".py"
                if part == "command.py.tpl"
                else part.removesuffix(TEMPLATE_SUFFIX)
                for part in relative_path.parts
            ]
        )
        target = plugin_dir / target_relative_path
        target.parent.mkdir(parents=True, exist_ok=True)

        if source.suffix == TEMPLATE_SUFFIX:
            content = source.read_text(encoding="utf-8")
            for placeholder, replacement in replacements.items():
                content = content.replace(placeholder, replacement)
            target.write_text(content, encoding="utf-8")
        else:
            target.write_bytes(source.read_bytes())

    return plugin_dir
