import argparse
import hashlib
import json
import os
import re
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path


def command(*arguments: str, environment: dict[str, str] | None = None) -> str:
    return subprocess.check_output(
        arguments, env=environment, text=True, timeout=60
    ).strip()


def remote_revision(reference: str) -> str | None:
    result = subprocess.run(
        ["git", "ls-remote", "--exit-code", "origin", reference],
        text=True,
        capture_output=True,
        timeout=60,
    )
    if result.returncode == 2:
        return None
    if result.returncode:
        raise RuntimeError(f"Could not read {reference} from origin.")
    return result.stdout.split()[0]


def extract_chart(
    directory: Path, destination: Path, chart: str, version: str
) -> dict[str, str]:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", chart):
        raise ValueError("Invalid chart name.")
    path = directory / f"{chart}-{version}.tgz"
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        stream.seek(0)
        with tarfile.open(fileobj=stream) as archive:
            for member in archive.getmembers():
                if (
                    not member.name.startswith(f"{chart}/")
                    or ".." in Path(member.name).parts
                    or not (member.isfile() or member.isdir())
                ):
                    raise ValueError("Unexpected chart archive entry.")
            archive.extractall(destination, filter="data")
    metadata = command("helm", "show", "chart", str(destination / chart))
    for key in ("version", "appVersion"):
        match = re.search(rf"^{key}:[ \t]*(.*)$", metadata, re.MULTILINE)
        if not match or match[1].strip().strip("\"'") != version:
            raise ValueError(f"{chart} metadata {key} must match {version}.")
    return {"name": chart, "sha256": digest}


def write_tree(root: Path, environment: dict[str, str]) -> str:
    command("git", "read-tree", "--empty", environment=environment)
    command(
        "git",
        f"--work-tree={root}",
        "add",
        "--force",
        "--",
        "charts",
        "release.json",
        environment=environment,
    )
    return command("git", "write-tree", environment=environment)


def publish(
    directory: Path,
    environment: str,
    charts: list[str],
    version: str,
    default_branch: str = "master",
) -> str | None:
    def production_version(value: object) -> tuple[int, int, int]:
        if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]+\.[0-9]+\.[0-9]+", value
        ):
            raise ValueError(
                "Production chart_version needs three dot-separated integers."
            )
        year, month, number = value.split(".")
        return int(year), int(month), int(number)

    source = command("git", "rev-parse", "HEAD")
    reference = f"refs/heads/deploy-{environment}"
    parent = remote_revision(reference)
    if parent:
        command("git", "fetch", "--no-tags", "origin", reference)
        if command("git", "rev-parse", "FETCH_HEAD") != parent:
            raise RuntimeError("Deployment branch changed during publication.")
    if environment == "production":
        candidate = production_version(version)
        if parent:
            try:
                previous = json.loads(
                    command("git", "show", f"{parent}:release.json")
                )["chart_version"]
            except (
                subprocess.CalledProcessError,
                ValueError,
                KeyError,
                TypeError,
            ) as error:
                raise RuntimeError(
                    "Could not read chart_version from "
                    "deploy-production:release.json."
                ) from error
            if candidate < production_version(previous):
                raise RuntimeError(
                    f"Production version {version} is older than {previous}."
                )
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        release = {
            "source_revision": source,
            "chart_version": version,
            "charts": [
                extract_chart(directory, root / "charts", chart, version)
                for chart in sorted(set(charts))
            ],
        }
        (root / "release.json").write_text(
            json.dumps(release, indent=2) + "\n"
        )
        bot = "github-actions[bot]"
        email = f"41898282+{bot}@users.noreply.github.com"
        git_environment = {
            **os.environ,
            "GIT_INDEX_FILE": str(root / "index"),
            "GIT_AUTHOR_NAME": bot,
            "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": bot,
            "GIT_COMMITTER_EMAIL": email,
        }
        tree = write_tree(root, git_environment)
        if environment == "development":
            current = remote_revision(f"refs/heads/{default_branch}")
            if current is None:
                raise RuntimeError("Default branch was not found on origin.")
            if current != source:
                return None
        if remote_revision(reference) != parent:
            raise RuntimeError("Deployment branch changed during publication.")
        if parent and tree == command(
            "git", "rev-parse", f"{parent}^{{tree}}"
        ):
            return parent
        revision = command(
            "git",
            "commit-tree",
            tree,
            *(["-p", parent] if parent else []),
            "-m",
            f"Deploy {environment}: {source}",
            environment=git_environment,
        )
        command(
            "git",
            "push",
            f"--force-with-lease={reference}:{parent or ''}",
            "origin",
            f"{revision}:{reference}",
        )
        return revision


def wait_for_rollout(revision: str, context: str, deadline: float) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("The deployment revision is invalid.")
    creator = os.environ.get("ARGO_STATUS_CREATOR", "")
    if not creator.endswith("[bot]"):
        raise ValueError("ARGO_STATUS_CREATOR must identify the Argo CD bot.")
    repository = os.environ["GITHUB_REPOSITORY"]
    first_read = True
    while first_read or time.monotonic() < deadline:
        first_read = False
        pages = json.loads(
            command(
                "gh",
                "api",
                f"repos/{repository}/commits/{revision}/statuses",
                "--paginate",
                "--slurp",
            )
        )
        for status in (status for page in pages for status in page):
            if (
                status["context"] != context
                or (status.get("creator") or {}).get("login") != creator
            ):
                continue
            if status["state"] == "success":
                return
            if status["state"] in ("error", "failure"):
                raise RuntimeError(
                    f"Argo CD reported a failure for {context}."
                )
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(15, remaining))
    raise TimeoutError(f"Argo CD did not confirm {context} before timeout.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Publish Helm charts and wait for Argo CD rollout."
    )
    commands = parser.add_subparsers(dest="action", required=True)
    deploy = commands.add_parser("publish")
    deploy.add_argument(
        "--environment", choices=("development", "production"), required=True
    )
    deploy.add_argument("--directory", type=Path, required=True)
    deploy.add_argument("--charts", nargs="+", required=True)
    deploy.add_argument("--version", required=True)
    deploy.add_argument("--default-branch", default="master")
    wait = commands.add_parser("wait")
    wait.add_argument("--revision", required=True)
    wait.add_argument("--context", action="append", required=True)
    wait.add_argument("--timeout", type=int, default=1200)
    args = parser.parse_args()
    if args.action == "wait":
        deadline = time.monotonic() + args.timeout
        for context in args.context:
            wait_for_rollout(args.revision, context, deadline)
        return
    revision = publish(
        args.directory,
        args.environment,
        args.charts,
        args.version,
        args.default_branch,
    )
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        output.write(f"deploy={str(revision is not None).lower()}\n")
        if revision:
            output.write(f"revision={revision}\n")


if __name__ == "__main__":
    main()
