from typing import Any

import typer

from repo_tools.lint import docs as lint_docs, version_bumps as lint_version_bumps

app = typer.Typer(no_args_is_help=True)
EXTRA: dict[str, Any] = {
    "allow_extra_args": True,
    "ignore_unknown_options": True,
    "help_option_names": [],
}


@app.command("docs", context_settings=EXTRA)
def docs_command(_ctx: typer.Context) -> None:
    raise typer.Exit(lint_docs.main())


@app.command("version-bumps", context_settings=EXTRA)
def version_bumps_command(_ctx: typer.Context) -> None:
    raise typer.Exit(lint_version_bumps.main())
