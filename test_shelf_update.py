"""Exercise release validation and the Windows executable replacement."""

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from fetch_sources import GitHubRateLimited
from shelf_update import (LATEST_RELEASE, NTFY_URL, RELEASE_DOWNLOAD, RelfUpdate, RelfUpdateRateLimited, check_for_update,
                          download_update, install_update, listen_for_relf_releases, read_cached_release,
                          stage_update, start_update_helper)


class UpdateTest(unittest.TestCase):
    def test_release_feed_filters_messages_and_reconnects(self):
        key = Ed25519PrivateKey.generate()

        def signed(tag):
            return f"{tag} {key.sign(tag.encode('ascii')).hex()}"

        def message(value, topic="relf-test"):
            return (json.dumps({"topic": topic, "event": "message", "message": value}) + "\n").encode()

        first = io.BytesIO(
            b'{"topic":"relf-test","event":"open"}\n'
            b'{"topic":"relf-test","event":"keepalive"}\n'
            b'invalid JSON\n'
            + message(signed("v2.0.0"), topic="unrelated")
            + message(signed("v1.0.0-rc.1"))
            + message(signed("v0.9.0"))
            + message("v2.0.0")
            + message(signed("v1.0.0").replace("v1.0.0", "v2.0.0", 1))
            + message("x" * 16000)
            + message(signed("v1.0.0"))
        )
        second = io.BytesIO(b'{"topic":"relf-test","event":"open"}\n')
        stopped = Event()
        notifications = []

        def notify(version):
            notifications.append(version)
            if len(notifications) == 3:
                stopped.set()

        with (patch("shelf_update.__version__", "0.9.0"),
              patch("shelf_update.open_url", side_effect=[OSError("Offline"), first, second]) as connect,
              patch.object(stopped, "wait", side_effect=lambda _delay: stopped.is_set())):
            listen_for_relf_releases("relf-test", key.public_key(), notify, stopped)

        self.assertEqual(notifications, [None, "1.0.0", None])
        self.assertEqual(connect.call_count, 3)
        connect.assert_called_with(f"{NTFY_URL}/relf-test/json", timeout=75)
        self.assertTrue(first.closed and second.closed)

    def test_only_newer_stable_release_with_verified_executable_is_offered(self):
        checksum = "a" * 64
        release = {"tag_name": "v0.10.0", "body": "- Release notes", "immutable": True,
                   "assets": [{"name": "Relf.exe", "state": "uploaded", "size": 123,
                               "digest": f"sha256:{checksum}"}]}
        with (patch("shelf_update.__version__", "0.9.0"),
              patch("shelf_update.read_page", return_value=json.dumps(release)) as page):
            self.assertEqual(check_for_update(),
                             ("0.10.0", RelfUpdate("0.10.0", "- Release notes", 123, checksum)))
            page.assert_called_once_with(LATEST_RELEASE, headers={"Cache-Control": "no-cache"})
            for fields, version in (({"tag_name": "v0.8.0"}, "0.8.0"), ({"tag_name": "v0.9.0"}, "0.9.0"),
                                    ({"prerelease": True}, None), ({"draft": True}, None)):
                page.return_value = json.dumps(release | fields)
                self.assertEqual(check_for_update(), (version, None))
            page.return_value = json.dumps(release | {"immutable": False})
            with self.assertRaisesRegex(ValueError, "not immutable"):
                check_for_update()
            for asset in ({"name": "anything.exe"}, {"state": "new"}, {"digest": None}, {"digest": "sha256:abcd"}):
                page.return_value = json.dumps(release | {"assets": [release["assets"][0] | asset]})
                with self.assertRaises(ValueError):
                    check_for_update()

    def test_publisher_signature_covers_version_size_and_digest(self):
        from shelf_update import checked_update

        key = Ed25519PrivateKey.generate()
        checksum = "a" * 64
        signature = key.sign(f"Relf.exe v1.0.0 123 {checksum}".encode("ascii")).hex()
        with patch("shelf_update.relf_update_feed", return_value=("relf-test", key.public_key())):
            self.assertEqual(checked_update("1.0.0", "", 123, checksum, signature).signature, signature)
            with self.assertRaisesRegex(ValueError, "publisher"):
                checked_update("1.0.0", "", 124, checksum, signature)

    def test_update_check_reports_github_rate_limit(self):
        for error in (GitHubRateLimited(), HTTPError(LATEST_RELEASE, 429, "Too Many Requests", {}, None)):
            with (patch("shelf_update.read_page", side_effect=error),
                  self.assertRaisesRegex(RelfUpdateRateLimited, "GitHub is limiting update checks")):
                check_for_update()

    def test_cached_release_requires_a_newer_version_and_valid_download_metadata(self):
        valid = {"version": "1.0.0", "notes": "", "size": 123, "checksum": "a" * 64}
        with tempfile.TemporaryDirectory() as tmp, patch("shelf_update.__version__", "0.45.2"):
            path = Path(tmp) / "latest-relf-release.json"
            path.write_text(json.dumps(valid), encoding="utf-8")
            self.assertEqual(read_cached_release(path), ("1.0.0", None))
            path.write_text(json.dumps(valid | {"immutable": True}), encoding="utf-8")
            self.assertEqual(read_cached_release(path), ("1.0.0", RelfUpdate(**valid)))
            for fields, version in (({"version": "0.45.2"}, "0.45.2"), ({"version": "../v1.0.0"}, None),
                                    ({"checksum": "bad"}, "1.0.0"), ({"size": -1}, "1.0.0")):
                path.write_text(json.dumps(valid | {"immutable": True} | fields), encoding="utf-8")
                self.assertEqual(read_cached_release(path), (version, None))

    def test_download_checks_sha256_and_executable_version(self):
        payload = b"new relf"
        release = RelfUpdate("0.10.0", "", len(payload), hashlib.sha256(payload).hexdigest())
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            with (patch("shelf_update.open_url", return_value=io.BytesIO(payload)) as download,
                  patch("shelf_update.windows_product_version", return_value="0.10.0")):
                download_update(release, stage / "verified.exe")
                download.assert_called_once_with(f"{RELEASE_DOWNLOAD}/v0.10.0/Relf.exe")
                self.assertEqual((stage / "verified.exe").read_bytes(), payload)
            with (patch("shelf_update.open_url", return_value=io.BytesIO(b"BAD RELF")),
                  self.assertRaisesRegex(ValueError, "SHA-256")):
                stage_update(stage / "Relf.exe", release)
            self.assertEqual(list(stage.iterdir()), [stage / "verified.exe"])
            with (patch("shelf_update.open_url", return_value=io.BytesIO(payload)),
                  patch("shelf_update.windows_product_version", return_value="0.9.0"),
                  self.assertRaisesRegex(ValueError, "version does not match")):
                download_update(release, stage / "wrong-version.exe")

    def test_self_update_resumes_and_still_checks_the_whole_executable(self):
        payload = b"new relf"
        release = RelfUpdate("0.10.0", "", len(payload), hashlib.sha256(payload).hexdigest())
        for suffix in (b"relf", b"oops"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as tmp:
                executable = Path(tmp) / "Relf.exe"
                rest = io.BytesIO(suffix)
                rest.status = 206
                rest.headers = {"Content-Range": "bytes 4-7/8"}
                with (patch("shelf_update.open_url", side_effect=[io.BytesIO(b"new "), rest]) as network,
                      patch("shelf_update.windows_product_version", return_value=release.version)):
                    with self.assertRaisesRegex(ValueError, "Incomplete"):
                        stage_update(executable, release)
                    if suffix == b"relf":
                        stage = stage_update(executable, release)
                        self.assertEqual((stage / "Relf.exe").read_bytes(), payload)
                    else:
                        with self.assertRaisesRegex(ValueError, "SHA-256"):
                            stage_update(executable, release)
                    self.assertEqual(network.call_args.kwargs["headers"], {"Range": "bytes=4-"})
                    self.assertFalse((Path(tmp) / ".relf-download").exists())

    def test_install_rejects_a_changed_staged_executable(self):
        payload = b"new relf"
        release = RelfUpdate("0.10.0", "", len(payload), hashlib.sha256(payload).hexdigest())
        with tempfile.TemporaryDirectory() as tmp:
            executable = Path(tmp) / "Relf.exe"
            with (patch("shelf_update.open_url", return_value=io.BytesIO(payload)),
                  patch("shelf_update.windows_product_version", return_value=release.version)):
                stage = stage_update(executable, release)
            (stage / "Relf.exe").write_bytes(b"BAD RELF")
            with (patch("shelf_update.start_update_helper") as restart,
                  self.assertRaisesRegex(ValueError, "SHA-256")):
                install_update(executable, release, stage)
            restart.assert_not_called()
            self.assertFalse(stage.exists())

    @unittest.skipUnless(os.name == "nt", "Windows replacement helper")
    def test_helper_waits_then_restarts_or_restores_the_previous_executable(self):
        system = Path(os.environ["SystemRoot"]) / "System32"
        for rollback in (False, True):
            with self.subTest(rollback=rollback), tempfile.TemporaryDirectory(prefix="Relf update ") as tmp:
                folder = Path(tmp)
                stage = folder / ".relf-update-test"
                stage.mkdir()
                executable = folder / "Relf.exe"
                staged = stage / "Relf.exe"
                script = folder / "record launch.cmd"
                restored = folder / "restored.txt"
                script.write_text(
                    '@echo off\n'
                    'if defined RELF_UPDATE_READY type nul > "%RELF_UPDATE_READY%"\n'
                    f'if defined RELF_UPDATE_FAILURE type nul > "{restored}"\n', encoding="utf-8",
                )
                cmd, ping = system / "cmd.exe", system / "ping.exe"
                shutil.copyfile(cmd if rollback else ping, executable)
                if rollback:
                    staged.write_bytes(b"Not a Windows executable")
                else:
                    shutil.copyfile(cmd, staged)
                old_hash = hashlib.sha256(executable.read_bytes()).digest()
                expected_hash = old_hash if rollback else hashlib.sha256(staged.read_bytes()).digest()
                running = ping if rollback else executable
                with subprocess.Popen([str(running), "127.0.0.1", "-n", "20"], stdout=subprocess.DEVNULL,
                                      creationflags=subprocess.CREATE_NO_WINDOW) as old:
                    try:
                        with start_update_helper(executable, stage, (old.pid,),
                                                 ["/d", "/c", str(script)]) as helper:
                            try:
                                self.assertIsNone(helper.poll())
                                self.assertEqual(hashlib.sha256(executable.read_bytes()).digest(), old_hash)
                            finally:
                                old.terminate()
                            try:
                                self.assertEqual(helper.wait(timeout=15), int(rollback))
                            except subprocess.TimeoutExpired:
                                helper.kill()
                                raise
                    finally:
                        old.terminate()
                self.assertEqual(hashlib.sha256(executable.read_bytes()).digest(), expected_hash)
                self.assertFalse(stage.exists())
                if rollback:
                    deadline = monotonic() + 5
                    while not restored.exists() and monotonic() < deadline:
                        sleep(.05)
                    self.assertTrue(restored.exists())
