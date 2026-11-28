"""Builds the zip to deploy to Azure App Service (Linux, Python 3.13). See release-instructions.md.

    uv run scripts/build_zip.py full    # our code and all packages: the first deploy, and
                                        # whenever uv.lock changed
    uv run scripts/build_zip.py app     # our code only, deployed over the last full deploy

The zip holds what ends up in /home/site/wwwroot: config.yaml (a copy of config.azure.yaml) and
packages/. The packages are the exact versions in uv.lock, without the dev tools, downloaded for
Linux and Python 3.13 whatever machine builds the zip. The zip never contains tests, dev/ or .venv.
"""

import argparse
import os
import subprocess
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
CONFIG = ROOT / "config.azure.yaml"  # shipped as config.yaml

# The Python version, from .python-version. App Service's runtime stack must be the same.
PYTHON_VERSION = (ROOT / ".python-version").read_text().strip()
PLATFORM = "x86_64-manylinux_2_28"  # App Service's Linux machines

UV = os.environ.get("UV", "uv")  # `uv run` tells us where uv is


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("kind", choices=["full", "app"], help="full: code and packages; app: code only")
    kind = parser.parse_args().kind

    if "CHANGE-ME" in CONFIG.read_text():
        print(f"WARNING: {CONFIG.name} still has CHANGE-ME values; fill them in before deploying.")

    DIST.mkdir(exist_ok=True)
    target = DIST / f"staat-mcp-{kind}.zip"
    with (
        tempfile.TemporaryDirectory() as temp,
        zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zip_file,
    ):
        packages = Path(temp) / "packages"
        install_packages(packages, with_libraries=kind == "full")
        add(zip_file, packages, Path(temp))
        zip_file.write(CONFIG, "config.yaml")

    size_mb = target.stat().st_size / 1_000_000
    print(f"{target.relative_to(ROOT)}  ({size_mb:.1f} MB)")


def install_packages(folder: Path, *, with_libraries: bool) -> None:
    """Installs our code into `folder`, and with it the production packages from uv.lock, built
    for App Service."""
    temp = folder.parent
    run(UV, "build", "--quiet", "--wheel", "--out-dir", temp)
    wheel = next(temp.glob("staat_mcp-*.whl"))
    run(UV, "pip", "install", "--quiet", "--no-deps", "--target", folder, wheel)
    if with_libraries:
        requirements = temp / "requirements.txt"
        run(
            UV, "export", "--frozen", "--no-dev", "--no-emit-project", "--quiet",
            "--output-file", requirements,
        )  # fmt: skip
        run(
            UV, "pip", "install", "--quiet",
            "--requirements", requirements,
            "--target", folder,
            "--python-version", PYTHON_VERSION,
            "--python-platform", PLATFORM,
            "--only-binary", ":all:",
        )  # fmt: skip


def add(zip_file: zipfile.ZipFile, path: Path, base: Path) -> None:
    """Adds a folder with everything in it (except Python's caches) to the zip."""
    for file in sorted(p for p in path.rglob("*") if p.is_file()):
        if "__pycache__" not in file.parts:
            zip_file.write(file, file.relative_to(base).as_posix())


def run(*command: str | Path) -> None:
    subprocess.run([str(part) for part in command], check=True, cwd=ROOT)


if __name__ == "__main__":
    main()
