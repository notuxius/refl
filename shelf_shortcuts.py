"""Read Windows shortcut targets and publish current-user Start menu shortcuts."""

import ctypes
from functools import lru_cache
import json
import os
from pathlib import Path
import subprocess
from threading import Lock
import uuid

from shelf_i18n import tr


def shell_folder(folder):
    path = ctypes.create_unicode_buffer(32768)
    if not ctypes.windll.shell32.SHGetFolderPathW(None, folder, None, 0, path):
        return Path(path.value)


def shortcut_path(name):
    programs = shell_folder(2)
    if not programs:
        raise OSError("Could not locate the current user's Start menu Programs folder")
    return programs / (name + ".lnk")


def shortcut_roots():
    # Current and common Start menus (including Startup), desktops and pinned shortcuts.
    for folder in (11, 22, 16, 25):
        if root := shell_folder(folder):
            yield root
    if appdata := shell_folder(26):
        yield appdata / "Microsoft/Internet Explorer/Quick Launch/User Pinned"


_scan_lock = Lock()


@lru_cache(maxsize=4)
def read_shortcuts(snapshot):
    """Use a single hidden Shell session for each changed set of shortcuts."""
    if not snapshot:
        return ()
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = """
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$shell = New-Object -ComObject WScript.Shell
foreach ($path in (ConvertFrom-Json -InputObject ([Console]::In.ReadToEnd()))) {
    try {
        $target = $shell.CreateShortcut($path).TargetPath
        if ($target -like '*.exe') { [Console]::WriteLine($target) }
    } catch { continue }
}
"""
    try:
        result = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
            input=json.dumps([str(p) for p, _, _ in snapshot]).encode("ascii"),
            capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=20,
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError("Windows timed out reading shortcuts.") from exc
    if result.returncode:
        raise OSError("Windows could not read shortcuts.")
    return tuple(Path(line) for line in result.stdout.decode("utf-8-sig").splitlines())


def shortcut_targets(folder):
    if os.name != "nt":
        return ()

    def scan(paths):
        snapshot = []
        for path in paths:
            try:
                info = path.lstat()
                if not path.is_symlink() and not path.is_junction():
                    snapshot.append((path, info.st_mtime_ns, info.st_size))
            except OSError:
                continue
        with _scan_lock:
            return read_shortcuts(tuple(sorted(snapshot)))

    links = scan(p for root in shortcut_roots() for p in root.rglob("*.lnk"))
    local = scan(folder.glob("*.lnk"))
    return tuple(sorted({p.relative_to(folder).as_posix() for p in (*links, *local)
                         if p.is_relative_to(folder) and ".." not in p.parts}, key=str.casefold))


def write_shortcut(path, target, *, owned_folder=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".releaseshelf-{uuid.uuid4().hex}.lnk")
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = """
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$shell = New-Object -ComObject WScript.Shell
if ($env:RELEASESHELF_OWNED_FOLDER -and [IO.File]::Exists($env:RELEASESHELF_EXISTING_LINK)) {
    $existing = $shell.CreateShortcut($env:RELEASESHELF_EXISTING_LINK).TargetPath
    $prefix = $env:RELEASESHELF_OWNED_FOLDER + [IO.Path]::DirectorySeparatorChar
    if (!$existing.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw $env:RELEASESHELF_LINK_NAME_ERROR
    }
}
$link = $shell.CreateShortcut($env:RELEASESHELF_LINK)
$link.TargetPath = $env:RELEASESHELF_EXE
$link.WorkingDirectory = [IO.Path]::GetDirectoryName($env:RELEASESHELF_EXE)
$link.Save()
if ($shell.CreateShortcut($env:RELEASESHELF_LINK).TargetPath -ne $env:RELEASESHELF_EXE) {
    throw $env:RELEASESHELF_LINK_TARGET_ERROR
}
"""
    try:
        result = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
            env={**os.environ, "RELEASESHELF_LINK": str(temp), "RELEASESHELF_EXE": str(target.resolve()),
                 "RELEASESHELF_EXISTING_LINK": str(path),
                 "RELEASESHELF_OWNED_FOLDER": str(owned_folder) if owned_folder else "",
                 "RELEASESHELF_LINK_NAME_ERROR": tr("A different Start menu shortcut already uses this name."),
                 "RELEASESHELF_LINK_TARGET_ERROR": tr("The saved shortcut target differs from the published executable.")},
            capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=30,
        )
        if result.returncode:
            raise OSError(result.stderr.decode("utf-8", errors="replace").strip() or "Windows could not create the shortcut")
        os.replace(temp, path)
    except subprocess.TimeoutExpired as exc:
        raise OSError("Windows timed out creating the shortcut") from exc
    finally:
        temp.unlink(missing_ok=True)
