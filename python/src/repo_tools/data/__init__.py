from typing import Annotated

import typer

from population_circles.infrastructure.geodata.dataset_registry import REPO_ROOT, load

from . import get as operations

app = typer.Typer(no_args_is_help=True)


@app.command("get")
def get_command(
    dataset: Annotated[str | None, typer.Option("--dataset", metavar="KEY")] = None,
) -> None:
    try:
        owed = operations.acquire(load(), REPO_ROOT, dataset)
    except (operations.FetchError, OSError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from error
    if owed:
        print("\nPublishing anything derived from this data requires the attribution below.")
        for text in owed:
            print(f"\n{text}")
