"""Find and stage updates to the portable Windows build of Relf."""

from base64 import b64encode
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
from random import uniform
import re
import subprocess
import sys
import tempfile
from time import monotonic, sleep
from urllib.error import HTTPError

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from fetch_sources import (GitHubRateLimited, defer_github_checks, digest, open_url, read_page,
                           sha256, windows_product_version)
from fetch_store import check_link, download_file, fetch_lock
from shelf_cancel import cancel_scope
from shelf_i18n import tr
from shelf_message import message
from shelf_version import __version__


LATEST_RELEASE = "https://api.github.com/repos/notuxius/refl/releases/latest"
RELEASE_DOWNLOAD = "https://github.com/notuxius/refl/releases/download"
NTFY_URL = "https://ntfy.sh"
EXE_NAME = "Relf.exe"
RELF_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
RELF_UPDATE_RATE_LIMIT_NOTICE = "GitHub is limiting update checks. Try again later."


class RelfUpdateRateLimited(ValueError):
    def __init__(self, *, reset_known=False):
        super().__init__(message(RELF_UPDATE_RATE_LIMIT_NOTICE))
        self.reset_known = reset_known


@dataclass(frozen=True)
class RelfUpdate:
    version: str
    notes: str
    size: int
    checksum: str
    signature: str | None = None


def is_newer_version(version, current=None):
    if current is None:
        current = __version__
    return tuple(map(int, version.split("."))) > tuple(map(int, current.split(".")))


def version_from_tag(tag):
    if isinstance(tag, str) and len(tag) <= 64 and tag.startswith("v") and RELF_VERSION.fullmatch(tag[1:]):
        return tag[1:]


def relf_update_feed():
    path = Path(__file__).with_name("relf-update-feed.txt")
    with suppress(OSError, ValueError):
        topic, public_key = path.read_text(encoding="utf-8").splitlines()
        if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", topic):
            return topic, Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))


def listen_for_relf_releases(topic, public_key, notify, stopped):
    """Send None when the feed opens and a version when a newer tag arrives."""
    url = f"{NTFY_URL}/{topic}/json"
    delay = 1
    while not stopped.is_set():
        started = monotonic()
        try:
            # ntfy sends a keepalive every 45 seconds, including when no release is pending.
            with open_url(url, timeout=75) as response:
                opened = False
                while not stopped.is_set():
                    line = response.readline(8192)
                    if not line:
                        break
                    if not line.endswith(b"\n"):
                        while line and not line.endswith(b"\n") and not stopped.is_set():
                            line = response.readline(8192)
                        continue
                    try:
                        event = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(event, dict) or event.get("topic") != topic:
                        continue
                    if event.get("event") == "open" and not opened:
                        opened = True
                        notify(None)
                    message = event.get("message")
                    if event.get("event") == "message" and isinstance(message, str):
                        tag, _, signature = message.partition(" ")
                        version = version_from_tag(tag)
                        if version and is_newer_version(version) and len(signature) == 128:
                            with suppress(ValueError, InvalidSignature):
                                public_key.verify(bytes.fromhex(signature), tag.encode("ascii"))
                                notify(version)
        except HTTPError as exc:
            exc.close()
        except (OSError, HTTPException):
            pass
        if monotonic() - started >= 60:
            delay = 1
        if stopped.wait(delay * uniform(0.8, 1.2)):
            return
        delay = min(delay * 2, 60)


def checked_update(version, notes, size, checksum, signature=None):
    if type(size) is not int or size <= 0:
        raise ValueError("The GitHub release is missing verification information for Relf.exe.")
    if not isinstance(notes, str):
        raise ValueError("The GitHub release notes could not be read.")
    checksum = sha256(checksum)
    feed = relf_update_feed()
    if feed is not None:
        try:
            if not isinstance(signature, str) or not re.fullmatch(r"[0-9a-f]{128}", signature):
                raise ValueError("Missing executable signature")
            feed[1].verify(bytes.fromhex(signature), f"Relf.exe v{version} {size} {checksum}".encode("ascii"))
        except (ValueError, InvalidSignature) as exc:
            raise ValueError("Relf could not verify the update publisher's signature.") from exc
    return RelfUpdate(version, notes, size, checksum, signature)


def read_cached_release(path):
    try:
        release = json.loads(path.read_text(encoding="utf-8"))
        version = release["version"]
        if not RELF_VERSION.fullmatch(version):
            return None, None
        newer = is_newer_version(version)
    except (OSError, ValueError, TypeError, KeyError):
        return None, None
    if newer and release.get("immutable") is True and "size" in release:
        try:
            return version, checked_update(version, release["notes"], release["size"], release["checksum"],
                                           release.get("signature"))
        except (ValueError, TypeError, KeyError):
            pass
    return version, None


def relf_executable():
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        return Path(sys.executable).resolve()
    return None


