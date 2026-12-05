"""Exercise WinGet recipe resolution without starting WinGet or using the network."""

import os
import subprocess
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import call, patch

from fetch_sources import Recipe, Release
from shelf_cancel import JobCanceled, cancel_scope


PACKAGE = "Example.SampleTool"
URL = "https://example.com/files/Sample%20Tool.msi?build=2"
CHECKSUM = "a" * 64
PACKAGE_INFO = f"Found Sample Tool [{PACKAGE}]\nVersion: 2.0\n"
INSTALLER_URL = f"Installer:\n  Installer Type: wix\n  Installer Url: {URL}\n"
INSTALLER = f"{INSTALLER_URL}  Installer SHA256: {CHECKSUM}\n"
OTHER_URL_LINE = "  Installer Url: https://example.com/files/Other.msi\n"
OTHER_HASH_LINE = f"  Installer SHA256: {'b' * 64}\n"
EXPECTED = Release("2.0", URL, "Sample Tool.msi", CHECKSUM)


@unittest.skipUnless(os.name == "nt", "WinGet lookup requires Windows")
class WinGetTest(unittest.TestCase):
    def setUp(self):
        self.recipe = Recipe.from_data({"id": "sample-tool", "winget": PACKAGE})
        self.local_app_data = Path(__file__).resolve().parent / "mock-local-app-data"
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(self.local_app_data)}))
        self.popen = self.enterContext(patch("fetch_sources.subprocess.Popen"))
        self.process = self.popen.return_value.__enter__.return_value
        self.process.returncode = self.process.poll.return_value = 0
        self.process.communicate.return_value = (PACKAGE_INFO + INSTALLER, "")

    def test_resolves_localized_output(self):
        output = (
            "見つかりました Sample Tool [example.sampletool]\r\n"
            "バージョン：2.0\r\n"
            "発行元: Example\r\n"
            "インストーラー:\r\n"
            "  インストーラーの種類: wix\r\n"
            f"  インストーラーの URL: {URL}\r\n"
            f"  インストーラーの SHA256: {CHECKSUM.upper()}\r\n"
        )
        self.process.communicate.return_value = (output, "")
        self.assertEqual(self.recipe.resolve(), EXPECTED)
        self.assertEqual(self.popen.call_args.args[0], [
            self.local_app_data / "Microsoft" / "WindowsApps" / "winget.exe",
            "show", "--id", PACKAGE, "--exact", "--source", "winget", "--disable-interactivity", "--nowarn",
        ])
        self.process.kill.assert_not_called()

    def test_resolves_installer_before_trailing_notice(self):
        notices = ("\nNotice: The source may be out of date.\n", f"Notice:\n{OTHER_URL_LINE}{OTHER_HASH_LINE}")
        for notice in notices:
            with self.subTest(notice=notice):
                self.process.communicate.return_value = (PACKAGE_INFO + INSTALLER + notice, "")
                self.assertEqual(self.recipe.resolve(), EXPECTED)

    def test_rejects_ambiguous_installer_metadata(self):
        second_pair = OTHER_URL_LINE + OTHER_HASH_LINE
        for extra in (second_pair, "Installer:\n" + second_pair, OTHER_URL_LINE, OTHER_HASH_LINE):
            with self.subTest(extra=extra):
                self.process.communicate.return_value = (PACKAGE_INFO + INSTALLER + extra, "")
                with self.assertRaisesRegex(ValueError, "ambiguous installer metadata"):
                    self.recipe.resolve()

    def test_requires_a_valid_hash_from_the_installer_section(self):
        for tail in ("", f"  Installer SHA256: {CHECKSUM[:-1]}\n",
                     f"  Installer SHA256: {'z' * 64}\n",
                     f"Notice:\n{OTHER_HASH_LINE}",
                     f"Notice:\n{OTHER_URL_LINE}{OTHER_HASH_LINE}"):
            with self.subTest(tail=tail):
                self.process.communicate.return_value = (PACKAGE_INFO + INSTALLER_URL + tail, "")
                with self.assertRaisesRegex(ValueError, "no installer URL with SHA-256"):
                    self.recipe.resolve()

    def test_rejects_a_conflicting_recipe_checksum(self):
        recipe = Recipe.from_data({"id": "sample-tool", "winget": PACKAGE, "sha256": "b" * 64})
        with self.assertRaisesRegex(ValueError, "WinGet and recipe checksums disagree"):
            recipe.resolve()

    def test_retries_a_short_poll_timeout(self):
        self.process.communicate.side_effect = [
            subprocess.TimeoutExpired("winget", 0.25),
            (PACKAGE_INFO + INSTALLER, ""),
        ]
        with patch("fetch_sources.monotonic", side_effect=[100, 100.25]):
            self.assertEqual(self.recipe.resolve(), EXPECTED)
        self.assertEqual(self.process.communicate.call_args_list, [call(timeout=0.25), call(timeout=0.25)])
        self.process.kill.assert_not_called()

    def test_timeout_at_deadline_kills_and_drains_winget(self):
        self.process.poll.return_value = None
        self.process.communicate.side_effect = [
            subprocess.TimeoutExpired("winget", 0.25),
            subprocess.TimeoutExpired("winget", 0.25),
            ("", ""),
        ]
        with (patch("fetch_sources.monotonic", side_effect=[100, 144.75, 145]),
              self.assertRaisesRegex(TimeoutError, "WinGet did not finish looking up the package")):
            self.recipe.resolve()
        self.process.assert_has_calls([call.communicate(timeout=0.25), call.communicate(timeout=0.25),
                                       call.poll(), call.kill(), call.communicate()])
        self.process.kill.assert_called_once_with()

    def test_cancellation_during_lookup_kills_and_drains_winget(self):
        canceled = Event()

        def wait_for_output(*, timeout=None):
            if timeout is None:
                return "", ""
            self.assertFalse(canceled.is_set(), "WinGet polled again after cancellation")
            canceled.set()
            raise subprocess.TimeoutExpired("winget", timeout)

        self.process.poll.return_value = None
        self.process.communicate.side_effect = wait_for_output
        with cancel_scope(canceled), self.assertRaises(JobCanceled):
            self.recipe.resolve()
        self.process.assert_has_calls([call.communicate(timeout=0.25), call.poll(), call.kill(), call.communicate()])
        self.process.kill.assert_called_once_with()

    def test_reports_missing_winget_executable(self):
        self.popen.side_effect = FileNotFoundError
        with self.assertRaisesRegex(ValueError, "WinGet is unavailable"):
            self.recipe.resolve()
        self.popen.assert_called_once()

    def test_reports_failed_lookups_even_with_parseable_stdout(self):
        cases = (
            (0x8A150014, r"WinGet package not found: Example\.SampleTool"),
            (0x8A150014 - 2**32, r"WinGet package not found: Example\.SampleTool"),
            (0x80070005 - 2**32, r"WinGet lookup failed for Example\.SampleTool \(0x80070005\)"),
        )
        for code, error in cases:
            with self.subTest(code=code):
                self.process.returncode = self.process.poll.return_value = code
                self.process.communicate.return_value = (PACKAGE_INFO + INSTALLER, "Localized diagnostic")
                with self.assertRaisesRegex(ValueError, error):
                    self.recipe.resolve()
