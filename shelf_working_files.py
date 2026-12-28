"""Match existing shortcut targets to portable files in a ZIP without running the app."""

from dataclasses import replace
from pathlib import Path
import re
import stat
import zipfile

from fetch_sources import digest, filename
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


def matching_checksum(package, item, relative, live):
    """Learn unusual dependencies only from a matching, already unpacked copy."""
    path = live
    for part in relative.parts:
        path /= part
        if path.is_symlink() or path.is_junction():
            return None
    if not path.is_file() or path.stat().st_size != item.file_size:
        return None
    with package.open(item) as stream:
        checksum = file_sha256(stream)
    return checksum if digest(path) == checksum else None


def current_working_files(output, recipe, previous):
    """Keep the original hashes for checking ownership again at publication."""
    published = previous.get("published", {})
    archive = Path(published.get("path", ""))
    if archive.parent != output.path.parent or archive.suffix.lower() != ".zip":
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
    # verified old ZIP while their bytes still match, even if the wrapper will change.
    checksum = previous["sha256"].get(previous.get("archive"))
    if not checksum or archive.is_symlink() or archive.is_junction() or not archive.is_file():
        return required
    with archive.open("rb") as stream:
        if file_sha256(stream) != checksum:
            return required
        with zipfile.ZipFile(stream) as package:
            folder, launchers = match_launchers(package, output)
            for name, item in working_members(package, folder, launchers, output, recipe):
                path = Path(name)
                if path in required or path in removed:
                    continue
                if name in launchers:
                    required[path] = None  # The shortcut itself authorizes the launcher.
                elif support_file(path) and (value := matching_checksum(package, item, path, archive.parent)):
                    required[path] = value
    return required


def match_launchers(package, output):
    """Require a unique path match, allowing a common publisher wrapper directory."""
    entries = [item for item in package.infolist() if not item.is_dir()]
    launchers = []
    prefixes = set()
    for target in output.shortcut_targets:
        suffix = "/" + target.casefold()
        matches = [item.filename for item in entries if ("/" + item.filename.casefold()).endswith(suffix)]
        if not matches:
            if Path(target) in map(Path, output.working_files):
                raise ValueError(message("Missing archive member: {name}", name=target))
            continue
        if len(matches) != 1:
            raise ValueError(message("Expected exactly one ZIP member named {file}", file=target))
        parts = matches[0].split("/")
        for part in parts:
            filename(part)
        depth = len(Path(target).parts)
        prefixes.add("/".join(parts[:-depth]))
        launchers.append("/".join(parts[-depth:]))
    if len(prefixes) > 1:
        raise ValueError("Shortcut targets are in different ZIP folders. Specify working_files in the recipe.")
    return prefixes.pop() if prefixes else "", launchers


def working_members(package, folder, launchers, output, recipe):
    if not launchers:
        return
    prefix = folder + "/" if folder else ""
    seen = set()
    for item in package.infolist():
        check_canceled()
        if item.is_dir() or not item.filename.startswith(prefix):
            continue
        name = item.filename[len(prefix):]
        path = Path(name)
        if name not in launchers and (path in output.companions or recipe.is_portable_setting(path)):
            continue
        for part in name.split("/"):
            filename(part)
        if name.casefold() in seen or stat.S_ISLNK(item.external_attr >> 16):
            raise ValueError(message("Invalid staged item file: {name}", name=name))
        seen.add(name.casefold())
        yield name, item


def detect_working_files(archive, output, recipe):
    with zipfile.ZipFile(archive) as package:
        folder, launchers = match_launchers(package, output)
        apps = tuple(map(Path, launchers))
        names = list(launchers)
        for name, item in working_members(package, folder, launchers, output, recipe):
            if name in launchers:
                continue
            path = Path(name)
            if (path in output.required_files or runtime_file(path, apps)
                    or (support_file(path) and matching_checksum(package, item, path, output.path.parent))):
                names.append(name)
    output.check_required_files(names)
    return replace(recipe, working_files=tuple(names), working_folder=folder)
