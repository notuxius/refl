"""Local releases, stable output files, and recoverable publication."""

import ctypes
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import uuid
from contextlib import ExitStack, closing, contextmanager
from ctypes import wintypes
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from functools import cache, partial
from pathlib import Path

from fetch_sources import (PORTABLE_ARCHIVES, digest, download_chunks, filename, github_release_type, open_download,
                           stage_release, verify_download, version_is_newer, windows_product_version, write_chunks)
from shelf_cancel import JobCanceled, cancel_scope, check_canceled, publisher_items, read_chunks, wait_cancellable
from shelf_message import error_detail, message
from shelf_running_app import app_is_running, request_app_close
from shelf_shortcuts import shortcut_path, shortcut_targets, write_shortcut
from shelf_working_files import current_working_files, detect_working_files, portable_launcher, runtime_file


ISO_VERSION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._+-]*")
WAITING_FOR_CLOSE = "Waiting for the app to close"
FILES_IN_USE = "Files in use"
DOWNGRADE_SKIPPED = "Downgrade skipped"
SHARING_ERRORS = {32, 33}


def is_versioned_iso_target(path):
    return path is not None and path.suffix.lower() == ".iso" and path.stem.endswith(" {version}")


def is_folder_target(path):
    return path is not None and path.name == "{filename}"


def previous_app_folder(root, live):
    return root / ".previous-app" if live.parent == root else live.with_name(f".{live.name}.relf-previous")


def target_for_version(path, version):
    if not is_versioned_iso_target(path):
        return path
    if not ISO_VERSION.fullmatch(version):
        raise ValueError(message("Invalid filename: {value!r}", value=version))
    name = path.stem.removesuffix("{version}") + version + path.suffix
    return path.with_name(filename(name))


