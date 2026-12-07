from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

MAIN = "refs/heads/main"
MANIFEST = Path("pyproject.toml")
LOCKFILE = Path("uv.lock")
RELEASE_FILES = (MANIFEST, LOCKFILE)
TAG_PATTERN = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)(?:(?:a|b|rc)([0-9]+))?")


class ReleaseError(Exception):
    pass


def git_output(*args: str) -> bytes:
    return subprocess.check_output(("git", *args))


def current_commit() -> str:
    return git_output("rev-parse", "HEAD").decode().strip()


@contextmanager
def release_lock() -> Iterator[None]:
    git_dir = git_output("rev-parse", "--path-format=absolute", "--git-common-dir")
    lock = Path(git_dir.decode().rstrip("\r\n")) / "surveycore-release.lock"
    try:
        lock.mkdir()
    except FileExistsError as error:
        raise ReleaseError(f"A release is already running. Release lock: {lock}") from error
    try:
        yield
    finally:
        lock.rmdir()


def require_clean_main() -> None:
    branch = subprocess.run(("git", "symbolic-ref", "--quiet", "HEAD"), capture_output=True)
    if branch.returncode != 0 or branch.stdout.decode().strip() != MAIN:
        raise ReleaseError("Switch to the local main branch before releasing.")
    if git_output("status", "--porcelain", "--untracked-files=normal"):
        raise ReleaseError("Commit or stash your changes before releasing.")


def check_versions(tag: str, manifest: bytes, lockfile: bytes) -> None:
    project = tomllib.loads(manifest.decode())["project"]
    packages = tomllib.loads(lockfile.decode())["package"]
    versions = [
        package["version"]
        for package in packages
        if package["name"] == project["name"] and package.get("source") == {"editable": "."}
    ]
    expected = tag.removeprefix("v")
    if project["version"] != expected or versions != [expected]:
        raise ReleaseError(
            f"{tag} requires version {expected} in both files. "
            f"{MANIFEST}: {project['version']!r}; {LOCKFILE}: {versions!r}."
        )


def check_release_commit(tag: str, oid: str) -> None:
    manifest = git_output("show", f"{oid}^{{commit}}:{MANIFEST}")
    lockfile = git_output("show", f"{oid}^{{commit}}:{LOCKFILE}")
    check_versions(tag, manifest, lockfile)


def create_release_commit(tag: str, base: str) -> str:
    original = {path: path.read_bytes() for path in RELEASE_FILES}
    with TemporaryDirectory(prefix="surveycore-release-") as directory:
        prepared = {path: Path(directory) / path for path in RELEASE_FILES}
        for path, copy in prepared.items():
            copy.write_bytes(original[path])
        subprocess.run(
            ("uv", "version", "--no-sync", "--offline", tag.removeprefix("v")),
            cwd=directory,
            check=True,
        )
        subprocess.run(("uv", "lock", "--check", "--offline"), cwd=directory, check=True)
        updated = {path: copy.read_bytes() for path, copy in prepared.items()}

    check_versions(tag, updated[MANIFEST], updated[LOCKFILE])
    require_clean_main()
    if current_commit() != base:
        raise ReleaseError("main moved while preparing the release. Run the command again.")
    try:
        for path, contents in updated.items():
            if contents != original[path]:
                path.write_bytes(contents)
        subprocess.run(
            ("git", "commit", "--only", "--allow-empty", "-m", f"release {tag}", "--", *updated),
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        if current_commit() == base:
            for path, contents in updated.items():
                if contents != original[path] and path.read_bytes() == contents:
                    path.write_bytes(original[path])
        raise
    return current_commit()


def publish(tag: str) -> None:
    version = TAG_PATTERN.fullmatch(tag)
    if version is None or any(
        number.startswith("0") and len(number) > 1 for number in version.groups() if number
    ):
        raise ReleaseError("Use vX.Y.Z or a prerelease such as vX.Y.Zrc1.")
    require_clean_main()
    if len(git_output("remote", "get-url", "--push", "--all", "origin").splitlines()) != 1:
        raise ReleaseError("origin must have exactly one push URL for an atomic release.")

    head = current_commit()
    tag_ref = f"refs/tags/{tag}"
    tag_status = subprocess.run(("git", "show-ref", "--exists", tag_ref), stderr=subprocess.PIPE)
    if tag_status.returncode not in (0, 2):
        sys.stderr.buffer.write(tag_status.stderr)
        raise subprocess.CalledProcessError(tag_status.returncode, "git show-ref")
    subject = git_output("show", "-s", "--format=%s", head).decode().strip()
    if tag_status.returncode == 0 and subject != f"release {tag}":
        raise ReleaseError(f"Local tag {tag} already exists outside the current release commit.")
    if subject != f"release {tag}":
        head = create_release_commit(tag, head)
    check_release_commit(tag, head)
    if tag_status.returncode == 2:
        subprocess.run(("git", "tag", "-a", "-m", f"release {tag}", tag, head), check=True)

    tag_oid = git_output("rev-parse", "--verify", tag_ref).decode().strip()
    target = git_output("rev-parse", "--verify", f"{tag_oid}^{{commit}}").decode().strip()
    if target != head:
        raise ReleaseError(f"Local tag {tag} already exists outside the current release commit.")
    result = subprocess.run(
        (
            "git",
            "push",
            "--atomic",
            "--no-follow-tags",
            "origin",
            f"{head}:{MAIN}",
            f"{tag_oid}:{tag_ref}",
        ),
    )
    if result.returncode != 0:
        raise ReleaseError(
            f"Release kept locally. Resolve the push error and rerun git release {tag}."
        )


def main(args: list[str]) -> int:
    try:
        match args:
            case ["--check", tag, oid]:
                if TAG_PATTERN.fullmatch(tag):
                    check_release_commit(tag, oid)
            case [tag]:
                with release_lock():
                    publish(tag)
            case _:
                raise ReleaseError("Usage: git release vX.Y.Z")
    except subprocess.CalledProcessError as error:
        return error.returncode
    except (ReleaseError, OSError, ValueError, KeyError) as error:
        print(f"Release: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
