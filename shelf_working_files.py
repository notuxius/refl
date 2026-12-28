"""Match Windows shortcuts to portable archive members without running the app."""

from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import re
import stat
import zipfile

from fetch_sources import PORTABLE_ARCHIVES, digest, filename, windows_archive
from shelf_cancel import check_canceled, file_sha256
from shelf_message import message


INSTALLER_SUFFIXES = {".msi", ".msix", ".msixbundle", ".appx", ".appxbundle"}
RUNTIME_SUFFIXES = {".dll", ".ocx", ".pyd", ".node", ".mui", ".pak", ".asar", ".rcc", ".qm"}
RESOURCE_SUFFIXES = {".dat", ".bin", ".ico", ".png", ".bmp", ".svg", ".jpg", ".ttf", ".woff", ".woff2"}
RESOURCE_DIRS = {"assets", "resources", "locales"}
RUNTIME_DIRS = RESOURCE_DIRS | {"bin", "lib", "libs", "platforms", "plugins", "runtimes", "translations"}


def is_installer(path):
    if path.suffix.lower() in INSTALLER_SUFFIXES:
        return True
    stem = path.stem.casefold()
    return (path.suffix.lower() == ".exe" and "uninstall" not in stem
            and re.search(r"(?:setup|installer|^install)(?:[._ -]|x64|x86|arm64|v?\d)*$", stem) is not None)


def portable_launcher(name):
    path = Path(name)
    return path.suffix.lower() == ".exe" and not is_installer(path) and not path.stem.casefold().startswith("unins")


def runtime_file(path, launchers):
    for app in launchers:
        if not path.is_relative_to(app.parent):
            continue
        dirs = path.relative_to(app.parent).parts[:-1]
        if dirs and dirs[0].casefold() not in RUNTIME_DIRS:
            continue
        if path.suffix.lower() in RUNTIME_SUFFIXES:
            return True
        if dirs and dirs[0].casefold() in RESOURCE_DIRS and path.suffix.lower() in RESOURCE_SUFFIXES:
            return True
        if not dirs and path.name.casefold() in {
                app.stem.casefold() + ext for ext in (".deps.json", ".runtimeconfig.json", ".exe.manifest")}:
            return True
    return False


def support_file(path):
    return (not is_installer(path) and path.suffix.lower() not in {".lnk", ".url", ".reg", ".ps1", ".log"}
            and path.parts[0].casefold() not in {"settings", "_settings", "profiles", "config"})


@contextmanager
def working_archive(source):
    """ZIP supports random reads. For a sequential 7z/RAR stream retain only hashes."""
    archive = Path(source.name)
    if archive.suffix.lower() == ".zip":
        with zipfile.ZipFile(source) as package:
            def checksum(name, size):
                item = package.getinfo(name)
                if item.file_size == size:
                    with package.open(item) as stream:
                        return file_sha256(stream)

            entries = [(item.filename, stat.S_ISLNK(item.external_attr >> 16))
                       for item in package.infolist() if not item.is_dir()]
            yield entries, checksum
        return

    entries = []
    hashes = {}
    with windows_archive(archive) as stream:
        for item in stream:
            check_canceled()
            if item.isdir():
                continue
            name = item.name.removeprefix("./")
            entries.append((name, not item.isreg()))
            if item.isreg():
                with stream.extractfile(item) as content:
                    hashes[name, item.size] = file_sha256(content)
    yield entries, lambda name, size: hashes.get((name, size))


def matching_checksum(checksum, member, relative, live):
    """Learn unusual dependencies only from a matching, already unpacked copy."""
    path = live
    for part in relative.parts:
        path /= part
        if path.is_symlink() or path.is_junction():
            return None
    if not path.is_file():
        return None
    value = checksum(member, path.stat().st_size)
    return value if value and digest(path) == value else None


