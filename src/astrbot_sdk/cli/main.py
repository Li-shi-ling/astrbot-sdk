import asyncio
import sys
from pathlib import Path

import click
from loguru import logger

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
