import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import time
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

ACTION = Path(__file__).resolve().parents[1] / (
    ".github/actions/publish-deploy-branch"
)
with patch.object(sys, "path", [str(ACTION), *sys.path]):
    import publish_deploy_branch as release


class PublishTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.root / "output"
        self.enterContext(
            patch.dict(
                os.environ,
                GIT_CONFIG_GLOBAL=os.devnull,
                GIT_CONFIG_NOSYSTEM="1",
                GIT_ALLOW_PROTOCOL="file",
                GIT_AUTHOR_NAME="Test",
                GIT_AUTHOR_EMAIL="test@example.com",
                GIT_COMMITTER_NAME="Test",
                GIT_COMMITTER_EMAIL="test@example.com",
                GITHUB_OUTPUT=str(self.output),
            )
        )
        repo = self.root / "source"
        repo.mkdir()
        self.enterContext(chdir(repo))
        self.git("init", "-q", "--initial-branch=master")
        self.git("commit", "--allow-empty", "-qm", "Source")
        self.source = self.git("rev-parse", "HEAD")
        remote = str(self.root / "origin.git")
        self.git("clone", "-q", "--bare", ".", remote)
        self.git("remote", "add", "origin", remote)
        self.archive = self.package("api")
        self.branch = "refs/heads/deploy-development"

    def git(self, *args: str) -> str:
        return release.command("git", *args)

    def package(
        self,
        chart: str,
        version: str = "1.2.3",
        app_version: str | None = None,
    ) -> Path:
        path = self.root / f"{chart}-{version}.tgz"
        data = (
            f"apiVersion: v2\nname: {chart}\nversion: {version}\n"
            f'appVersion: "{app_version or version}"\n'
        ).encode()
        with tarfile.open(path, "w:gz") as archive:
            member = tarfile.TarInfo(f"{chart}/Chart.yaml")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        return path

    def publish(self, version: str = "1.2.3") -> str:
        revision = release.publish(self.root, "development", ["api"], version)
        assert revision is not None
        return revision

    def run_publish(self, *charts: str) -> None:
        argv = [
            "script",
            "publish",
            "--environment",
            "development",
            "--directory",
            str(self.root),
            "--version",
            "1.2.3",
            "--charts",
            *charts,
        ]
        with patch.object(sys, "argv", argv):
            release.main()

    def test_two_charts_and_release_evidence(self) -> None:
        worker = self.package("worker")
        self.run_publish("api", "worker")
        revision = release.remote_revision(self.branch)
        self.assertIsNotNone(revision)
        self.assertEqual(
            self.output.read_text(), f"deploy=true\nrevision={revision}\n"
        )
        self.assertEqual(
            self.git("ls-tree", "-r", "--name-only", str(revision)),
            "charts/api/Chart.yaml\ncharts/worker/Chart.yaml\nrelease.json",
        )
        self.assertEqual(
            json.loads(self.git("show", f"{revision}:release.json")),
            {
                "source_revision": self.source,
                "chart_version": "1.2.3",
                "charts": [
                    {
                        "name": name,
                        "sha256": hashlib.sha256(
                            path.read_bytes()
                        ).hexdigest(),
                    }
                    for name, path in [
                        ("api", self.archive),
                        ("worker", worker),
                    ]
                ],
            },
        )
        self.assertEqual(self.git("rev-parse", "HEAD"), self.source)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(
            self.git("log", "-1", "--format=%an", str(revision)),
            "github-actions[bot]",
        )

    def test_identical_tree_skips_push(self) -> None:
        first = self.publish()
        with patch.object(release, "command", wraps=release.command) as run:
            self.assertEqual(self.publish(), first)
        for call in run.call_args_list:
            self.assertNotIn(call.args[1], ("commit-tree", "push"))

    def test_new_version_extends_branch(self) -> None:
        first = self.publish()
        self.package("api", "1.2.4")
        second = self.publish("1.2.4")
        self.assertEqual(self.git("rev-parse", f"{second}^"), first)
        self.assertIn(
            "version: 1.2.4",
            self.git("show", f"{second}:charts/api/Chart.yaml"),
        )

    def test_concurrent_change_on_identical_release(self) -> None:
        first = self.publish()
        tree = self.git("rev-parse", f"{first}^{{tree}}")
        other = self.git("commit-tree", tree, "-p", first, "-m", "Other")
        original = release.write_tree

        def change(root: Path, environment: dict[str, str]) -> str:
            self.git("push", "-q", "origin", f"{other}:{self.branch}")
            return original(root, environment)

        with patch.object(release, "write_tree", side_effect=change):
            with self.assertRaisesRegex(RuntimeError, "changed"):
                self.publish()
        self.assertEqual(release.remote_revision(self.branch), other)

    def test_change_before_fetch(self) -> None:
        self.publish()
        with patch.object(
            release, "remote_revision", return_value=self.source
        ):
            with self.assertRaisesRegex(RuntimeError, "changed"):
                self.publish()

    def advance_master(self) -> None:
        self.git("commit", "--allow-empty", "-qm", "New source")
        self.git("push", "-q", "origin", "master")
        self.git("checkout", "-q", self.source)

    def test_stale_development_skips_publication(self) -> None:
        self.advance_master()
        self.run_publish("api")
        self.assertEqual(self.output.read_text(), "deploy=false\n")
        self.assertIsNone(release.remote_revision(self.branch))

    def test_custom_default_branch(self) -> None:
        self.advance_master()
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        self.assertIsNotNone(
            release.publish(self.root, "development", ["api"], "1.2.3", "main")
        )

    def test_missing_default_branch(self) -> None:
        with self.assertRaises(RuntimeError):
            release.publish(self.root, "development", ["api"], "1.2.3", "main")
        self.assertIsNone(release.remote_revision(self.branch))

    def test_production_accepts_older_source(self) -> None:
        self.advance_master()
        self.assertIsNotNone(
            release.publish(self.root, "production", ["api"], "1.2.3")
        )

    def test_unreachable_origin(self) -> None:
        self.git("remote", "set-url", "origin", str(self.root / "missing"))
        with self.assertRaises(RuntimeError):
            self.publish()

    def test_invalid_archive_entries(self) -> None:
        link = tarfile.TarInfo("api/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "Chart.yaml"
        for member in [
            link,
            tarfile.TarInfo("other/file"),
            tarfile.TarInfo("api/../file"),
        ]:
            with self.subTest(name=member.name):
                with tarfile.open(self.archive, "w:gz") as archive:
                    archive.addfile(member)
                with self.assertRaisesRegex(ValueError, "archive entry"):
                    self.publish()

    def test_metadata_mismatch(self) -> None:
        self.package("api", app_version="2.0.0")
        with self.assertRaisesRegex(ValueError, "appVersion"):
            self.publish()
        self.package("api", version="2.0.0", app_version="1.2.3").replace(
            self.archive
        )
        with self.assertRaisesRegex(ValueError, "version"):
            self.publish()


class RolloutTests(unittest.TestCase):
    revision = "a" * 40
    creator = "argo[bot]"
    context = "continuous-delivery/api-development"

    def setUp(self) -> None:
        self.enterContext(
            patch.dict(
                os.environ,
                ARGO_STATUS_CREATOR=self.creator,
                GITHUB_REPOSITORY="org/service",
            )
        )
        self.api = self.enterContext(patch.object(release, "command"))
        self.now = 1000.0
        self.enterContext(patch.object(time, "sleep", side_effect=self.sleep))
        self.enterContext(
            patch.object(time, "monotonic", side_effect=lambda: self.now)
        )

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def status(
        self,
        state: str,
        creator: str | None = creator,
        context: str = context,
    ) -> dict[str, object]:
        return {
            "context": context,
            "state": state,
            "creator": {"login": creator} if creator else None,
        }

    def wait(self) -> None:
        release.wait_for_rollout(self.revision, self.context, deadline=1001)

    def test_shared_deadline(self) -> None:
        argv = [
            "script",
            "wait",
            "--revision",
            self.revision,
            "--context",
            self.context,
            "--context",
            "worker",
            "--timeout",
            "60",
        ]
        reads = []

        def command(*args: str) -> str:
            reads.append(self.now - 1000)
            if self.now - 1000 >= 45:
                return json.dumps([[self.status("success")]])
            return "[]"

        self.api.side_effect = command
        with patch.object(sys, "argv", argv):
            with self.assertRaisesRegex(TimeoutError, "worker"):
                release.main()
        self.assertEqual(reads, [0, 15, 30, 45, 45])
        self.assertEqual(self.now, 1060)

    def test_success_after_deadline(self) -> None:
        self.api.return_value = json.dumps([[self.status("success")]])
        release.wait_for_rollout(self.revision, self.context, deadline=999)
        self.api.assert_called_once()
        self.assertEqual(self.now, 1000)

    def test_missing_status_after_deadline(self) -> None:
        self.api.return_value = "[]"
        with self.assertRaisesRegex(TimeoutError, self.context):
            release.wait_for_rollout(self.revision, self.context, deadline=999)
        self.api.assert_called_once()
        self.assertEqual(self.now, 1000)

    def test_short_final_sleep(self) -> None:
        self.api.return_value = "[]"
        with self.assertRaises(TimeoutError):
            release.wait_for_rollout(
                self.revision, self.context, deadline=1017
            )
        self.assertEqual(self.now, 1017)
        self.assertEqual(self.api.call_count, 2)

    def test_exact_revision_success(self) -> None:
        self.api.return_value = json.dumps([[self.status("success")]])
        self.wait()
        self.api.assert_called_once_with(
            "gh",
            "api",
            f"repos/org/service/commits/{self.revision}/statuses",
            "--paginate",
            "--slurp",
        )

    def test_expected_app_on_later_page(self) -> None:
        self.api.return_value = json.dumps(
            [[self.status("failure", "other[bot]")], [self.status("success")]]
        )
        self.wait()

    def test_failure_overrides_older_success(self) -> None:
        for state in ("failure", "error"):
            with self.subTest(state=state):
                self.api.return_value = json.dumps(
                    [[self.status(state), self.status("success")]]
                )
                with patch.object(time, "monotonic", return_value=self.now):
                    with self.assertRaises(RuntimeError):
                        self.wait()

    def test_pending_overrides_older_success(self) -> None:
        self.api.return_value = json.dumps(
            [[self.status("pending"), self.status("success")]]
        )
        with self.assertRaises(TimeoutError):
            self.wait()

    def test_ignores_untrusted_and_unrelated_statuses(self) -> None:
        self.api.return_value = json.dumps(
            [
                [
                    self.status("success", None),
                    self.status("success", "other[bot]"),
                    self.status("success", context="other"),
                ]
            ]
        )
        with self.assertRaises(TimeoutError):
            self.wait()

    def test_timeout_without_success(self) -> None:
        self.api.return_value = "[]"
        with self.assertRaises(TimeoutError):
            self.wait()

    def test_invalid_creator(self) -> None:
        os.environ["ARGO_STATUS_CREATOR"] = "user"
        with self.assertRaises(ValueError):
            self.wait()
        self.api.assert_not_called()

    def test_invalid_revision(self) -> None:
        with self.assertRaises(ValueError):
            release.wait_for_rollout(
                "development", self.context, deadline=1001
            )
        self.api.assert_not_called()

    def test_wait_for_each_context(self) -> None:
        argv = [
            "script",
            "wait",
            "--revision",
            self.revision,
            "--context",
            "api",
            "--context",
            "worker",
        ]
        with (
            patch.object(sys, "argv", argv),
            patch.object(release, "wait_for_rollout") as wait,
        ):
            release.main()
        self.assertEqual(
            [call.args for call in wait.call_args_list],
            [(self.revision, "api", 2200), (self.revision, "worker", 2200)],
        )