def read_state(root, name):
    path = root / name
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if (not isinstance(state, dict) or not isinstance(state.get("version"), str)
            or not isinstance(state.get("sha256"), dict)
            or not re.fullmatch(r"[0-9a-f]{32}", str(state.get("release", "")))):
        raise ValueError(message("Invalid release manifest: {path}", path=path))
    history = state.get("history", [])
    if not isinstance(history, list) or any(
            not isinstance(entry, dict) or not isinstance(entry.get("version"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", str(entry.get("release", ""))) for entry in history):
        raise ValueError(message("Invalid release manifest: {path}", path=path))
    return state


def write_state(path, state):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".manifest-", delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump(state, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            handle.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def fetch_lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".fetch.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError(message("Could not lock {root}; another fetch may be running", root=root)) from exc
        yield


def stamp(path):
    info = path.stat()
    return [info.st_size, info.st_mtime_ns]


def file_issue(path, checksum, recorded, full):
    if not path.is_file():
        return message("Missing file: {path}", path=path)
    if not checksum:
        return message("No SHA-256 recorded for {path}", path=path)
    if not full and recorded == stamp(path):
        return ""
    if digest(path) != checksum:
        return message("SHA-256 mismatch: {path}", path=path)
    return ""


def cache_issue(root, recipe, state, archive, full):
    folder = root / "releases" / state["release"]
    if not folder.is_dir():
        return message("Missing release folder: {folder}", folder=folder)
    names = recipe.versioned_members(state["version"]).expected_files(archive)
    if recipe.extract_folder or state.get("shortcut_targets"):
        names = set(names).union(tree_members(state))
    for name in names:
        issue = file_issue(folder / name, state["sha256"].get(name), state.get("stats", {}).get(name), full)
        if issue:
            return issue
    return ""


def tree_members(state):
    for name in state["sha256"]:
        if name.startswith("files/"):
            for part in name[6:].split("/"):
                filename(part)
            yield name


def working_files_for(recipe, state):
    if recipe.detect_shortcuts and state and state.get("shortcut_targets"):
        published = state.get("published", {}).get("stats")
        return tuple(name[6:] for name in tree_members(state) if published is None or name in published)
    return recipe.working_files


def check_link(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError(message("Unexpected link in item directory: {path}", path=path))


def retry_readonly_removal(remove, path, error):
    if (getattr(error, "winerror", None) != 5 or remove not in (os.unlink, os.rmdir)
            or not os.lstat(path).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY):
        raise error
    os.chmod(path, stat.S_IWRITE, follow_symlinks=False)
    try:
        remove(path)
    except OSError:
        os.chmod(path, stat.S_IREAD, follow_symlinks=False)
        raise


def prune_legacy_archive(root, folder, recipe, output):
    """Older builds could leave a second published copy of a versioned archive."""
    if recipe.extract or output.path.parent != root / "current":
        return
    contents = list(folder.iterdir())
    if len(contents) != 1:
        return
    archive = contents[0]
    old = output.path.parent / archive.name
    pattern = recipe.archive.replace("{version}", "*") or recipe.asset_pattern
    if old == output.path or Path(old.name) in output.companions or not fnmatchcase(old.name, pattern):
        return
    check_link(old.parent)
    check_link(old)
    check_link(archive)
    if (old.is_file() and archive.is_file() and old.stat().st_size == archive.stat().st_size
            and digest(old) == digest(archive)):
        old.unlink()


def prune_releases(root, recipe, output, current, pending=None, *, previous_versions=0):
    """Called under the fetch lock. Keep history and unfinished publications."""
    check_link(root)
    discard_partial(root)
    releases = root / "releases"
    check_link(releases)
    keep = {entry["release"] for entry in (current, pending) if entry} if pending else set()
    if current:
        history = current.get("history", [])
        if not pending and len(history) > previous_versions:
            history = history[:previous_versions]
            current["history"] = history
            write_state(root / "current.json", current)
        keep.update(entry["release"] for entry in history)
    for folder in releases.iterdir() if releases.exists() else ():
        if folder.name in keep or not re.fullmatch(r"[0-9a-f]{32}", folder.name):
            continue
        check_link(folder)
        if folder.is_dir():
            if not pending:
                prune_legacy_archive(root, folder, recipe, output)
            shutil.rmtree(folder, onexc=retry_readonly_removal)
    if current and not pending:
        backups = {root / ".previous-app"}
        if output.tree:
            backups.add(previous_app_folder(root, output.path.parent))
        for previous in backups:
            check_link(previous)
            if previous.exists():
                shutil.rmtree(previous, onexc=retry_readonly_removal)


def remove_superseded_output(root, previous, output):
    published = (previous or {}).get("published", {})
    path = Path(published.get("path", ""))
    if path == output.path or not published:
        return
    versioned_iso = is_versioned_iso_target(output.template) and path == target_for_version(
        output.template, previous["version"])
    same_mapped_folder = is_folder_target(output.template) and path.parent == output.path.parent
    if not (versioned_iso or same_mapped_folder or path.parent in (root / "current", root / "bin")):
        return
    if path.parent == output.path.parent and (output.tree or Path(path.name) in output.companions
                                            or Path(path.name) in map(Path, output.working_files)):
        return
    # Only retire the managed primary if it still contains the bytes we published.
    check_link(root)
    check_link(path.parent)
    check_link(path)
    hashes = previous["sha256"]
    checksum = (hashes.get(previous.get("archive")) if versioned_iso else
                hashes.get("files/" + path.name) or hashes.get(path.name))
    if checksum and path.is_file() and digest(path) == checksum:
        path.unlink()


def companion_files(source, target):
    files = {}
    if source is None:
        return files
    check_link(source.parent)
    check_link(source)
    if not source.exists():
        return files
    if target.parent.resolve().is_relative_to(source.resolve()):
        raise ValueError("The app folder must be outside its companion folder.")

    def collect(directory):
        for path in directory.iterdir():
            check_canceled()
            check_link(path)
            relative = path.relative_to(source)
            live = target.parent / relative
            check_link(live)
            if relative.parts[0].casefold() == target.name.casefold():
                raise ValueError(message("A companion file conflicts with the published item: {path}", path=relative))
            if path.is_dir():
                collect(path)
            elif path.is_file():
                files[relative] = path
            else:
                raise ValueError(message("Unsupported companion file: {path}", path=path))
    check_link(target.parent)
    collect(source)
    return files


def portable_settings(recipe, files):
    settings = {p: source for p, source in files.items() if recipe.is_portable_setting(p)}
    if recipe.apply_custom_settings:
        for relative in recipe.settings_files or ():
            if relative not in files:
                raise ValueError(message("Missing portable config: {path}", path=relative))
        if not settings:
            raise ValueError("No portable configuration files found.")
    return settings


def apply_published_settings(recipe, dest):
    """Apply the user's saved choice offline, or defer until the item is published."""
    root = recipe.cache_root(dest)
    if not recipe.apply_custom_settings or not (root / "current.json").exists():
        return False
    with fetch_lock(root):
        state = read_state(root, "current.json") or {}
        path = state.get("published", {}).get("path")
        if not path or not recipe.matches_fingerprint(state.get("recipe")) or not Path(path).is_file():
            return False
        files = portable_settings(recipe, companion_files(recipe.companion_dir, Path(path)))
        publish_companions(files, Path(path).parent, files, True)
    return True


def publish_companions(files, directory, settings, apply_settings):
    """Seed support files once and replace only selected portable configurations."""
    for relative, source in files.items():
        target = directory / relative
        setting = relative in settings
        if setting and not apply_settings:
            continue
        if target.is_file() and (not setting or digest(target) == digest(source)):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".companion-", delete=False) as handle:
            temp = Path(handle.name)
        try:
            shutil.copy2(source, temp)
            if setting:
                temp.replace(target)
            elif os.name == "nt":
                temp.rename(target)  # Refuses to overwrite a concurrently created file.
            else:
                os.link(temp, target)
        except FileExistsError:
            if setting or not target.is_file():
                raise
        finally:
            temp.unlink(missing_ok=True)


@dataclass(frozen=True)
class Output:
    member: str
    path: Path
    tree: bool = False
    shortcut: Path | None = None
    companions: dict = field(default_factory=dict)
    settings: frozenset = frozenset()
    apply_settings: bool = False
    template: Path | None = None
    working_files: tuple = ()
    shortcut_targets: tuple = ()
    required_files: dict = field(default_factory=dict)

    @classmethod
    def for_release(cls, root, recipe, archive, override, state, version):
        member = recipe.primary(archive)
        default = root / "current" / Path(member).name
        published = (state or {}).get("published", {})
        if recipe.publish_exe and Path(published.get("path", "")) != default:
            default = root / "bin" / recipe.publish_exe
        folder_target = is_folder_target(override)
        if recipe.extract_folder and override and not folder_target:
            raise ValueError("A file target cannot publish a complete folder. Remove this item's file mapping.")
        versioned_iso = is_versioned_iso_target(override)
        if versioned_iso and (recipe.extract or Path(archive).suffix.lower() != ".iso"):
            raise ValueError("A versioned ISO target requires an ISO download without extraction.")
        if folder_target:
            target = override.with_name(Path(member).name)
            check_link(target.parent)
        else:
            target = target_for_version(override, version) or default
        if versioned_iso or folder_target:
            check_link(target)
        tree = bool(recipe.extract_folder or (len(recipe.extract) > 1 and (override is None or folder_target)))
        files = companion_files(recipe.companion_dir, target)
        settings = frozenset(portable_settings(recipe, files))
        suffix = target.suffix.lower()
        archive_target = suffix in PORTABLE_ARCHIVES and suffix == Path(archive).suffix.lower()
        if recipe.working_files and not archive_target:
            raise ValueError("Working files require a ZIP, 7z or RAR archive and a target with the same extension.")
        launchers = ()
        if archive_target and recipe.detect_shortcuts and not recipe.extract and not recipe.working_files:
            check_link(target.parent)
            check_link(target)
            launchers = tuple(name for name in shortcut_targets(target.parent) if portable_launcher(name))
        output = cls(member, target, tree,
                     shortcut_path(recipe.shortcut) if recipe.shortcut else None,
                     files, settings, recipe.apply_custom_settings, override if versioned_iso or folder_target else None,
                     shortcut_targets=launchers)
        return output.with_working_files(recipe, state)

    def matches_shortcuts(self, state):
        return self.shortcut_targets == tuple((state or {}).get("shortcut_targets", ()))

    def learn_current_files(self, recipe, state):
        if not self.shortcut_targets or not state:
            return self
        return replace(self, required_files=current_working_files(self, recipe, state))

    def check_required_files(self, names):
        available = set(map(Path, names))
        for path in self.required_files:
            if path not in available:
                raise ValueError(message("Missing archive member: {name}", name=path.as_posix()))

    def with_working_files(self, recipe, state):
        names = working_files_for(recipe, state) if self.matches_shortcuts(state) else recipe.working_files
        if names:
            target = self.path
            check_link(target.parent)
            check_link(target)
            for name in names:
                relative = Path(name)
                if (relative.parts[0].casefold() == target.name.casefold()
                        or relative in self.companions or recipe.is_portable_setting(relative)):
                    raise ValueError(message("Working file conflicts with the archive or saved settings: {path}", path=name))
                path = target.parent
                for part in relative.parts:
                    path /= part
                    check_link(path)
        return replace(self, working_files=names)

    def companion_issue(self, state):
        for relative, source in self.companions.items():
            target = self.path.parent / relative
            if relative in self.settings:
                if self.apply_settings:
                    if not target.is_file() or digest(target) != digest(source):
                        return message("Apply custom settings: {path}", path=target)
                    continue
                if not self.tree or "files/" + relative.as_posix() not in state["sha256"]:
                    continue
            if not target.is_file():
                return message("Missing file: {path}", path=target)
        return ""

    def issue(self, state, full):
        published = state.get("published", {})
        if self.path != Path(published.get("path", "")):
            return message("Publish the verified file to {path}", path=self.path)
        issue = file_issue(self.path, state["sha256"].get(self.member), published.get("stat"), full)
        if not issue and not self.matches_shortcuts(state):
            return "Refresh the working files for this folder's shortcuts."
        if not issue and (self.tree or self.working_files):
            names = tree_members(state) if self.tree else ("files/" + name for name in self.working_files)
            for name in names:
                if Path(name[6:]) in self.companions:
                    continue
                issue = file_issue(self.path.parent / name[6:], state["sha256"].get(name),
                                   published.get("stats", {}).get(name), full)
                if issue:
                    break
        if not issue:
            if issue := self.companion_issue(state):
                return issue
            if self.tree and sorted(p.as_posix() for p in self.companions) != published.get("companions", []):
                return "Publish companion files"
        if not issue and self.shortcut:
            link = published.get("shortcut", {})
            if self.shortcut != Path(link.get("path", "")):
                return message("Create Start menu shortcut: {path}", path=self.shortcut)
            issue = file_issue(self.shortcut, link.get("sha256"), link.get("stat"), full)
        return issue


def matches(state, recipe, release):
    return (state is not None and state["version"] == release.version
            and (state.get("modified", "") == release.modified or (release.checksum and not release.modified))
            and recipe.matches_fingerprint(state.get("recipe"))
            and (not release.release_type or saved_release_type(state) == release.release_type)
            and state.get("archive", recipe.archive) == release.archive
            and (not release.checksum or state["sha256"].get(release.archive) == release.checksum))


def saved_release_type(state):
    return state.get("release_type") or github_release_type(state["version"])


def pending_outside_channel(recipe, pending):
    return bool(recipe.github and pending and not recipe.allows_release_type(saved_release_type(pending)))


def saved_version_is_newer(recipe, state, offered, release_type="", published_at=""):
    return (state is not None and recipe.matches_fingerprint(state.get("recipe"))
            and version_is_newer(state["version"], offered, offered_type=release_type, offered_at=published_at,
                                 installed_type=saved_release_type(state) if recipe.github else "",
                                 installed_at=state.get("published_at", "")))


def executable_version(path):
    if os.name != "nt" or path.suffix.lower() not in {".exe", ".dll", ".scr", ".cpl", ".ocx"} or not path.is_file():
        return None
    try:
        return windows_product_version(path, fixed_fallback=True)
    except (OSError, ValueError):
        return None


def installed_versions(target, candidate, saved_version=None):
    installed = executable_version(target)
    if installed and (offered := saved_version or executable_version(candidate)) and version_is_newer(installed, offered):
        return installed, offered


def versions_against_publication(root, output, state):
    return installed_versions(output.path, root / "releases" / state["release"] / output.member,
                              state.get("published", {}).get("file_version"))


def remember_published_file_version(root, output, state):
    published = state["published"]
    if "member" not in published or "file_version" not in published:
        published["member"] = output.member
        published["file_version"] = executable_version(output.path)
        write_state(root / "current.json", state)


class DowngradeSkipped(Exception):
    pass


def protect_installed_version(target, candidate):
    if versions := installed_versions(target, candidate):
        raise DowngradeSkipped(*versions)


def downgrade_result(installed, offered, available):
    return Result(DOWNGRADE_SKIPPED, installed, available,
                  message("Kept version {installed} because {offered} is older.",
                          installed=installed, offered=offered))


def discard_candidate(root, candidate, current):
    pending = read_state(root, "pending.json")
    if pending and pending["release"] == candidate["release"]:
        (root / "pending.json").unlink()
    if not current or current["release"] != candidate["release"]:
        folder = root / "releases" / candidate["release"]
        check_link(root)
        check_link(folder.parent)
        check_link(folder)
        if folder.is_dir():
            shutil.rmtree(folder, onexc=retry_readonly_removal)


def partial_paths(root):
    return root / ".download.part", root / ".download.json"


def discard_partial(root):
    for path in partial_paths(root):
        check_link(path)
        path.unlink(missing_ok=True)


def resume_info(part, metadata, key, checksum):
    try:
        stat_info = part.stat()
        saved = json.loads(metadata.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(saved, dict) or saved.get("key") != key or stat_info.st_nlink != 1:
        return None
    offset, total, validator = stat_info.st_size, saved.get("total"), saved.get("validator")
    if not offset or (total is not None and (type(total) is not int or offset > total)):
        return None
    if checksum:
        return offset, total, ""
    if not isinstance(validator, str) or not validator or not validator.isascii() or not validator.isprintable():
        return None
    if offset == total or ("stamp" in saved and saved["stamp"] != stamp(part)):
        return None
    return offset, total, validator


def download_file(root, target, open_stream, identity, checksum, on_progress, *, size=None):
    """Keep only the unfinished transfer outside the disposable staging directory."""
    part, metadata = partial_paths(root)
    for path in (root, part, metadata):
        check_link(path)
    # Avoid persisting signed URLs. A known digest also permits a different mirror.
    key = hashlib.sha256(json.dumps([identity, checksum, size]).encode()).hexdigest()
    offset, total, validator = resume_info(part, metadata, key, checksum) or (0, size, "")
    if offset and offset == total:
        # A cancellation after the last write can go straight to SHA-256 verification.
        part.rename(target)
        metadata.unlink()
        return
    read = partial(download_chunks, open_stream, offset, total, validator)
    with closing(publisher_items(read)) as chunks:
        offset, length, validator = next(chunks)
        total = size if size is not None else length
        if not offset:
            discard_partial(root)
        path = part if checksum or validator else target
        if path == part:
            state = {"key": key, "total": total, "validator": "" if checksum else validator}
            write_state(metadata, state)
        try:
            with path.open("ab" if offset else "xb") as output:
                write_chunks(chunks, output, total, on_progress, offset=offset)
            check_canceled()
            received = path.stat().st_size
            if not received or (total is not None and received != total):
                raise ValueError("Incomplete or empty download")
        except Exception:
            if path == part and not checksum and part.is_file():
                write_state(metadata, {**state, "stamp": stamp(part)})
            raise
    if path == part:
        part.rename(target)
        metadata.unlink()


def download(root, recipe, release, on_progress=None, *, local_archive=None, output=None):
    releases = root / "releases"
    releases.mkdir(exist_ok=True)
    release_id = uuid.uuid4().hex
    with tempfile.TemporaryDirectory(dir=root, prefix=".stage-") as temp:
        folder = Path(temp) / "payload"
        folder.mkdir()
        members = recipe.versioned_members(release.version)
        identity = (recipe.fingerprint(), release.version, release.archive, release.modified,
                    release.asset, release.download if not release.checksum else "")
        if local_archive is not None:
            shutil.copyfile(local_archive, folder / release.archive)
        else:
            download_file(root, folder / release.archive, partial(open_download, members, release),
                          identity, release.checksum, on_progress)
        archive = folder / release.archive
        archive_checksum = verify_download(archive, release)
        if output and output.shortcut_targets:
            members = detect_working_files(archive, output, members)
        stage_release(members, release, folder)
        names = members.expected_files(release.archive)
        if recipe.extract_folder:
            names = [release.archive, *(p.relative_to(folder).as_posix() for p in
                                        (folder / "files").rglob("*") if p.is_file())]
        state = {"version": release.version, "release": release_id, "recipe": recipe.fingerprint(),
                 "archive": release.archive, "sha256": {
                     name: archive_checksum if name == release.archive else digest(folder / name) for name in names},
                 "stats": {name: stamp(folder / name) for name in names}}
        if output and output.shortcut_targets:
            state["shortcut_targets"] = list(output.shortcut_targets)
        if release.modified:
            state["modified"] = release.modified
        if release.release_type:
            state["release_type"] = release.release_type
        if release.published_at:
            state["published_at"] = release.published_at
        # Windows can briefly hold newly extracted files open after validation.
        for delay in (0.05, 0.15, 0.4, None):
            check_canceled()
            try:
                folder.rename(releases / release_id)
                break
            except PermissionError as exc:
                if delay is None or getattr(exc, "winerror", None) not in {5, *SHARING_ERRORS}:
                    raise
                wait_cancellable(delay)
    return state


class PublishPending(Exception):
    pass


@cache
def windows_file_handles():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    open_file.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    return open_file, kernel.CloseHandle


def file_in_use(path):
    if os.name != "nt":
        return False
    open_file, close_handle = windows_file_handles()
    # A write request detects mapped executables. DELETE detects handles that block renames.
    handle = open_file(str(path), 0x40010000, 7, None, 3, 0x02000000, None)
    if handle == ctypes.c_void_p(-1).value:
        return ctypes.get_last_error() in SHARING_ERRORS
    close_handle(handle)
    return False


def publication_lock(error, output):
    code = getattr(error, "winerror", None)
    if code != 5 and code not in SHARING_ERRORS:
        return None
    paths = [Path(path) for path in (error.filename2, error.filename) if path]
    for path in paths:
        if file_in_use(path):
            return path
        if output.tree and path == output.path.parent:
            if locked := next((child for child in path.rglob("*") if file_in_use(child)), None):
                return locked
    if code in SHARING_ERRORS:
        return paths[0] if paths else output.path
    return None


def publish_tree(root, folder, state, output):
    """Switch the staged app into place, preserving files the user or app added."""
    live = output.path.parent
    previous = previous_app_folder(root, live)
    if any(path.is_symlink() or path.is_junction() for path in (live, previous)):
        raise ValueError("Unexpected link at the item directory")
    if previous.exists() and not live.exists():
        previous.rename(live)
    names = list(tree_members(state))
    old_state = read_state(root, "current.json") or {"sha256": {}}
    old_published = old_state.get("published", {})
    old_files = set()
    if old_published.get("path") and Path(old_published["path"]).parent == live:
        old_files = {Path(name[6:]) for name in tree_members(old_state) if name in old_published.get("stats", {})}
        old_files.add(Path(Path(old_published["path"]).name))
    managed = [name for name in names if Path(name[6:]) not in output.companions]
    obsolete = old_files.difference((Path(name[6:]) for name in names), output.companions)
    previous_companions = old_published.get("companions", [])
    companions = sorted(p.as_posix() for p in output.companions)
    if (not any((live / path).exists() for path in obsolete)
            and companions == previous_companions
            and not output.companion_issue(state)
            and all(not file_issue(live / name[6:], state["sha256"][name], None, True) for name in managed)):
        return {name: stamp(live / name[6:]) for name in managed}
    # Windows can rename a directory containing a running executable but cannot then clean it up.
    for path in old_files:
        if path.suffix.lower() in {".exe", ".dll"} and file_in_use(live / path):
            raise PermissionError(13, "File is in use", str(live / path), 32)
    live.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=live.parent, prefix=".publish-") as staging:
        ready = Path(staging) / "app"
        shutil.copytree(folder / "files", ready)
        for name in names:
            if digest(ready / name[6:]) != state["sha256"][name]:
                raise ValueError(message("Invalid staged item file: {name}", name=name))
        for relative, source in output.companions.items():
            existing = live / relative
            if existing.is_dir():
                raise ValueError(message("Companion file conflicts with an existing directory: {path}", path=relative))
            key = relative.as_posix()
            # On first import replace a pristine publisher default with the saved settings.
            old_default = old_state["sha256"].get("files/" + key)
            if relative in output.settings:
                if not output.apply_settings:
                    if not existing.is_file():
                        continue  # Keep the package default, if the publisher supplies one.
                    source = existing
            elif existing.is_file() and (key in previous_companions or not old_default or digest(existing) != old_default):
                source = existing
            destination = ready / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.is_dir():
                raise ValueError(message("Companion file conflicts with a package directory: {path}", path=relative))
            shutil.copy2(source, destination)
        if live.exists():
            for path in live.rglob("*"):
                relative = path.relative_to(live)
                if path.is_symlink() or path.is_junction():
                    raise ValueError(message("Unexpected link in item directory: {path}", path=path))
                if relative in old_files or (ready / relative).exists():
                    continue
                if path.is_dir():
                    (ready / relative).mkdir(parents=True, exist_ok=True)
                else:
                    (ready / relative).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, ready / relative)
            protect_installed_version(output.path, folder / output.member)
            if previous.exists():
                shutil.rmtree(previous)
            live.rename(previous)
        try:
            ready.rename(live)
        except OSError:
            if previous.exists():
                previous.rename(live)
            raise
    return {name: stamp(live / name[6:]) for name in managed}


def publish_working_files(folder, state, output, archive_temp, previous):
    """Update only the selected archive members. Other apps can share this directory."""
    live = output.path.parent
    paths = {"files/" + name: live / name for name in output.working_files}
    changed = {key: path for key, path in paths.items()
               if file_issue(path, state["sha256"][key], None, True)}
    if output.shortcut_targets:
        # A shortcut authorizes the launcher, not an unrelated existing support file.
        launchers = tuple(map(Path, output.shortcut_targets))
        published = (previous or {}).get("published", {})
        for key, path in list(changed.items()):
            relative = path.relative_to(live)
            if not path.exists() or relative in launchers:
                continue
            original = output.required_files.get(relative)
            if not original:
                raise ValueError(message("A different file already exists at {path}", path=path))
            managed_runtime = key in published.get("stats", {}) and runtime_file(relative, launchers)
            if not managed_runtime and digest(path) != original:
                # This learned file has become personal data. Stop managing it.
                del paths[key], changed[key]
    if changed:
        for path in paths.values():
            if path.is_file() and file_in_use(path):
                raise PermissionError(13, "File is in use", str(path), 32)
    with tempfile.TemporaryDirectory(dir=live, prefix=".publish-") as staging:
        ready = Path(staging)
        for key, path in changed.items():
            protect_installed_version(path, folder / key)
            staged = ready / key
            staged.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(folder / key, staged)
            if digest(staged) != state["sha256"][key]:
                raise ValueError(message("Invalid staged item file: {name}", name=key))
        # Keep the previous set usable if Windows locks a file during the switch.
        with ExitStack() as rollback:
            for key, path in changed.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                old = ready / "previous" / key
                if path.exists():
                    old.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, old)
                os.replace(ready / key, path)
                if old.exists():
                    rollback.callback(os.replace, old, path)
                else:
                    rollback.callback(path.unlink, missing_ok=True)
            if archive_temp is not None:
                os.replace(archive_temp, output.path)
            rollback.pop_all()
    return {key: stamp(path) for key, path in paths.items()}


def archive_previous(root, recipe, previous):
    """Save the old working release before replacing it, using its recorded checksums."""
    releases = root / "releases"
    folder = releases / previous["release"]
    check_link(folder)
    if folder.exists():
        return
    published = previous.get("published", {})
    primary = Path(published.get("path", ""))
    if not primary.is_absolute() or not primary.is_file():
        return
    member = published.get("member")
    if member is None:
        archive = filename(previous.get("archive", recipe.archive))
        member = recipe.versioned_members(previous["version"]).primary(archive)
    paths = {name: primary.parent / name[6:] for name in tree_members(previous)
             if name in published.get("stats", {})}
    paths[member] = primary
    with tempfile.TemporaryDirectory(dir=releases, prefix=".history-") as temp:
        snapshot = Path(temp) / "release"
        for name, source in paths.items():
            for part in (*reversed(source.parents), source):
                check_link(part)
            checksum = previous["sha256"].get(name)
            if not checksum or not source.is_file():
                return
            copy = snapshot.joinpath(*(filename(part) for part in name.split("/")))
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, copy)
            if digest(copy) != checksum:
                return
        snapshot.rename(folder)


def publish(root, recipe, state, output, archive, previous, previous_versions):
    folder = root / "releases" / state["release"]
    state["archive"] = archive
    state.pop("publication_lock", None)
    if "stats" not in state:
        state["stats"] = {name: stamp(folder / name) for name in recipe.versioned_members(state["version"]).expected_files(archive)}
    target = output.path
    source = folder / output.member
    checksum = state["sha256"][output.member]
    temp = None
    try:
        if not output.tree:
            target.parent.mkdir(parents=True, exist_ok=True)
        if not output.tree and file_issue(target, checksum, None, True):
            previous_path = (previous or {}).get("published", {}).get("path")
            if output.template and target.exists() and (not previous_path or target != Path(previous_path)):
                raise ValueError(message("A different file already exists at {path}", path=target))
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".releaseshelf-", delete=False) as handle:
                temp = Path(handle.name)
                with source.open("rb") as stream:
                    for chunk in read_chunks(stream):
                        handle.write(chunk)
            if digest(temp) != checksum:
                raise ValueError(message("SHA-256 mismatch while publishing {target}", target=target))
        # Once journaled, finish the commit even if the UI requests cancellation.
        check_canceled()
        if output.tree or temp is not None:
            protect_installed_version(target, source)
        write_state(root / "pending.json", state)
        with cancel_scope(None):
            if previous_versions and previous and previous["version"] != state["version"]:
                archive_previous(root, recipe, previous)
            if output.tree:
                stats = publish_tree(root, folder, state, output)
            else:
                publish_companions(output.companions, target.parent, output.settings, output.apply_settings)
                if output.working_files:
                    stats = publish_working_files(folder, state, output, temp, previous)
                elif temp is not None:
                    protect_installed_version(target, source)
                    os.replace(temp, target)
            state["published"] = {"path": str(target), "stat": stamp(target), "member": output.member,
                                  "file_version": executable_version(target)}
            if output.tree or output.working_files:
                state["published"]["stats"] = stats
                if output.companions:
                    state["published"]["companions"] = sorted(p.as_posix() for p in output.companions)
            if output.shortcut:
                launcher = target.parent / output.working_files[0] if output.working_files else target
                write_shortcut(output.shortcut, launcher)
                state["published"]["shortcut"] = {"path": str(output.shortcut), "stat": stamp(output.shortcut),
                                                  "sha256": digest(output.shortcut)}
            remove_superseded_output(root, previous, output)
    except ValueError:
        # Keep a verified release available for retry if the publication copy is damaged.
        write_state(root / "pending.json", state)
        raise
    except OSError as exc:
        if locked := publication_lock(exc, output):
            state["publication_lock"] = {"target": str(target), "path": str(locked)}
        write_state(root / "pending.json", state)
        if locked:
            raise PublishPending(message("Publication pending: {path}", path=target)) from exc
        raise PublishPending(message("Verified download saved. Close any program using "
                                     "{target} or check write access, then run fetch again. {error}", target=target, error=str(exc))) from exc
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    history = []
    if previous and previous_versions:
        versions = {state["version"]}
        for entry in (previous, *previous.get("history", [])):
            if entry["version"] not in versions and (root / "releases" / entry["release"]).is_dir():
                history.append({"version": entry["version"], "release": entry["release"]})
                versions.add(entry["version"])
                if len(history) == previous_versions:
                    break
    if history:
        state["history"] = history
    else:
        state.pop("history", None)
    state.pop("app_update", None)
    state.pop("manual_install", None)
    write_state(root / "current.json", state)
    (root / "pending.json").unlink(missing_ok=True)


