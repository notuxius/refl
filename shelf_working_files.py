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


def existing_support_file(package, item, name, live, learned):
    """Learn unusual dependencies only from a matching, already unpacked copy."""
    if (is_installer(Path(name)) or Path(name).suffix.lower() in {".lnk", ".url", ".reg", ".ps1", ".log"}
            or name.split("/")[0].casefold() in {"settings", "_settings", "profiles", "config"}):
        return False
    path = live
    for part in name.split("/"):
        path /= filename(part)
        if path.is_symlink() or path.is_junction():
            return False
    if "files/" + name in learned:
        return True  # Recheck for local edits when publishing, including after a lock.
    if not path.is_file() or path.stat().st_size != item.file_size:
        return False
    with package.open(item) as stream:
        return digest(path) == file_sha256(stream)


def detect_working_files(archive, output, recipe, previous=None):
    """Require a unique path match, allowing a common publisher wrapper directory."""
    learned = {}
    published = (previous or {}).get("published", {})
    if previous and previous.get("shortcut_targets") and Path(published.get("path", "")).parent == output.path.parent:
        learned = published.get("stats", {})
    with zipfile.ZipFile(archive) as package:
        return select_members(package, output, recipe, learned)


def select_members(package, output, recipe, learned):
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
    if not launchers:
        return recipe
    if len(prefixes) != 1:
        raise ValueError("Shortcut targets are in different ZIP folders. Specify working_files in the recipe.")
    folder = prefixes.pop()
    prefix = folder + "/" if folder else ""
    apps = tuple(map(Path, launchers))
    names = list(launchers)
    seen = set()
    for item in entries:
        check_canceled()
        if not item.filename.startswith(prefix):
            continue
        name = item.filename[len(prefix):]
        path = Path(name)
        if name not in launchers:
            if path in output.companions or recipe.is_portable_setting(path):
                continue
            if not runtime_file(path, apps) and not existing_support_file(
                    package, item, name, output.path.parent, learned):
                continue
            names.append(name)
        for part in name.split("/"):
            filename(part)
        if name.casefold() in seen or stat.S_ISLNK(item.external_attr >> 16):
            raise ValueError(message("Invalid staged item file: {name}", name=name))
        seen.add(name.casefold())
    return replace(recipe, working_files=tuple(names), working_folder=folder)
