from pathlib import Path
from typing import Annotated

import typer

from repo_tools.release import (
    homebrew as homebrew_impl,
    publish as publish_impl,
    smoke as smoke_impl,
    trust as trust_impl,
)

app = typer.Typer(no_args_is_help=True)
trust_app = typer.Typer(no_args_is_help=True)
app.add_typer(trust_app, name="trust")


@app.command("publish")
def release_publish(
    tag: Annotated[str, typer.Option("--tag")],
    notes_file: Annotated[Path, typer.Option("--notes-file")],
    verified_email: Annotated[str, typer.Option("--verified-email")],
    key_item: Annotated[str, typer.Option("--key-item")],
) -> None:
    raise typer.Exit(
        publish_impl.main(
            [
                "--tag",
                tag,
                "--notes-file",
                str(notes_file),
                "--verified-email",
                verified_email,
                "--key-item",
                key_item,
            ]
        )
    )


@app.command("smoke")
def smoke_command(ref: str | None = None) -> None:
    raise typer.Exit(smoke_impl.main([ref] if ref is not None else []))


@app.command("homebrew")
def homebrew_update(
    tag: Annotated[str, typer.Option("--tag")],
    tap: Annotated[Path, typer.Option("--tap")],
) -> None:
    raise typer.Exit(homebrew_impl.main(["--tag", tag, "--tap", str(tap)]))


@trust_app.command("tag")
def trust_tag(
    tag: Annotated[str, typer.Option("--tag")],
    commit: Annotated[str, typer.Option("--commit")],
) -> None:
    raise typer.Exit(trust_impl.main(["tag", "--tag", tag, "--commit", commit]))


@trust_app.command("assets")
def trust_assets(
    directory: Annotated[Path, typer.Option("--directory")],
    bundle: Annotated[Path | None, typer.Option("--bundle")] = None,
    tag: Annotated[str | None, typer.Option("--tag")] = None,
    commit: Annotated[str | None, typer.Option("--commit")] = None,
    run_id: Annotated[int | None, typer.Option("--run-id")] = None,
) -> None:
    arguments = ["assets", "--directory", str(directory)]
    for name, value in (
        ("--bundle", bundle),
        ("--tag", tag),
        ("--commit", commit),
        ("--run-id", run_id),
    ):
        if value is not None:
            arguments.extend((name, str(value)))
    raise typer.Exit(trust_impl.main(arguments))


@trust_app.command("manifest")
def trust_manifest(  # noqa: PLR0913, PLR0917 — release identity and artifact paths are independent CLI inputs
    directory: Annotated[Path, typer.Option("--directory")],
    wheels: Annotated[Path, typer.Option("--wheels")],
    candidates: Annotated[Path, typer.Option("--candidates")],
    tag: Annotated[str, typer.Option("--tag")],
    commit: Annotated[str, typer.Option("--commit")],
    run_id: Annotated[int, typer.Option("--run-id")],
) -> None:
    raise typer.Exit(
        trust_impl.main(
            [
                "manifest",
                "--directory",
                str(directory),
                "--wheels",
                str(wheels),
                "--candidates",
                str(candidates),
                "--tag",
                tag,
                "--commit",
                commit,
                "--run-id",
                str(run_id),
            ]
        )
    )


@trust_app.command("publish")
def trust_publish(
    directory: Annotated[Path, typer.Option("--directory")],
    bundle: Annotated[Path, typer.Option("--bundle")],
    tag: Annotated[str, typer.Option("--tag")],
    commit: Annotated[str, typer.Option("--commit")],
    run_id: Annotated[int, typer.Option("--run-id")],
) -> None:
    raise typer.Exit(
        trust_impl.main(
            [
                "publish",
                "--directory",
                str(directory),
                "--bundle",
                str(bundle),
                "--tag",
                tag,
                "--commit",
                commit,
                "--run-id",
                str(run_id),
            ]
        )
    )