@dataclass(frozen=True)
class AppUpdate:
    app: Path | None
    package: Path


def saved_app_update(candidate, current):
    data = candidate.get("app_update")
    if isinstance(data, dict):
        app, package = (data.get(key) for key in ("app", "package"))
        if all(isinstance(value, str) and "\x00" not in value and Path(value).is_absolute()
               for value in (app, package)) and Path(app).suffix.lower() == ".exe":
            app, package = Path(app), Path(package)
            previous = Path((current or {}).get("published", {}).get("path", ""))
            # Older builds staged separate installers for automatic installation.
            if app not in (package, previous) and package.suffix.lower() not in PORTABLE_ARCHIVES:
                app = None
            return AppUpdate(app, package)
    return None


@dataclass
class Result:
    status: str
    local: str = "-"
    available: str = "-"
    detail: str = ""
    locked_path: Path | None = None
    app_update: AppUpdate | None = None
    waiting_for_close: bool = False
    manual_install: bool = False

    @property
    def display_status(self):
        if self.manual_install:
            return self.status
        if self.waiting_for_close:
            return WAITING_FOR_CLOSE
        return FILES_IN_USE if self.locked_path is not None else self.status

    def running_executable_blocks_publication(self):
        app = self.app_update.app if self.app_update else None
        if app is not None and app_is_running(app):
            return True
        locked = self.locked_path
        return bool(locked and locked != app and locked.suffix.lower() == ".exe" and app_is_running(locked))


