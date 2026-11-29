import typer

from repo_tools import agent, bench, data, gallery, lint, release

app = typer.Typer(no_args_is_help=True, help="Maintainer and CI utilities for PopCircles.")

app.add_typer(data.app, name="data")
app.add_typer(lint.app, name="lint")
app.add_typer(bench.app, name="bench")
app.add_typer(gallery.app, name="gallery")
app.add_typer(release.app, name="release")
app.add_typer(agent.app, name="agent")
