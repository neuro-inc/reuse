#!/usr/bin/env bash
set -euo pipefail

# Scan the exact local build; never fall back to a registry's older latest tag.
# Findings are informational. Scanner and report-generation errors still fail.
trivy image --image-src docker --scanners vuln --pkg-types os,library \
  --severity UNKNOWN,LOW,MEDIUM,HIGH,CRITICAL --ignore-unfixed=false \
  --exit-code 0 --timeout 10m --format json \
  --output "$REPORT_DIR/results.json" "$SCAN_IMAGE"
trivy convert --format table --output "$REPORT_DIR/results.txt" "$REPORT_DIR/results.json"
trivy convert --format sarif --output "$REPORT_DIR/results.sarif" "$REPORT_DIR/results.json"
cat "$REPORT_DIR/results.txt"

{
  printf '### Trivy image vulnerability report\n\n'
  printf 'Image: `%s`\n\n' "$SCAN_IMAGE"
  printf 'Report only: vulnerability findings do not block this pipeline.\n\n'
  printf '| Severity | Findings |\n| --- | ---: |\n'
  jq -r '
    [.Results[]? | .Vulnerabilities[]?] as $vulns |
    ["CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN"][] as $severity |
    "| \($severity) | \([$vulns[] | select(.Severity == $severity)] | length) |"
  ' "$REPORT_DIR/results.json"
  printf '\nFull JSON, SARIF, and text reports are attached as workflow artifacts (30 days).\n'
} >> "$GITHUB_STEP_SUMMARY"
