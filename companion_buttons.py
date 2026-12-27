"""Explicit restore and manual-file actions in catalog dialogs."""

import base64
from dataclasses import replace
import os
from pathlib import Path
import subprocess
from tkinter import ttk

from fetch_sources import companion_actions
from fetch_store import apply_published_settings, check_link
from shelf_i18n import tr
from shelf_message import error_detail, message
from shelf_theme import BUTTON_GAP


def install_and_restore(path, job, recipe_path, dest, restore_settings, *, restore_companions=True, app_folder=None):
    """Wait for Windows to finish installation before restoring this item's companions."""
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    # Supply paths as data so quotes and PowerShell metacharacters stay literal.
    env = {**os.environ, "RELEASESHELF_INSTALLER": str(path)}
    suffix = path.suffix.lower()
    if suffix in {".appx", ".msix", ".appxbundle", ".msixbundle"}:
        command = "Add-AppxPackage -Path $env:RELEASESHELF_INSTALLER"
    else:
        if suffix == ".msi":
            start = ('-FilePath "$env:SystemRoot/System32/msiexec.exe" '
                     """-ArgumentList ('/i "' + $env:RELEASESHELF_INSTALLER + '"')""")
        else:
            start = "-FilePath $env:RELEASESHELF_INSTALLER"
        command = f"$process = Start-Process {start} -Wait -PassThru\nexit $process.ExitCode"
    command = ("$ErrorActionPreference = 'Stop'\n"
               "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n" + command)
    result = subprocess.run([str(shell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
                            cwd=path.parent, env=env, capture_output=True, encoding="utf-8", errors="replace",
                            creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode not in (0, 1641, 3010):
        raise ValueError(result.stderr.strip() or message("{name} exited with code {code}.", name=path.name, code=result.returncode))
    if restore_settings and not job.companions.script:
        if not apply_published_settings(replace(job, apply_custom_settings=True), dest):
            raise ValueError(message("Could not locate the published settings destination for {name}.", name=path.name))
    if restore_companions and job.companions.script:
        open_companion(recipe_path.parent / "companions" / recipe_path.stem,
                       job.companions.script, "run", job.companions.admin, app_folder=app_folder or path.parent)
    return result.returncode


def open_companion(root, relative, action, admin=False, *, app_folder=None):
    root = Path(root).absolute()
    path = root / relative
    check_link(root.parent)
    check_link(root)
    for part in relative.parts:
        root = root / part
        check_link(root)
    if not path.is_file():
        raise FileNotFoundError(message("Missing companion file: {path}", path=path))
    if action == "folder":
        explorer = Path(os.environ["SystemRoot"]) / "explorer.exe"
        os.startfile(explorer, arguments=f'/select,"{path}"')
    elif action == "open":
        os.startfile(path)
    elif action == "edit":
        editor = Path(os.environ["SystemRoot"]) / "System32/notepad.exe"
        os.startfile(editor, arguments=subprocess.list2cmdline([str(path)]))
    elif action == "run":
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        # Pass the path as a quoted PowerShell literal, including apostrophes and dollar signs.
        literal = str(path).replace("'", "''")
        folder = str(app_folder or "").replace("'", "''")
        prompt = tr("Press Enter to close").replace("'", "''")
        command = ("$ErrorActionPreference = 'Stop'\n"
                   f"$env:RELEASESHELF_APP_FOLDER = '{folder}'\n"
                   f"try {{ & '{literal}' }} catch {{ Write-Host $_ -ForegroundColor Red }}\n"
                   f"[void](Read-Host '{prompt}')")
        encoded = base64.b64encode(command.encode("utf-16le")).decode("ascii")
        args = subprocess.list2cmdline(["-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass",
                                       "-EncodedCommand", encoded])
        os.startfile(shell, "runas" if admin else "open", args, str(path.parent))


def add_companion_buttons(parent, data, get_root, on_error, row, *, columnspan=2, open_instructions=True,
                          get_app_folder=None):
    actions = companion_actions(data)
    script, admin, manuals = actions.script, actions.admin, actions.manuals
    if not script and not manuals:
        return {}
    group = ttk.Frame(parent)
    group.grid(row=row, column=0, columnspan=columnspan, sticky="w", pady=(6, 0))

    def invoke(relative, action):
        try:
            folder = get_app_folder() if action == "run" and get_app_folder else None
            open_companion(get_root(), relative, action, admin, app_folder=folder)
        except (OSError, ValueError) as exc:
            on_error(tr(error_detail(exc)))

    icons = {}

    def add_button(row, label, icon, relative, action, *, gap=0):
        button = ttk.Button(row, text=label, compound="left", command=lambda: invoke(relative, action))
        button.pack(side="left", padx=(gap, 0), pady=2)
        icons[button] = icon

    if script:
        row = ttk.Frame(group)
        row.pack(anchor="w")
        add_button(row, tr("Run restore script"), "code_xml", script, "run")
        add_button(row, tr("Edit restore script"), "edit", script, "edit", gap=BUTTON_GAP)
        ttk.Label(group, text=str(script), style="Muted.TLabel").pack(anchor="w")
    for manual in manuals:
        row = ttk.Frame(group)
        row.pack(anchor="w")
        folder_label = tr("Show in folder")
        if open_instructions:
            label = tr("Open instructions")
            if len(manuals) > 1:
                label += f" ({manual.parent.name or manual.stem})"
            add_button(row, label, "info", manual, "open")
        elif len(manuals) > 1:
            folder_label += f" ({manual})"
        add_button(row, folder_label, "folder_open", manual, "folder", gap=BUTTON_GAP if open_instructions else 0)
    return icons
