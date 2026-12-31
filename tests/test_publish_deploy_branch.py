import hashlib
import io
import json
import os
import subprocess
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

    def production(self, version: str) -> str:
        self.package("api", version)
        revision = release.publish(self.root, "production", ["api"], version)
        assert revision is not None
        return revision

    def test_first_production_release(self) -> None:
        revision = self.production("26.12.0")
        self.assertEqual(
            release.remote_revision("refs/heads/deploy-production"), revision
        )

    def test_older_production_release(self) -> None:
        first = self.production("26.12.10")
        with self.assertRaisesRegex(RuntimeError, r"26\.12\.9.*26\.12\.10"):
            self.production("26.12.9")
        self.assertEqual(
            release.remote_revision("refs/heads/deploy-production"), first
        )

    def test_equal_production_release(self) -> None:
        first = self.production("26.12.0")
        self.assertEqual(
            release.publish(self.root, "production", ["api"], "26.12.0"),
            first,
        )
        self.git("commit", "--allow-empty", "-qm", "New source")
        second = self.production("26.12.0")
        self.assertEqual(self.git("rev-parse", f"{second}^"), first)

    def test_newer_production_release(self) -> None:
        first = self.production("26.9.12")
        second = self.production("26.10.0")
        self.assertEqual(self.git("rev-parse", f"{second}^"), first)

    def test_production_accepts_next_month(self) -> None:
        first = self.production("26.11.9")
        second = self.production("26.12.0")
        self.assertEqual(self.git("rev-parse", f"{second}^"), first)
        self.assertEqual(
            release.remote_revision("refs/heads/deploy-production"), second
        )

    def test_production_rejects_previous_month(self) -> None:
        first = self.production("26.12.0")
        with self.assertRaisesRegex(RuntimeError, r"26\.11\.9.*26\.12\.0"):
            self.production("26.11.9")
        self.assertEqual(
            release.remote_revision("refs/heads/deploy-production"), first
        )

    def test_production_accepts_next_year(self) -> None:
        first = self.production("26.12.9")
        second = self.production("27.1.0")
        self.assertEqual(self.git("rev-parse", f"{second}^"), first)
        self.assertEqual(
            release.remote_revision("refs/heads/deploy-production"), second
        )

    def test_production_rejects_previous_year(self) -> None:
        first = self.production("27.1.0")
        with self.assertRaisesRegex(RuntimeError, r"26\.12\.9.*27\.1\.0"):
            self.production("26.12.9")
        self.assertEqual(
            release.remote_revision("refs/heads/deploy-production"), first
        )

    def test_invalid_production_version(self) -> None:
        for version in ("26.12", "26.12.0.1", "26.12.0-dev.123", "26.x.0"):
            with self.subTest(version=version):
                with self.assertRaisesRegex(ValueError, "chart_version"):
                    self.production(version)
        self.assertIsNone(
            release.remote_revision("refs/heads/deploy-production")
        )

    def test_invalid_production_release_metadata(self) -> None:
        branch = "refs/heads/deploy-production"
        for data in (
            None,
            "{",
            "[]",
            "null",
            "{}",
            '{"chart_version": 123}',
            '{"chart_version": "26.12.0-dev.123"}',
        ):
            with self.subTest(data=data):
                if data is not None:
                    Path("release.json").write_text(data)
                    self.git("add", "release.json")
                    self.git("commit", "-qm", "Invalid release")
                parent = self.git("rev-parse", "HEAD")
                self.git("push", "-q", "origin", f"HEAD:{branch}")
                with self.assertRaisesRegex(
                    (RuntimeError, ValueError), "chart_version"
                ):
                    self.production("26.12.0")
                self.assertEqual(release.remote_revision(branch), parent)

    def test_development_version_suffix(self) -> None:
        version = "26.12.0-dev.52956546833"
        self.package("api", version)
        self.assertIsNotNone(self.publish(version))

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


