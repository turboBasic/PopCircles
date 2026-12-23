import json
import os
import signal
import subprocess
from contextlib import suppress
from pathlib import Path

from population_circles.application.errors import PopulationApplicationError
from population_circles.application.ports import PopulationCommandResult

# ruff: noqa: PLR0913, TRY003, EM102
# cspell:ignore killpg

REPO_ROOT = Path(__file__).resolve().parents[4]
WORKER_PROTOCOL_TIMEOUT_SECONDS = 30.0
BOUNDED_OPERATION_TIMEOUT_SECONDS = 300.0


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
    timeout: float | None = BOUNDED_OPERATION_TIMEOUT_SECONDS,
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
        process = subprocess.Popen(  # noqa: S603 — fixed executable path and argument vector
            [str(worker), "--worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            start_new_session=os.name == "posix",
        )
    except OSError as error:
        message = f"{stage}: could not launch Rust worker: {error}"
        raise PopulationApplicationError(message) from error
    try:
        stdout, _ = process.communicate((json.dumps(request) + "\n").encode(), timeout=timeout)
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
        if os.name == "posix":
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        elif process.poll() is None:
            process.kill()
        process.communicate()
        if isinstance(error, subprocess.TimeoutExpired):
            raise PopulationApplicationError(
                f"{stage}: Rust worker exceeded its {timeout:g}s deadline"
            ) from error
        raise
    result = subprocess.CompletedProcess(
        [str(worker), "--worker"], process.returncode, stdout=stdout, stderr=b""
    )
    if result.returncode not in accepted_exit_codes:
        raise PopulationApplicationError(f"{stage}: Rust worker exited {result.returncode}")
    return result


def invoke_installed_help_or_version(arguments: list[str], *, worker: Path) -> int:
    if not worker.is_file():
        raise PopulationApplicationError(f"installed Rust worker is missing: {worker}")
    try:
        result = subprocess.run(  # noqa: S603 — fixed executable path and argument vector
            [str(worker), *arguments],
            check=False,
        )
    except OSError as error:
        raise PopulationApplicationError(f"could not launch Rust worker: {error}") from error
    return result.returncode