def pending_result(pending, current, detail):
    update = saved_app_update(pending, current)
    manual_install = pending.get("manual_install") is True
    locked = None
    lock = pending.get("publication_lock")
    if isinstance(lock, dict) and isinstance(lock.get("path"), str) and isinstance(lock.get("target"), str):
        path = Path(lock["path"])
        if path.is_absolute() and "\x00" not in lock["path"]:
            locked = path
            detail = message("Publication pending: {path}", path=lock["target"])
    result = Result("Pending", current["version"] if current else "-", pending["version"], detail,
                    locked, update, manual_install=manual_install)
    if manual_install:
        result.detail = message("Use Install to apply the downloaded update.")
    elif result.running_executable_blocks_publication():
        result.waiting_for_close = True
        result.detail = message("Waiting for the app to close")
    return result


def defer_app_install(root):
    path = root / "pending.json"
    if not path.is_file():
        return None
    with fetch_lock(root):
        pending = read_state(root, path.name)
        current = read_state(root, "current.json")
        if not pending or not (saved_app_update(pending, current) or pending.get("publication_lock")):
            return None
        if pending.get("manual_install") is not True:
            pending["manual_install"] = True
            write_state(path, pending)
        return pending_result(pending, current, "")


def run_release(action, root, recipe, release, override, on_progress=None, *,
                defer_download=False, previous_versions=0, update_app_path=None):
    """Return the resolved release if a network transfer is required and deferred."""
    state = read_state(root, "current.json")
    pending = read_state(root, "pending.json")
    local = state["version"] if state else "-"
    if pending_outside_channel(recipe, pending):
        if action == "fetch":
            discard_candidate(root, pending, state)
        pending = None
    if saved_version_is_newer(recipe, state, release.version, release.release_type, release.published_at):
        if action == "fetch" and matches(pending, recipe, release):
            discard_candidate(root, pending, state)
        return downgrade_result(local, release.version, release.version)
    output = Output.for_release(root, recipe.versioned_members(release.version), release.archive, override,
                                state or pending, release.version)
    same = matches(state, recipe, release)
    issue = ""
    if same:
        issue = output.issue(state, action == "fetch")
        if not issue and pending is None:
            if action == "fetch":
                remember_published_file_version(root, output, state)
                prune_releases(root, recipe, output, state, previous_versions=previous_versions)
            return Result("Latest", local, release.version, str(output.path))
        if issue and (versions := versions_against_publication(root, output, state)):
            return downgrade_result(*versions, release.version)

    if not state:
        reason = message("Missing manifest: {path}", path=root / "current.json")
    elif local != release.version:
        reason = message("Saved version {local}, available version {available}", local=local, available=release.version)
    else:
        reason = issue or message("Recipe or release asset changed")
    if action == "check":
        if matches(pending, recipe, release):
            return pending_result(pending, state, message("Publication pending: {path}", path=output.path))
        return Result("Repair needed" if same else "Update available", local, release.version, reason)

    candidate = None
    if (matches(pending, recipe, release) and output.matches_shortcuts(pending)
            and not cache_issue(root, recipe, pending, release.archive, True)):
        candidate = pending.copy()
    if (candidate is None and same and output.matches_shortcuts(state)
            and not cache_issue(root, recipe, state, release.archive, True)):
        candidate = state.copy()
    local_archive = None
    if (candidate is None and same and (output.working_files or not output.matches_shortcuts(state))
            and output.path == Path(state.get("published", {}).get("path", ""))
            and not file_issue(output.path, state["sha256"].get(release.archive), None, True)):
        # The cache may have been pruned. Repair the shortcut copy from the verified archive.
        release = replace(release, checksum=state["sha256"][release.archive])
        local_archive = output.path
    if candidate is None and local_archive is None and defer_download:
        return release
    output = output.learn_current_files(recipe, state)
    if candidate and output.required_files.keys() - set(map(Path, working_files_for(recipe, candidate))):
        # A cached update may have been staged before we learned all required files.
        local_archive = root / "releases" / candidate["release"] / release.archive
        release = replace(release, checksum=candidate["sha256"][release.archive])
        candidate = None
    status = "Cached" if candidate is not None or local_archive is not None else "Updated"
    if candidate is None:
        candidate = download(root, recipe, release, on_progress, local_archive=local_archive, output=output)
    detail = message("Fetch needed: {reason}\n{path}", reason=reason, path=output.path)
    return publish_release(root, recipe, candidate, output, release.archive, state, status, detail,
                           previous_versions, update_app_path=update_app_path, request_close=not same)


