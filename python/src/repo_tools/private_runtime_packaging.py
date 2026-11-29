import platform
import subprocess
from pathlib import Path

from PyInstaller.__main__ import run

_ROOT = Path(__file__).resolve().parents[3]


def _run(command: list[str]) -> None:
    subprocess.run(command, cwd=_ROOT, check=True)


def _fix_macos_proj_libraries(bundle: Path) -> None:
    pyproj = bundle / "_internal" / "pyproj"
    rasterio = bundle / "_internal" / "rasterio"
    pyproj_extensions = tuple(pyproj.glob("_context*.so"))
    pyproj_libraries = tuple((pyproj / ".dylibs").glob("libproj*.dylib"))
    rasterio_libraries = tuple((rasterio / ".dylibs").glob("libproj*.dylib"))
    gdal_libraries = tuple((rasterio / ".dylibs").glob("libgdal*.dylib"))
    if (
        not pyproj_extensions
        or len(pyproj_libraries) != 1
        or len(rasterio_libraries) != 1
        or len(gdal_libraries) != 1
    ):
        message = "the private runtime's geospatial wheel layout changed"
        raise RuntimeError(message)
    pyproj_library = pyproj_libraries[0]
    rasterio_library = rasterio_libraries[0]
    changed = [*pyproj_extensions, *gdal_libraries, rasterio_library]
    for extension in pyproj_extensions:
        _run(
            [
                "install_name_tool",
                "-change",
                f"@rpath/{pyproj_library.name}",
                f"@loader_path/.dylibs/{pyproj_library.name}",
                str(extension),
            ]
        )
    for gdal in gdal_libraries:
        _run(
            [
                "install_name_tool",
                "-change",
                f"@rpath/{rasterio_library.name}",
                f"@loader_path/{rasterio_library.name}",
                str(gdal),
            ]
        )
    _run(
        [
            "install_name_tool",
            "-id",
            f"@loader_path/{rasterio_library.name}",
            str(rasterio_library),
        ]
    )
    for binary in changed:
        _run(["codesign", "--force", "--sign", "-", str(binary)])


def main() -> None:
    if (platform.system(), platform.machine()) not in {
        ("Darwin", "arm64"),
        ("Linux", "x86_64"),
    }:
        message = f"private runtime is not supported on {platform.system()} {platform.machine()}"
        raise SystemExit(message)
    run(
        [
            "--clean",
            "--noconfirm",
            "--onedir",
            "--name",
            "popcircles-python",
            "--paths",
            "python/src",
            "--specpath",
            "build/private-runtime-work",
            "--distpath",
            "build/private-runtime",
            "--workpath",
            "build/private-runtime-work",
            "--collect-all",
            "rasterio",
            "--exclude-module",
            "repo_tools",
            "--exclude-module",
            "typer",
            "--exclude-module",
            "resvg_py",
            "--exclude-module",
            "population_circles.presentation.cli",
            "--exclude-module",
            "population_circles.presentation.gallery",
            "python/src/population_circles/private_runtime.py",
        ]
    )
    bundle = _ROOT / "build/private-runtime/popcircles-python"
    if platform.system() == "Darwin":
        _fix_macos_proj_libraries(bundle)


if __name__ == "__main__":
    main()
