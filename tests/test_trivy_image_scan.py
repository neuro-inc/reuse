import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / ".github/actions/trivy-image-scan/scan.sh"
)


class TrivyImageScanTests(unittest.TestCase):
    def run_scan(
        self, report: dict[str, object], fail_scan: bool = False
    ) -> tuple[subprocess.CompletedProcess[str], str, list[list[str]]]:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "fixture.json").write_text(json.dumps(report))
            fake = root / "trivy"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, sys\n"
                "root = pathlib.Path(os.environ['REPORT_DIR'])\n"
                "args = sys.argv[1:]\n"
                "with (root / 'calls').open('a') as log:\n"
                "    log.write(json.dumps(args) + '\\n')\n"
                "if args[0] == 'image' and os.environ['FAIL_SCAN'] == '1':\n"
                "    sys.exit(2)\n"
                "output = pathlib.Path(args[args.index('--output') + 1])\n"
                "output.write_text((root / 'fixture.json').read_text())\n"
            )
            fake.chmod(0o755)
            summary = root / "summary"
            result = subprocess.run(
                ["bash", str(SCRIPT)],
                env={
                    **os.environ,
                    "PATH": f"{root}:{os.environ['PATH']}",
                    "REPORT_DIR": str(root),
                    "SCAN_IMAGE": "service:latest",
                    "GITHUB_STEP_SUMMARY": str(summary),
                    "FAIL_SCAN": "1" if fail_scan else "0",
                },
                capture_output=True,
                text=True,
            )
            calls = [
                json.loads(line)
                for line in (root / "calls").read_text().splitlines()
            ]
            return (
                result,
                summary.read_text() if summary.exists() else "",
                calls,
            )

    def test_findings_are_report_only_and_include_unfixed(self) -> None:
        result, summary, calls = self.run_scan(
            {
                "Results": [
                    {
                        "Vulnerabilities": [
                            {"Severity": "CRITICAL"},
                            {"Severity": "HIGH"},
                            {"Severity": "HIGH", "FixedVersion": "2"},
                        ]
                    },
                    {"Target": "no vulnerabilities"},
                ]
            }
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| CRITICAL | 1 |", summary)
        self.assertIn("| HIGH | 2 |", summary)
        self.assertIn("| LOW | 0 |", summary)
        scan = calls[0]
        self.assertEqual(scan[scan.index("--exit-code") + 1], "0")
        self.assertEqual(scan[scan.index("--image-src") + 1], "docker")
        self.assertIn("--ignore-unfixed=false", scan)
        self.assertEqual(scan[-1], "service:latest")
        self.assertEqual(
            [call[0] for call in calls], ["image", "convert", "convert"]
        )

    def test_empty_report(self) -> None:
        result, summary, _ = self.run_scan({})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| CRITICAL | 0 |", summary)

    def test_scanner_failure_is_not_a_clean_report(self) -> None:
        result, summary, calls = self.run_scan({}, fail_scan=True)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(summary, "")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
