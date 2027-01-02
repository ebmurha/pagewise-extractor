"""Check source and package identity before an initial stable release."""

import argparse
import ast
import hashlib
import re
import subprocess
import tarfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path

PROJECT = "pagewise-extract"
VERSION = "1.0.0"
TAG = f"v{VERSION}"
STEM = f"pagewise_extract-{VERSION}"
WHEEL = f"{STEM}-py3-none-any.whl"
SDIST = f"{STEM}.tar.gz"
RELEASE_FILES = (
    f"dist/{WHEEL}", f"dist/{SDIST}",
    "images/core.tar.gz", "images/ocr.tar.gz",
    "security/core-image.json", "security/core-python.json", "security/core-trivy.json",
    "security/ocr-image.json", "security/ocr-python.json", "security/ocr-trivy.json",
    "security/scanner.txt",
)


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def check_source(ref, tag, commit, tree):
    require(ref == "refs/heads/main", "Dispatch the release workflow from main.")
    require(tag == TAG, f"The initial stable release requires tag {TAG}.")
    require(re.fullmatch(r"[0-9a-f]{40}", commit), "Supply the full reviewed commit SHA.")
    require(re.fullmatch(r"[0-9a-f]{40}", tree), "Supply the full reviewed tree SHA.")
    head = git("rev-parse", "HEAD")
    require(head == git("rev-parse", "refs/remotes/origin/main"), "The dispatch must use the current main tip.")
    require(head == git("rev-parse", f"refs/tags/{TAG}^{{commit}}"), "The stable tag must point to this dispatch commit.")
    require(git("rev-parse", f"{commit}^{{commit}}") == commit, "The reviewed SHA must identify a commit.")
    require(subprocess.run(["git", "merge-base", "--is-ancestor", commit, head]).returncode == 0,
            "Main must contain the reviewed commit.")
    require(git("rev-parse", f"{commit}^{{tree}}") == tree == git("rev-parse", "HEAD^{tree}"),
            "The reviewed tree, tagged tree, and dispatch tree must be identical.")
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]
    require((project["name"], project["version"]) == (PROJECT, VERSION), "Unexpected source distribution or version.")
    module = ast.parse(Path("src/pagewise_extract/__init__.py").read_text(encoding="utf-8"))
    versions = [ast.literal_eval(node.value) for node in module.body if isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == "__version__" for target in node.targets)]
    require(versions == [VERSION], "The public Python version must match the stable tag.")


def check_dist(directory):
    require({path.name for path in directory.iterdir()} == {WHEEL, SDIST},
            "Expected only the stable Pagewise wheel and source archive.")
    with zipfile.ZipFile(directory / WHEEL) as archive:
        wheel_metadata = BytesParser().parsebytes(archive.read(f"{STEM}.dist-info/METADATA"))
        entry_points = archive.read(f"{STEM}.dist-info/entry_points.txt").decode()
        require("pagewise-extract = pagewise_extract.cli:main" in entry_points.splitlines(),
                "Unexpected console entry point.")
        require("pagewise_extract/__init__.py" in archive.namelist(), "Missing public import package.")
    with tarfile.open(directory / SDIST, "r:gz") as archive:
        source_metadata = BytesParser().parsebytes(archive.extractfile(f"{STEM}/PKG-INFO").read())
    for metadata in (wheel_metadata, source_metadata):
        require(metadata.get_all("Name") == [PROJECT] and metadata.get_all("Version") == [VERSION],
                "Unexpected distribution identity in artifact metadata.")


def print_manifest(directory):
    for name in RELEASE_FILES:
        path = directory / name
        require(path.is_file() and path.stat().st_size > 0, f"Missing or empty release file: {name}")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        print(f"{digest}  {name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    source = commands.add_parser("source")
    for arg in ("ref", "tag", "commit", "tree"):
        source.add_argument(f"--{arg}", required=True)
    dist = commands.add_parser("dist")
    dist.add_argument("directory", type=Path)
    manifest = commands.add_parser("manifest")
    manifest.add_argument("directory", type=Path)
    args = parser.parse_args()
    if args.command == "source":
        check_source(args.ref, args.tag, args.commit, args.tree)
    elif args.command == "dist":
        check_dist(args.directory)
    else:
        print_manifest(args.directory)
