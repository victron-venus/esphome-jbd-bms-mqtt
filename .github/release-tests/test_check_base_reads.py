# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""A repository-owned base read is a defect; the engine's own reads are not."""

import contextlib
import io
from pathlib import Path
import shutil
import subprocess  # nosec B404 - fixed local argv in a throwaway fixture
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import check_base_reads  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "base_reads" / "legacy-cli"
PLANNER = (
    "async_process.py",
    "version_plan.py",
    "version_state.py",
    "release_control.py",
)
MARKER = "# Vendored release toolkit; change the toolkit source, then render again.\n"
# The two negative examples the contract must catch, written into the copy rather
# than shipped in the fixture. This fixture is rendered into every consumer under
# `.github/release-tests/fixtures/`, and the consumer's own release contracts run
# `check_base_reads.py .` over the whole tree it wrote, so a negative example
# stored here is a finding on every tree that ships it — the defect named at the
# fixture's own path, at the line the fixture asserts, before any test runs.
NEGATIVES = {
    # The same read as a call, spelled as the planner's own command line.
    ".github/workflows/ci.yml": """name: CI
on:
  push:
    branches: ["main"]
  pull_request:
jobs:
  release-contracts:
    runs-on: ubuntu-24.04
    timeout-minutes: 20
    steps:
      - uses: actions/checkout@v4
      - name: Check the committed base
        run: |
          python3 -m version_plan check-base
""",
    # The same read behind a wrapper path, where a relative invocation is wrong.
    "scripts/ci.sh": """#!/usr/bin/env bash
# Keep local validation and hosted CI on the same frozen dependencies.
set -euo pipefail
cd "$(dirname "$0")/.."
pnpm install --frozen-lockfile
pnpm test
python3 "$(dirname "$0")/version_plan.py" check-base
""",
}


def copy_fixture(temporary):
    """Return a scratch copy of the consumer that reads the base from a command line.

    The planner scripts are copied the way the renderer writes them — with the
    vendored marker under the shebang — so the fixture is a consumer tree and not
    a second copy of this repository. The negative examples are written here for
    the reason `NEGATIVES` records: the fixture that ships carries no defect.
    """
    root = Path(temporary) / "consumer"
    shutil.copytree(FIXTURE, root)
    for relative, body in NEGATIVES.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    for name in PLANNER:
        origin = (ROOT / "scripts" / name).read_text()
        head, _, rest = origin.partition("\n")
        (root / "scripts" / name).write_text(f"{head}\n{MARKER}{rest}")
    return root


class BaseReadTests(unittest.TestCase):
    def tree(self, temporary):
        root = Path(temporary)
        (root / "scripts").mkdir()
        return root

    def test_repository_owned_read_fails_with_file_and_line(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = self.tree(temporary)
            (root / "scripts" / "build.py").write_text(
                "import version_plan\n\nbase = version_plan.read_base_version(root, policy)\n"
            )
            found = check_base_reads.findings(root)
            self.assertEqual(
                found,
                [
                    {
                        "path": "scripts/build.py",
                        "line": 3,
                        "text": "base = version_plan.read_base_version(root, policy)",
                    }
                ],
            )
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(check_base_reads.main([str(temporary)]), 1)
            self.assertIn("scripts/build.py:3", errors.getvalue())

    def test_vendored_and_state_aware_files_are_allowed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = self.tree(temporary)
            (root / "scripts" / "release.py").write_text(
                "# Vendored release toolkit; change the toolkit source, then render again.\n"
                "if version_plan.check_base_versions(root, policy, base):\n    pass\n"
            )
            (root / "scripts" / "own.py").write_text(
                "import version_state\nbase = version_state.base_version(root, policy)\n"
                "if unknown:\n    version_plan.check_base_versions(root, policy, base)\n"
            )
            self.assertEqual(check_base_reads.findings(root), [])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(check_base_reads.main([str(temporary)]), 0)


class CommandFormTests(unittest.TestCase):
    """The planner's own command line reads the base exactly as a call does."""

    def scan(self, temporary, name, body):
        root = Path(temporary)
        (root / "scripts").mkdir(exist_ok=True)
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        return check_base_reads.findings(root)

    def test_every_command_spelling_of_the_legacy_reader_is_flagged(self):
        cases = {
            "scripts/check.sh": (
                "scripts/check.sh",
                2,
                "#!/usr/bin/env bash\npython3 scripts/version_plan.py check-base\n",
            ),
            "scripts/flags.sh": (
                "scripts/check.sh",
                2,
                "#!/usr/bin/env bash\nuv run --no-sync --no-build python scripts/version_plan.py --check-base\n",
            ),
            "scripts/wrapper.sh": (
                "scripts/check.sh",
                3,
                '#!/usr/bin/env bash\ncd "$(dirname "$0")/.."\n'
                'python3 "$(dirname "$0")/version_plan.py" check-base\n',
            ),
            "scripts/module.sh": (
                "scripts/check.sh",
                2,
                "#!/usr/bin/env bash\npython3 -m version_plan check-base\n",
            ),
            "scripts/sync.sh": (
                "scripts/check.sh",
                2,
                "#!/usr/bin/env bash\npython3 scripts/version_plan.py sync --plan .release-plan.json\n",
            ),
            "workflows/ci.yml": (
                "workflows/ci.yml",
                3,
                "jobs:\n  contracts:\n    run: python3 -m version_plan check-base\n",
            ),
        }
        for name, (wanted, line, body) in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                found = self.scan(temporary, wanted, body)
                self.assertEqual(
                    found,
                    [
                        {
                            "path": wanted,
                            "line": line,
                            "text": body.splitlines()[line - 1].strip(),
                        }
                    ],
                )

    def test_a_command_is_flagged_even_where_a_call_is_tolerated(self):
        """A defensive branch can consult the policy; an argument vector cannot."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "scripts").mkdir()
            (root / "scripts" / "own.py").write_text(
                "import subprocess\nimport version_state\n"
                "base = version_state.base_version(root, policy)\n"
                'subprocess.run(["python3", "scripts/version_plan.py", "check-base"])\n'
            )
            self.assertEqual(
                [item["line"] for item in check_base_reads.findings(root)], [4]
            )

    def test_sanctioned_commands_and_lookalikes_are_clean(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "scripts").mkdir()
            (root / "scripts" / "ci.sh").write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "python3 scripts/version_state.py check\n"
                "python3 scripts/version_state.py stamp --plan .release-plan.json\n"
                "python3 scripts/apply_release_plan.py --root . --plan .release-plan.json\n"
                "uv run --no-sync --no-build python scripts/version_fixture.py\n"
            )
            (root / "scripts" / "sync_notes.py").write_text(
                "value = version_plan.sync_versions(root, policy, plan)\n"
                "help = 'scripts/version_plan.py documents the legacy synchronizer'\n"
            )
            self.assertEqual(check_base_reads.findings(root), [])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(check_base_reads.main([str(temporary)]), 0)

    def test_a_rendered_command_line_is_allowed(self):
        """The renderer's own output is not a repository-owned re-implementation."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".github" / "workflows").mkdir(parents=True)
            (root / ".github/workflows/quality-gate.yml").write_text(
                "# Generated by venus-os-ci-toolkit/scripts/install_release.py; edit .release-policy.json.\n"
                "jobs:\n  release-contracts:\n    steps:\n"
                "      - run: python3 scripts/version_plan.py check-base\n"
            )
            self.assertEqual(check_base_reads.findings(root), [])

    def test_a_vendored_command_line_is_allowed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "scripts").mkdir()
            (root / "scripts" / "contracts.sh").write_text(
                "# Vendored release toolkit; change the toolkit source, then render again.\n"
                "python3 scripts/version_plan.py check-base\n"
            )
            self.assertEqual(check_base_reads.findings(root), [])


