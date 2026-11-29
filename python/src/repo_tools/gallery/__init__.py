from collections.abc import Callable
from typing import Annotated

import typer

from repo_tools import gallery_operations as operations

app = typer.Typer(no_args_is_help=True)


@app.command("publish")
def publish(refresh_country_sweep: Annotated[bool, typer.Option()] = False) -> None:
    try:
        operations.publish(refresh_country_sweep=refresh_country_sweep)
    except operations.PublishGalleryError as error:
        typer.echo(f"repo-tools gallery publish: {error}", err=True)
        raise typer.Exit(1) from error


@app.command("stage")
def stage(asset_name: str) -> None:
    _call(operations.stage, asset_name)


@app.command("cleanup")
def cleanup(asset_name: str) -> None:
    _call(operations.cleanup, asset_name)


@app.command("retry")
def retry(asset_name: str) -> None:
    _call(operations.retry_publish, asset_name)


def _call(operation: Callable[[str], None], asset_name: str) -> None:
    try:
        operation(asset_name)
    except operations.PublishGalleryError as error:
        typer.echo(f"repo-tools gallery: {error}", err=True)
        raise typer.Exit(1) from error
