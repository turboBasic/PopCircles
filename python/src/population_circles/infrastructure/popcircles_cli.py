import json
import subprocess
from pathlib import Path

from population_circles.application.errors import PopulationApplicationError
from population_circles.application.ports import PopulationCommandResult

# ruff: noqa: PLR0913, TRY003, EM102

REPO_ROOT = Path(__file__).resolve().parents[4]


def invoke_popcircles_cli(
    stage: str,
    arguments: list[str],
    *,
    accepted_exit_codes: tuple[int, ...] = (0,),
) -> PopulationCommandResult:
    try:
        result = subprocess.run(  # noqa: S603 — argument vector, never a shell
            ["mise", "run", "popcircles-cli", "--", *arguments],  # noqa: S607 — checkout's mise task
            cwd=REPO_ROOT,
            stdout=subprocess.PIPE,
            check=False,
        )
    except OSError as error:
        message = f"{stage}: could not launch Rust CLI: {error}"
        raise PopulationApplicationError(message) from error
    if result.returncode not in accepted_exit_codes:
        message = f"{stage}: Rust CLI exited {result.returncode}; see child diagnostic above"
        raise PopulationApplicationError(message)
    return result


def invoke_installed_worker(
    stage: str,
    arguments: list[str],
    *,
    worker: Path,
    support_root: Path,
    data_root: Path,
    config: Path | None = None,
    log_level: str = "info",
    accepted_exit_codes: tuple[int, ...] = (0,),
) -> PopulationCommandResult:
    if not worker.is_file():
        message = f"{stage}: installed Rust worker is missing: {worker}"
        raise PopulationApplicationError(message)
    request = {
        "version": 1,
        "args": arguments,
        "support_root": str(support_root.resolve()),
        "data_root": str(data_root.resolve()),
        "config": str(config.resolve()) if config is not None else None,
        "log_level": log_level,
    }
    try:
        result = subprocess.run(  # noqa: S603 — fixed executable path and argument vector
            [str(worker), "--worker"],
            input=(json.dumps(request) + "\n").encode(),
            stdout=subprocess.PIPE,
            check=False,
        )
    except OSError as error:
        message = f"{stage}: could not launch Rust worker: {error}"
        raise PopulationApplicationError(message) from error
    if result.returncode not in accepted_exit_codes:
        raise PopulationApplicationError(f"{stage}: Rust worker exited {result.returncode}")
    return result
