import asyncio
import sys
from pathlib import Path

import click
from loguru import logger

from .scaffold import create_plugin_scaffold, resolve_plugin_names
from ..runtime.serve import run_supervisor
from ..runtime.supervisor import SharedPluginEnvironmentBootstrapper


def setup_logger(verbose: bool = False):
    """Configure loguru for CLI output"""
    # Remove default handler
    logger.remove()

    # Add custom handler with CLI-friendly format
    log_format = (
        "<green>{time:HH:mm:ss}</green> | "
        "<level>{level: <8}</level> | "
        "<level>{message}</level>"
    )

    level = "DEBUG" if verbose else "INFO"

    logger.add(
        sys.stderr,
        format=log_format,
        level=level,
        colorize=True,
    )


@click.group()
@click.option("-v", "--verbose", is_flag=True, help="Enable verbose output")
@click.pass_context
def cli(ctx, verbose):
    """AstrBot SDK CLI"""
    ctx.ensure_object(dict)
    ctx.obj["verbose"] = verbose
    setup_logger(verbose)


@cli.command(
    help=(
        "Create a new plugin scaffold.\n\n"
        "NAME can be either a short name like `weather` or a full plugin name like "
        "`astrbot_plugin_weather`. The scaffold directory will always be created as "
        "`astrbot_plugin_<name>`. If NAME is omitted, astr will prompt for plugin "
        "metadata interactively."
    )
)
@click.argument("plugin_name", type=str, metavar="NAME", required=False)
@click.option(
    "--plugins-dir",
    default="plugins",
    type=click.Path(file_okay=False, dir_okay=True, path_type=str),
    help="Directory where the plugin scaffold will be created",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Overwrite scaffold files if the plugin directory already exists",
)
def create(plugin_name: str | None, plugins_dir: str, force: bool) -> None:
    author = None
    desc = None

    if plugin_name is None:
        plugin_name = _prompt_for_plugin_name()
        author = click.prompt("author", default="", show_default=False).strip() or None
        desc = click.prompt("desc", default="", show_default=False).strip() or None

    plugin_dir = create_plugin_scaffold(
        plugin_name,
        plugins_dir,
        author=author,
        desc=desc,
        force=force,
    )
    short_name = plugin_dir.name.removeprefix("astrbot_plugin_")
    commands_dir = plugin_dir / "commands"
    click.echo(f"Created plugin scaffold: {plugin_dir}")
    click.echo(f"Next: edit {plugin_dir / 'plugin.yaml'}")
    click.echo(f"Next: edit {commands_dir / f'{short_name}.py'}")


def _prompt_for_plugin_name() -> str:
    while True:
        plugin_name = click.prompt("plugin_name", type=str).strip()
        try:
            resolve_plugin_names(plugin_name)
        except click.BadParameter as exc:
            click.echo(f"Error: {exc.message}", err=True)
            continue
        return plugin_name


@cli.command()
@click.option(
    "--plugins-dir",
    default="plugins",
    type=click.Path(file_okay=False, dir_okay=True, path_type=str),
    help="Directory containing plugin folders",
)
@click.option(
    "--plugin-env-initialized",
    is_flag=True,
    hidden=True,
    default=False,
    help="Internal-only: indicates astr run is already executing inside plugins/.venv.",
)
@click.pass_context
def run(ctx, plugins_dir: str, plugin_env_initialized: bool) -> None:
    """Start the shared plugin manager over stdio."""
    plugins_path = Path(plugins_dir).resolve()
    logger.info(f"Starting plugin manager with plugins dir: {plugins_path}")

    bootstrapper = SharedPluginEnvironmentBootstrapper(
        repo_root=Path(__file__).resolve().parents[3],
    )
    resolution = bootstrapper.prepare(
        plugins_path,
        plugin_env_initialized=plugin_env_initialized,
        verbose=ctx.obj.get("verbose", False),
    )
    asyncio.run(run_supervisor(plugins_dir=plugins_path, resolution=resolution))


if __name__ == "__main__":
    cli()