def current_working_files(output, recipe, previous):
    """Keep the original hashes for checking ownership again at publication."""
    published = previous.get("published", {})
    archive = Path(published.get("path", ""))
    if archive.parent != output.path.parent or archive.suffix.lower() not in PORTABLE_ARCHIVES:
        return {}
    targets = set(map(Path, output.shortcut_targets))
    removed = set(map(Path, previous.get("shortcut_targets", ()))) - targets
    tracked = {Path(key[6:]): previous["sha256"][key] for key in published.get("stats", {})
               if key.startswith("files/") and key in previous["sha256"]}
    required = {}
    if not targets.isdisjoint(tracked):
        for path, checksum in tracked.items():
            if path in targets or (path not in removed and path not in output.companions
                                   and not recipe.is_portable_setting(path) and support_file(path)):
                required[path] = checksum

    # A new shortcut can identify previously unmanaged files. Compare them with the
    # verified old archive while their bytes still match, even if the wrapper will change.
    checksum = previous["sha256"].get(previous.get("archive"))
    if not checksum or archive.is_symlink() or archive.is_junction() or not archive.is_file():
        return required
    with archive.open("rb") as stream:
        if file_sha256(stream) != checksum:
            return required
        with working_archive(stream) as (entries, member_checksum):
            folder, launchers = match_launchers(entries, output)
            for name, member in working_members(entries, folder, launchers, output, recipe):
                path = Path(name)
                if path in required or path in removed:
                    continue
                if name in launchers:
                    required[path] = None  # The shortcut itself authorizes the launcher.
                elif support_file(path) and (value := matching_checksum(member_checksum, member, path, archive.parent)):
                    required[path] = value
    return required


def match_launchers(entries, output):
    """Require a unique path match, allowing a common publisher wrapper directory."""
    launchers = []
    prefixes = set()
    for target in output.shortcut_targets:
        suffix = "/" + target.casefold()
        matches = [name for name, _ in entries if ("/" + name.casefold()).endswith(suffix)]
        if not matches:
            if Path(target) in map(Path, output.working_files):
                raise ValueError(message("Missing archive member: {name}", name=target))
            continue
        if len(matches) != 1:
            if output.path.suffix.lower() == ".zip":
                raise ValueError(message("Expected exactly one ZIP member named {file}", file=target))
            raise ValueError(message("Duplicate or invalid archive entry: {name}", name=target))
        parts = matches[0].split("/")
        for part in parts:
            filename(part)
        depth = len(Path(target).parts)
        prefixes.add("/".join(parts[:-depth]))
        launchers.append("/".join(parts[-depth:]))
    if len(prefixes) > 1:
        raise ValueError("Shortcut targets are in different archive folders. Specify working_files in the recipe.")
    return prefixes.pop() if prefixes else "", launchers


def working_members(entries, folder, launchers, output, recipe):
    if not launchers:
        return
    prefix = folder + "/" if folder else ""
    seen = set()
    for member, unsafe in entries:
        check_canceled()
        if not member.startswith(prefix):
            continue
        name = member[len(prefix):]
        path = Path(name)
        if name not in launchers and (path in output.companions or recipe.is_portable_setting(path)):
            continue
        for part in name.split("/"):
            filename(part)
        if name.casefold() in seen or unsafe:
            raise ValueError(message("Invalid staged item file: {name}", name=name))
        seen.add(name.casefold())
        yield name, member


def detect_working_files(archive, output, recipe):
    with archive.open("rb") as stream, working_archive(stream) as (entries, checksum):
        folder, launchers = match_launchers(entries, output)
        apps = tuple(map(Path, launchers))
        names = list(launchers)
        for name, member in working_members(entries, folder, launchers, output, recipe):
            if name in launchers:
                continue
            path = Path(name)
            if (path in output.required_files or runtime_file(path, apps)
                    or (support_file(path) and matching_checksum(checksum, member, path, output.path.parent))):
                names.append(name)
    output.check_required_files(names)
    return replace(recipe, working_files=tuple(names), working_folder=folder)