class WorkflowTests(unittest.TestCase):
    workflow = (ACTION.parents[1] / "workflows/deploy-branch.yaml").read_text()

    def block(self, lines: list[str], header: str) -> list[str]:
        self.assertEqual(lines.count(header), 1, header)
        start = lines.index(header) + 1
        indent = len(header) - len(header.lstrip())
        for end in range(start, len(lines)):
            line = lines[end]
            if line.strip() and not line.lstrip().startswith("#"):
                if not line.startswith(" " * (indent + 1)):
                    return lines[start:end]
        return lines[start:]

    def setUp(self) -> None:
        jobs = self.block(self.workflow.splitlines(), "jobs:")
        self.validate = self.block(jobs, "  validate-environment:")
        self.gate = self.block(jobs, "  gate:")
        self.deploy = self.block(jobs, "  deploy:")

    def step(self, name: str) -> list[str]:
        return self.block(self.deploy, f"    - name: {name}")

    def entries(self, lines: list[str], key: str) -> list[str]:
        return [
            line for line in lines if line.partition(":")[0].rstrip() == key
        ]

    def test_environment_validation(self) -> None:
        self.assertEqual(
            self.entries(self.validate, "    runs-on"),
            ["    runs-on: ubuntu-latest"],
        )
        self.assertEqual(self.entries(self.validate, "    environment"), [])
        self.assertEqual(
            self.entries(self.validate, "    permissions"),
            ["    permissions: {}"],
        )
        self.assertEqual(self.entries(self.validate, "    if"), [])
        self.assertEqual(self.entries(self.validate, "      if"), [])
        step = self.block(self.validate, "    - name: Validate environment")
        self.assertEqual(
            self.entries(step, "      shell"), ["      shell: bash"]
        )
        self.assertEqual(
            self.entries(self.validate, "      continue-on-error"), []
        )
        self.assertIn(
            "        ENVIRONMENT: ${{ inputs.environment }}",
            self.block(self.validate, "      env:"),
        )
        script = "\n".join(self.block(self.validate, "      run: |"))
        self.assertNotIn("${{", script)
        for name, code in [
            ("development", 0),
            ("production", 0),
            ("staging", 1),
            ("prod", 1),
            ("Production", 1),
            ("", 1),
            ("production ", 1),
        ]:
            with self.subTest(name=name):
                result = subprocess.run(
                    ["bash", "-c", script],
                    env={"ENVIRONMENT": name},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, code, result.stderr)
                if code:
                    self.assertIn("::error::", result.stdout)

    def test_environment_gate(self) -> None:
        self.assertIn("    needs: validate-environment", self.gate)
        self.assertIn("    environment: ${{ inputs.environment }}", self.gate)
        self.assertEqual(
            self.entries(self.gate, "    permissions"), ["    permissions: {}"]
        )
        self.assertEqual(self.entries(self.gate, "    if"), [])
        self.assertIn("    needs: gate", self.deploy)
        self.assertEqual(self.entries(self.deploy, "    if"), [])

    def test_deploy_queue(self) -> None:
        concurrency = self.block(self.deploy, "    concurrency:")
        self.assertEqual(
            self.entries(concurrency, "      queue"), ["      queue: max"]
        )
        self.assertEqual(
            self.entries(concurrency, "      cancel-in-progress"),
            ["      cancel-in-progress: false"],
        )

    def test_creator_before_publication(self) -> None:
        name = "Validate Argo CD status creator"
        first = self.deploy.index("    steps:") + 1
        self.assertEqual(self.deploy[first], f"    - name: {name}")
        self.assertLess(
            first, self.deploy.index("    - name: Publish deployment revision")
        )
        step = self.step(name)
        self.assertIn("      if: inputs.wait", step)
        self.assertEqual(self.entries(step, "      continue-on-error"), [])
        self.assertIn(
            "        ARGO_STATUS_CREATOR: ${{ inputs.argo_status_creator }}",
            self.block(step, "      env:"),
        )

    def test_creator_script(self) -> None:
        step = self.step("Validate Argo CD status creator")
        script = "\n".join(self.block(step, "      run: |"))
        self.assertNotIn("${{", script)
        for creator, code in [
            ("", 1),
            ("argocd", 1),
            ("[bot]x", 1),
            ("robot", 1),
            ("argo-cd-apolo[bot]", 0),
        ]:
            with self.subTest(creator=creator):
                result = subprocess.run(
                    ["bash", "-c", script],
                    env={"ARGO_STATUS_CREATOR": creator},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, code, result.stderr)
                if code:
                    self.assertIn("::error::", result.stdout)

    def test_deployment_summary(self) -> None:
        publish = self.step("Publish deployment revision")
        self.assertIn("      id: publish", publish)
        step = self.step("Summarize deployment")
        self.assertEqual(self.entries(step, "      if"), [])
        env = self.block(step, "      env:")
        self.assertIn("        WAIT: ${{ inputs.wait }}", env)
        self.assertIn(
            "        REVISION: ${{ steps.publish.outputs.revision }}", env
        )
        script = "\n".join(self.block(step, "      run: |"))
        for wait in ("true", "false"):
            for revision in ("abc123", ""):
                with self.subTest(wait=wait, revision=revision):
                    summary = self.enterContext(
                        tempfile.NamedTemporaryFile(mode="w+")
                    )
                    subprocess.run(
                        ["bash", "-c", script],
                        env={
                            "ENVIRONMENT": "development",
                            "REVISION": revision,
                            "WAIT": wait,
                            "GITHUB_STEP_SUMMARY": summary.name,
                        },
                        check=True,
                    )
                    expected = [
                        "Branch: deploy-development",
                        f"Revision: {revision or 'skipped (stale source)'}",
                    ]
                    if wait == "false" and revision:
                        expected.append("Sync the application in Argo CD")
                    self.assertEqual(summary.read().splitlines(), expected)
