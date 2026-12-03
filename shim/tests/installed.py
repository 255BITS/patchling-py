"""Smoke tests for the installed shim. Run with python -I to exclude the checkout."""

from contextlib import redirect_stderr, redirect_stdout
from importlib.metadata import distribution
from io import StringIO
import shutil
import subprocess
import sysconfig
import tempfile
import unittest

import patchling


class InstalledShimTests(unittest.TestCase):
    def test_import_reexports_public_api_and_prints_one_notice(self):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            from gptdiff import generate_diff
            import gptdiff

        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(
            stderr.getvalue().splitlines(),
            ["gptdiff is deprecated. Use patchling instead (pip install patchling)."],
        )
        self.assertIs(generate_diff, patchling.generate_diff)
        self.assertEqual(gptdiff.__all__, patchling.__all__)
        for name in patchling.__all__:
            self.assertIs(getattr(gptdiff, name), getattr(patchling, name), name)

    def test_patchling_owns_both_legacy_commands(self):
        shim = distribution("gptdiff")
        self.assertEqual(shim.requires, ["patchling>=0.9.5"])
        self.assertFalse(shim.entry_points)
        commands = distribution("patchling").entry_points.select(group="console_scripts")
        for name in ("gptdiff", "gptpatch"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as cwd:
                self.assertIn(name, commands.names)
                executable = shutil.which(name, path=sysconfig.get_path("scripts"))
                self.assertIsNotNone(executable)
                result = subprocess.run(
                    [executable, "--version"],
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=True,
                )
                self.assertEqual(result.stdout.strip(), f"{name} {patchling.__version__}")


if __name__ == "__main__":
    unittest.main()
