# reuse

This repository contains shared GitHub Actions and reusable workflows.

## Docker image vulnerability reports

Use `.github/actions/trivy-image-scan` on an Ubuntu runner after building and
loading the image into Docker, before uploading the image artifact for release:

```yaml
- name: Report image vulnerabilities
  uses: neuro-inc/reuse/.github/actions/trivy-image-scan@<reviewed-commit-sha>
  with:
    image: service:latest
    artifact-name: trivy-service
```

The action scans the local image only, including OS and application dependencies,
all severities, and vulnerabilities without a fix. Findings do not fail the job;
scanner and report-generation failures do, so missing reports are visible.
It adds severity counts to the job summary, prints the text report, and retains
JSON, SARIF, and text artifacts for 30 days. SARIF is downloadable; uploading it
to GitHub Code Scanning is not required and no `security-events: write` permission
or GitHub Advanced Security subscription is needed.

Call this action from the existing image-build job to inherit the caller's branch
policy: PR checks, pushes to `master`, matching version tags, and nightly CI.
PRs and schedules only build/test/report; existing release/deploy conditions stay
in control of publication. Do not add feature-branch push or deployment triggers.
`platform-admin` and `platform-apps` keep their existing broader PR filters.
`platform-infra` keeps its separate master/dev and version-tag release workflow.

The Trivy installer and artifact action are pinned to commits; the scanner is
pinned to v0.77.0. Publish this shared action before rolling out service callers,
and pin callers to the reviewed shared-action commit.

Run `python3 -m unittest discover -s tests -p test_trivy_image_scan.py` to test the
report-only policy, severity summary, and scanner failure handling. The dedicated
GitHub workflow also builds and scans a real Docker image.

## GHCR image cleanup

The `cleanup-ghcr-images` composite action removes expired temporary image graphs from explicit GHCR organization packages.
The caller owns release policy and generates a JSON file with package names and protected digests:

```json
{
  "ghcr.io/example/backend": ["sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],
  "ghcr.io/example/frontend": []
}
```

Every key identifies a cleanup target, including packages with no protected digests.
The action rejects empty mappings, invalid packages, and invalid digest lists.
It does not read application manifests or infer packages from the caller's repository.

Use an Ubuntu runner with GitHub CLI installed.
Grant the token access to every package in the file.
Grant `packages: write` when applying cleanup.
Serialize protection-file generation, cleanup, and publication with the same workflow concurrency group.
Prevent registry changes outside that group while cleanup runs.

```yaml
permissions:
  contents: read
  packages: write
jobs:
  cleanup:
    runs-on: ubuntu-latest
    concurrency:
      group: application-registry
      cancel-in-progress: false
    steps:
    - uses: actions/checkout@v4
    - name: Collect protected image digests
      run: ./collect-protected-digests > "$RUNNER_TEMP/protected-digests.json"
    - uses: neuro-inc/reuse/.github/actions/cleanup-ghcr-images@<commit-sha>
      with:
        protected-digests-file: ${{ runner.temp }}/protected-digests.json
        temporary-tag-pattern: 'ci-[0-9a-f]{40}'
        retention-days: '90'
        apply: 'false'
```

Pin the action to a reviewed commit SHA.
The optional `token` input defaults to `github.token`.
The action performs a dry run unless `apply` is exactly `true`.
Review the reported candidates before enabling deletion.

The tag pattern must fully match temporary tags.
Any other tag protects that image and its descendants.
Explicit protected digests also protect their descendants.
Recent versions and unknown untagged versions remain protected.
An expired temporary graph retains recent untagged children until those children expire.
Cleanup marks orphaned children with `ci-gc-<digest>` before deleting their parents.
These markers permit safe retries after partial deletion.
Keep the marker prefix reserved for this action.

The action plans all packages before any registry change.
Invalid metadata, registry failures, or marker verification failures stop cleanup before deletion begins.
Deletion failures can leave a partially removed graph, which a later run can finish.

Run the safety tests and type checks with Python 3.12:

```sh
PYTHONPATH=.github/actions/cleanup-ghcr-images python3 -m unittest discover -s tests -p 'test_*.py'
python3 -m pip install mypy==1.18.2
python3 -m mypy
```

## Deploy branches for Argo CD

Call `.github/workflows/deploy-branch.yaml` after releasing the charts.
It writes `charts/<chart>/` and `release.json` to `deploy-<environment>`.
The workflow rejects any `environment` other than `development` or `production`
before the `gate` job can create a GitHub environment.
Development skips commits behind the tip of `default_branch` (default
`master`) and fails if that branch is missing.

Production versions must have three dot-separated integers (for example,
`26.12.0`). The first publication creates `deploy-production`. Later runs
must read a valid `chart_version` from `release.json` at the branch tip.
The workflow compares the three numbers in order and accepts only equal
or newer versions. To roll back production, use the application history
in Argo CD.

The `gate` job uses the named GitHub environment in the caller repository.
GitHub creates the environment on the first run if it is missing. The run
waits until the environment's protection rules are satisfied. After the gate,
up to 100 deploy jobs can queue for the same repository and environment.
They run one at a time, each with a 35-minute timeout.

```yaml
jobs:
  deploy:
    needs: release
    permissions:
      contents: write
      packages: read
      statuses: read
    uses: neuro-inc/reuse/.github/workflows/deploy-branch.yaml@<commit-sha>
    with:
      environment: development
      helm_charts: api, worker
      version: ${{ needs.release.outputs.version }}
```

Use the same chart names and `helm_chart_repo_prefix` as the release job.
By default, sync manually in Argo CD. To wait for each
`continuous-delivery/<chart>-<environment>` status, set `wait: true` and
`argo_status_creator` to the Argo CD GitHub App login ending in `[bot]`.
When `wait` is true, the deploy job rejects a missing or invalid suffix
before checkout and publication.
