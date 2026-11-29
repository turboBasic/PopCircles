import typer

from repo_tools.agent import capture_answer as capture_answer_impl, post_answer as post_answer_impl

app = typer.Typer(no_args_is_help=True)


@app.command("capture-answer")
def capture_answer_command() -> None:
    raise typer.Exit(capture_answer_impl.main())


@app.command("post-answer")
def post_answer_command() -> None:
    raise typer.Exit(post_answer_impl.main())