class ShippedFixtureTests(unittest.TestCase):
    """The fixture that ships carries no example of the defect it proves."""

    def test_the_fixture_tree_holds_no_file_a_root_scan_reads(self):
        """A negative example here is a finding on every tree the render ships.

        The fixture is published under `.github/release-tests/fixtures/` and the
        consumer's release contracts scan the whole tree, so storing the example
        as a workflow or a script failed that consumer's own gate — at the path
        the fixture asserts, before the suite that proves the contract ran.
        """
        self.assertEqual(check_base_reads.findings(FIXTURE), [])
        suffixes = {path.suffix for path in FIXTURE.rglob("*") if path.is_file()}
        self.assertEqual(suffixes & check_base_reads.SCANNED, set())


class LegacyCommandFixtureTests(unittest.TestCase):
    """The consumer fixture from the 2026-12-15 incident: red before, green after."""

    def command(self, root, *arguments):
        return subprocess.run(  # nosec B603 - fixed argv in a throwaway fixture
            [sys.executable, *arguments],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_the_fixture_is_a_tree_the_legacy_command_cannot_read(self):
        """The defect behind the red is real, not imagined by the scanner."""
        with tempfile.TemporaryDirectory() as temporary:
            root = copy_fixture(temporary)
            failed = self.command(root, "scripts/version_plan.py", "check-base")
            self.assertEqual(failed.returncode, 1, failed.stdout)
            self.assertIn(
                "Committed base source must contain strict X.Y.Z", failed.stderr
            )
            corrected = self.command(root, "scripts/version_state.py", "check")
            self.assertEqual(corrected.returncode, 0, corrected.stderr)

    def test_the_scanner_fails_the_fixture_and_passes_it_once_corrected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = copy_fixture(temporary)
            self.assertEqual(
                [
                    (item["path"], item["line"])
                    for item in check_base_reads.findings(root)
                ],
                [(".github/workflows/ci.yml", 14), ("scripts/ci.sh", 7)],
            )
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(check_base_reads.main([str(root)]), 1)
            self.assertIn("scripts/ci.sh:7", errors.getvalue())

            (root / "scripts" / "ci.sh").write_text(
                (root / "scripts" / "ci.sh")
                .read_text()
                .replace(
                    '"$(dirname "$0")/version_plan.py" check-base',
                    "scripts/version_state.py check",
                )
            )
            (root / ".github" / "workflows" / "ci.yml").write_text(
                (root / ".github" / "workflows" / "ci.yml")
                .read_text()
                .replace(
                    "python3 -m version_plan check-base",
                    "python3 scripts/version_state.py check",
                )
            )
            self.assertEqual(check_base_reads.findings(root), [])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(check_base_reads.main([str(root)]), 0)
                self.assertEqual(
                    self.command(root, "scripts/version_state.py", "check").returncode,
                    0,
                )


if __name__ == "__main__":
    unittest.main()