def publish_release(root, recipe, candidate, output, archive, state, status, detail, previous_versions, *,
                    update_app_path=None, request_close=False, install=False):
    if not output.matches_shortcuts(candidate):
        return Result("Repair needed", detail="Shortcuts changed. Run Get updates again.")
    if output.shortcut_targets:
        output = output.with_working_files(recipe, candidate)
        output.check_required_files(output.working_files)
        if output.working_files:
            update_app_path = None
    if update_app_path and candidate.get("manual_install") is True and not install:
        return pending_result(candidate, state, detail)
    old_path = Path((state or {}).get("published", {}).get("path", ""))
    update = saved_app_update(candidate, state)
    app = update_app_path(recipe, output.path, old_path) if update_app_path and (update or request_close) else None
    if update and (update.package != output.path or (update_app_path and update.app != app)):
        candidate.pop("app_update", None)
        update = None
    try:
        if update and update.app is not None and app_is_running(update.app):
            return pending_result(candidate, state, detail)
        if not update and request_close and app is not None and app.is_file():
            check_canceled()
            with cancel_scope(None):
                if request_app_close(app):
                    candidate["app_update"] = {"app": str(app), "package": str(output.path)}
                    candidate.pop("publication_lock", None)
                    write_state(root / "pending.json", candidate)
                    return pending_result(candidate, state, detail)
        publish(root, recipe, candidate, output, archive, state, previous_versions)
    except JobCanceled:
        if status == "Updated":
            shutil.rmtree(root / "releases" / candidate["release"])
        raise
    except DowngradeSkipped as exc:
        discard_candidate(root, candidate, state)
        return downgrade_result(*exc.args, candidate["version"])
    except PublishPending as exc:
        prune_releases(root, recipe, output, state, candidate)
        return pending_result(candidate, state, error_detail(exc))
    with cancel_scope(None):
        prune_releases(root, recipe, output, candidate, previous_versions=previous_versions)
    if update and app is not None and app == old_path and output.path.suffix.lower() == ".exe":
        update = AppUpdate(output.path, output.path)
    return Result(status, candidate["version"], candidate["version"], detail,
                  app_update=update if app is not None else None)