def check_for_update():
    """Return the latest checked version and an update if it is newer."""
    token = defer_github_checks.set(True)
    try:
        release = json.loads(read_page(LATEST_RELEASE, headers={"Cache-Control": "no-cache"}))
    except HTTPError as exc:
        if exc.code == 404:
            return None, None
        if exc.code == 429:
            raise RelfUpdateRateLimited() from exc
        raise
    except GitHubRateLimited as exc:
        raise RelfUpdateRateLimited(reset_known=True) from exc
    finally:
        defer_github_checks.reset(token)
    if release.get("draft") or release.get("prerelease"):
        return None, None
    version = version_from_tag(release["tag_name"])
    if version is None:
        raise ValueError("The GitHub release has an invalid Relf version.")
    if not is_newer_version(version):
        return version, None
    if release.get("immutable") is not True:
        raise ValueError("The GitHub release is not immutable.")
    assets = [asset for asset in release["assets"]
              if asset["name"] == EXE_NAME and asset["state"] == "uploaded"]
    if len(assets) != 1:
        raise ValueError("The GitHub release must include one Relf.exe.")
    asset, = assets
    algorithm, _, checksum = (asset.get("digest") or "").partition(":")
    if algorithm != "sha256":
        raise ValueError("The GitHub release is missing verification information for Relf.exe.")
    notes = release.get("body") or ""
    signature = None
    if isinstance(notes, str):
        marker = re.search(r"\n<!-- Relf.exe signature ([0-9a-f]{128}) -->\s*\Z", notes)
        if marker:
            signature = marker[1]
            notes = notes[:marker.start()].rstrip()
    return version, checked_update(version, notes, asset["size"], checksum, signature)


def download_update(update, staged, *, on_progress=None, cache=None):
    url = f"{RELEASE_DOWNLOAD}/v{update.version}/{EXE_NAME}"
    download_file(cache or staged.parent, staged, partial(open_url, url), update.version,
                  update.checksum, on_progress, size=update.size)
    verify_update(update, staged)
    if windows_product_version(staged) != update.version:
        raise ValueError("The downloaded Relf.exe version does not match the GitHub release.")


def verify_update(update, staged):
    if staged.stat().st_size != update.size or digest(staged) != update.checksum:
        raise ValueError("The downloaded Relf.exe did not pass SHA-256 verification.")


def stage_update(executable, update, *, on_progress=None, cancel=None):
    cache = executable.parent / ".relf-download"
    check_link(cache)
    check_link(cache / ".fetch.lock")
    stage = Path(tempfile.mkdtemp(prefix=".relf-update-", dir=executable.parent))
    try:
        with cancel_scope(cancel), fetch_lock(cache):
            download_update(update, stage / EXE_NAME, on_progress=on_progress, cache=cache)
    except Exception:
        discard_update(stage)
        raise
    finally:
        with suppress(OSError):
            (cache / ".fetch.lock").unlink(missing_ok=True)
            cache.rmdir()
    return stage


def discard_update(stage):
    with suppress(OSError):
        (stage / EXE_NAME).unlink(missing_ok=True)
    with suppress(OSError):
        stage.rmdir()


def install_update(executable, update, stage):
    try:
        verify_update(update, stage / EXE_NAME)
    except (OSError, ValueError):
        discard_update(stage)
        raise
    try:
        # PyInstaller one-file builds run both a launcher and a GUI process.
        return start_update_helper(executable, stage, (os.getpid(), os.getppid()), sys.argv[1:])
    except Exception:
        for name in ("armed", "error"):
            with suppress(OSError):
                (stage / name).unlink(missing_ok=True)
        raise


def start_update_helper(executable, stage, pids, args):
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = Path(__file__).with_name("replace_relf.ps1").read_text(encoding="utf-8")
    command = b64encode(script.encode("utf-16le")).decode("ascii")
    path_key = hashlib.sha256(str(executable).casefold().encode("utf-8")).hexdigest()
    env = {**os.environ, "RELF_UPDATER_EXE": str(executable), "RELF_UPDATER_STAGE": str(stage),
           "RELF_UPDATER_PIDS": ",".join(map(str, pids)), "RELF_UPDATER_LOCK": f"Local\\Relf.Update.{path_key}",
           "RELF_UPDATER_ARGS": subprocess.list2cmdline(args),
           "RELF_UPDATER_ERROR_TITLE": tr("Relf update failed"),
           "RELF_UPDATER_LOCKED": tr("Another Relf update is already running."),
           "RELF_UPDATER_STILL_RUNNING": tr("Relf is still running. Close it and try again."),
           "RELF_UPDATER_WINDOW_OPEN": tr("Another Relf window is still open. Close it and try again."),
           "RELF_UPDATER_START_FAILED": tr("The updated Relf window could not open."),
           "RELF_UPDATER_START_TIMEOUT": tr("The updated Relf window did not open in time."),
           "RELF_UPDATER_BACKUP": tr("The previous executable is saved at {path}", path=stage / "previous.exe")}
    process = subprocess.Popen(
        [str(shell), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", command],
        env=env, creationflags=subprocess.CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = monotonic() + 10
        while process.poll() is None and monotonic() < deadline:
            if (stage / "armed").is_file():
                return process
            sleep(.05)
        detail = stage / "error"
        raise OSError(detail.read_text(encoding="utf-8") if detail.is_file()
                      else "The Windows update helper could not start.")
    except Exception:
        process.kill()
        process.wait()
        raise


def finish_relaunch():
    """Tell the helper the new window opened, or return a rollback error."""
    if ready := os.environ.pop("RELF_UPDATE_READY", None):
        Path(ready).touch(exist_ok=False)
    return os.environ.pop("RELF_UPDATE_FAILURE", "")