def resume_publication(root, recipe, override, *, previous_versions=0, update_app_path=None, install=False):
    with fetch_lock(root):
        state = read_state(root, "current.json")
        pending = read_state(root, "pending.json")
        local = state["version"] if state else "-"
        if not pending:
            return Result("Latest" if state else "Unknown", local)
        if pending_outside_channel(recipe, pending):
            discard_candidate(root, pending, state)
            return Result("Unknown", local, detail="The queued version is outside the selected release channel.")
        result = pending_result(pending, state, "Run Get updates to retry publication.")
        if (result.waiting_for_close or (result.locked_path is not None and file_in_use(result.locked_path))
                or (result.locked_path is None and result.app_update is None)):
            return result
        if not recipe.matches_fingerprint(pending.get("recipe")):
            return Result("Repair needed", local, detail="Recipe differs from the saved release")
        archive = filename(pending.get("archive", recipe.archive))
        version = pending["version"]
        if saved_version_is_newer(recipe, state, version, pending.get("release_type", ""),
                                  pending.get("published_at", "")):
            discard_candidate(root, pending, state)
            return downgrade_result(local, version, version)
        output = Output.for_release(root, recipe.versioned_members(version), archive, override, state or pending, version)
        target = result.app_update.package if result.app_update else Path(pending["publication_lock"]["target"])
        if output.path != target:
            return Result("Repair needed", local,
                          detail=message("Publish the verified file to {path}", path=output.path))
        if issue := cache_issue(root, recipe, pending, archive, True):
            return Result("Repair needed", local, version, issue)
        output = output.learn_current_files(recipe, state)
        return publish_release(root, recipe, pending, output, archive, state, "Cached", str(output.path),
                               previous_versions, update_app_path=update_app_path, install=install)


def verify(root, recipe, override):
    state = read_state(root, "current.json")
    pending = read_state(root, "pending.json")
    if pending_outside_channel(recipe, pending):
        pending = None
    if not state:
        detail = message("Missing manifest: {path}", path=root / "current.json")
        return pending_result(pending, state, detail) if pending else Result("Repair needed", detail=detail)
    local = state["version"]
    if not recipe.matches_fingerprint(state.get("recipe")):
        return Result("Repair needed", local, detail="Recipe differs from the saved release")
    if pending and saved_app_update(pending, state):
        return pending_result(pending, state, "Publication pending. Run fetch to finish.")
    archive = filename(state.get("archive", recipe.archive))
    output = Output.for_release(root, recipe.versioned_members(local), archive, override, state, local)
    issue = output.issue(state, True)
    if issue:
        if versions := versions_against_publication(root, output, state):
            return downgrade_result(*versions, local)
        return Result("Repair needed", local, detail=issue)
    if pending:
        return pending_result(pending, state, "Publication pending. Run fetch to finish.")
    return Result("Verified", local, detail=message("SHA-256 verified: {path}", path=output.path))
