"""Exercise the desktop buttons against an isolated catalog and cache."""

import ctypes
from ctypes import wintypes
import gc
import hashlib
import io
import json
import os
import shutil
import stat
from pathlib import Path
from queue import Queue
import subprocess
import sys
import tempfile
from string import Formatter
from threading import Event
from time import monotonic, sleep, time
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import patch
import zipfile

from fetch_store import Result, downgrade_result
from releaseshelf import (GITHUB_PAUSED, app_folder_preference_path, default_destination, destination_preference_path,
                          previous_versions_preference_path, read_destination, read_previous_versions)
from shelf_categories import MOVE, RENAME, CategoryDialog, change_category
from shelf_delete import DELETE, FOLDER, delete_item, deletion_plan
from shelf_checkboxes import header_image
from shelf_window import RESULT_STATUSES, SUMMARY_STATUSES, WORKING, ShelfWindow, deletion_dialog, main
from shelf_icons import set_button_icon
from shelf_i18n import LANGUAGES, catalog, tr
from shelf_options import read_language
from shelf_portable_install import install_portable_item
from shelf_theme import DARK, LIGHT, PALETTES, combobox, read_appearance
from shelf_update import LATEST_RELEASE, RelfUpdate, RelfUpdateRateLimited, read_cached_release
from shelf_version import __version__


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


def native_cloak_state(window):
    frame = wintypes.HWND(int(window.frame(), 0))
    state = wintypes.DWORD()
    result = ctypes.windll.dwmapi.DwmGetWindowAttribute(frame, 14, ctypes.byref(state),
                                                       ctypes.sizeof(state))  # DWMWA_CLOAKED
    if result:
        raise OSError(f"Could not read the Windows frame's cloak state ({result:#x})")
    return state.value


def download_fixture(url):
    response = io.BytesIO(b"fixture")
    response.headers = {"Content-Length": "7"}
    return response


def right_edge(widget):
    return widget.winfo_rootx() + widget.winfo_width()


def select_source(editor, source):
    picker = editor.source_picker
    picker.current(picker["values"].index(tr(source)))
    picker.event_generate("<<ComboboxSelected>>")


class GatedPage:
    def __init__(self):
        self.entered = Event()
        self.resume = Event()

    def __call__(self, *args, **kwargs):
        self.entered.set()
        if not self.resume.wait(15):
            raise TimeoutError("Publisher response was never released")
        return "1"


class GatedDownload(io.BytesIO):
    """Hold the second chunk until the UI has displayed the first one."""

    def __init__(self, *, content_length=True, fail=False):
        super().__init__(b"download")
        self.headers = {"Content-Length": "8"} if content_length else {}
        self.waiting = Event()
        self.resume = Event()
        self.fail = fail

    def read1(self, size=-1):
        if self.tell():
            self.waiting.set()
            if not self.resume.wait(15):
                raise TimeoutError("The download test did not release the response")
            if self.fail:
                raise OSError("Interrupted download")
        return super().read(4 if size < 0 else min(size, 4))


class DesktopTest(unittest.TestCase):
    def setUp(self):
        # Keep the user's shortcuts out of UI fixtures, including tests that mock installer processes.
        self.enterContext(patch("shelf_shortcuts.shortcut_roots", return_value=()))
        # Dispose of previous Tk interpreters on their owning thread before starting workers.
        gc.collect()
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"No Tk display: {exc}")
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        tmp = tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())
        self.addCleanup(tmp.cleanup)
        catalog = Path(tmp.name) / "catalog"
        catalog.mkdir()
        self.dest = Path(tmp.name) / "cache"
        for name in ("alpha", "beta"):
            (catalog / f"{name}.json").write_text(json.dumps({
                "id": name, "page": "https://publisher.example", "version_pattern": "(1)",
                "download": f"https://publisher.example/{name}.bin",
            }))
        self.appearance = Path(tmp.name) / "settings" / "appearance.txt"
        self.ui = ShelfWindow(self.root, catalog, self.dest, self.dest / "targets.json",
                              appearance_file=self.appearance)
        self.keys = self.ui.tree.get_children()

    def edit_selected(self, tab_name=None):
        self.ui.edit_button.invoke()
        editor = self.ui.editor
        if tab_name is not None:
            tabs = editor.tabs
            tabs.select(next(tab for tab in tabs.tabs() if tabs.tab(tab, "text") == tr(tab_name)))
        return editor

    def right_click_app(self, key, *, cancel_for=None, close_available=False):
        self.root.deiconify()
        self.root.update()
        tree = self.ui.tree
        x, y, width, height = tree.bbox(key, "Name")
        tree.event_generate("<Button-3>", x=x + width // 2, y=y + height // 2)
        self.root.update()
        menu = self.ui.app_menu
        self.assertTrue(menu.winfo_viewable())
        toggle = "Enable updates" if getattr(self.ui.jobs[key], "updates_disabled", False) else "Disable updates"
        labels = ("Get updates", "Verify files", toggle)
        if close_available:
            labels += ("Close",)
        labels += ("Install", "Open app folder", MOVE, "Edit item", DELETE, FOLDER)
        self.assertEqual([button.cget("text") for button in menu.panel.pack_slaves()
                          if isinstance(button, ttk.Button) and button.winfo_viewable()],
                         [tr("Cancel" if label == cancel_for else label) for label in labels])
        return menu

    def click(self, button):
        # An editor closed during this test may still have cyclic Tk widget references.
        gc.collect()
        button.invoke()
        self.wait_until_idle()

    def press_key(self, key, focused):
        self.root.focus_get().event_generate(f"<{key}>")
        self.root.update()
        self.assertIs(self.root.focus_get(), focused, key)

    def click_editor_tab(self, tabs, tab):
        index = tabs.index(tab)
        x = next(x for x in range(tabs.winfo_width()) if tabs.tk.call(tabs, "index", f"@{x},12") == index)
        tabs.event_generate("<Button-1>", x=x, y=12)
        self.root.update()

    def stage_pending_download_for(self, key):
        root = self.ui.jobs[key].cache_root(self.dest)
        saved = json.loads((root / "current.json").read_text())
        published = Path(saved.pop("published")["path"])
        cache = root / "releases" / saved["release"]
        cache.mkdir()
        (cache / saved["archive"]).write_bytes(published.read_bytes())
        (root / "pending.json").write_text(json.dumps(saved))
        return published

    def wait_until_idle(self):
        deadline = monotonic() + 5
        while self.ui.busy and monotonic() < deadline:
            self.root.update()
            sleep(.005)
        self.assertFalse(self.ui.busy)

    def wait_for(self, condition, *, timeout=5):
        deadline = monotonic() + timeout
        while not condition() and monotonic() < deadline:
            self.root.update()
            sleep(.005)
        self.assertTrue(condition())

    def test_right_click_opens_clicked_apps_published_folder(self):
        first, second = self.keys
        root = self.ui.jobs[second].cache_root(self.dest)
        root.mkdir(parents=True)
        folder = self.dest / "custom output"
        folder.mkdir()
        (root / "current.json").write_text(json.dumps({
            "version": "1", "release": "a" * 32, "sha256": {}, "published": {"path": str(folder / "app.exe")},
        }))
        self.ui.tree.selection_set(first)
        with patch("shelf_window.os.startfile", create=True) as launch:
            self.right_click_app(second).buttons["Open app folder"].invoke()
            launch.assert_called_once_with(folder, "opennewwindow")
            self.right_click_app(first).buttons["Open app folder"].invoke()
            launch.assert_called_once()
            self.assertIn("Get updates", self.ui.status.get())

    def test_right_click_opens_configured_app_folder_with_an_older_published_path(self):
        key = self.keys[0]
        job = self.ui.jobs[key]
        old_folder = job.cache_root(self.dest) / "current"
        old_folder.mkdir(parents=True)
        (old_folder.parent / "current.json").write_text(json.dumps({
            "version": "1", "release": "a" * 32, "sha256": {},
            "published": {"path": str(old_folder / "app.exe")},
        }))
        folder = self.dest.parent / "Software" / "App"
        folder.mkdir(parents=True)
        self.ui.targets.write_text(json.dumps({job.id: str(folder / "{filename}")}))
        with patch("shelf_window.os.startfile", create=True) as launch:
            self.right_click_app(key).buttons["Open app folder"].invoke()
            launch.assert_called_once_with(folder, "opennewwindow")

    @unittest.skipUnless(sys.platform == "win32", "Full-folder publication uses Windows tar")
    def test_install_fetches_and_runs_packaged_command(self):
        second = self.keys[1]
        recipe = Path(second)
        recipe.write_text(json.dumps({**json.loads(recipe.read_text()), "filename": "Setup.zip",
                                      "extract_folder": ".", "extract": ["Install.cmd"]}))
        self.ui.reload()
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("Install.cmd", "@exit /b 0")
            package.writestr("Setup.ps1", "exit 0")
            package.writestr("README.txt", "Installation guide")
        archive.seek(0)
        archive.headers = {"Content-Length": str(len(archive.getbuffer()))}
        with (patch("fetch_sources.read_page", return_value="1"),
              patch("fetch_sources.open_url", return_value=archive) as download,
              patch("shelf_window.os.startfile", create=True) as launch):
            self.click(self.right_click_app(second).buttons["Install"])
            self.assertEqual(self.ui.results[second].status, "Updated")
            folder = self.dest / "beta" / "current"
            self.assertTrue((folder / "Setup.ps1").is_file())
            launch.assert_called_once_with(folder / "Install.cmd", cwd=folder)
            self.right_click_app(second).buttons["Install"].invoke()
            self.assertEqual(launch.call_count, 2)
            launch.assert_called_with(folder / "Install.cmd", cwd=folder)
            download.assert_called_once()

    def test_app_folder_and_retention_options_save_preferences(self):
        with patch.dict(os.environ, LOCALAPPDATA=str(self.appearance.parent)):
            self.ui.open_options()
            options = self.ui.options
            library = self.dest.parent / "Software"
            library.mkdir()
            with patch("shelf_options.filedialog.askdirectory", return_value=str(library)):
                options.app_folder_browse.invoke()
            self.assertEqual(read_destination(app_folder_preference_path()), library)
            self.assertEqual(options.app_folder_hint.winfo_manager(), "grid")
            spinbox = options.previous_versions_entry
            self.assertIsInstance(spinbox, ttk.Spinbox)
            self.assertEqual(spinbox.get(), "1")
            self.assertEqual(read_previous_versions(previous_versions_preference_path()), 1)
            self.root.deiconify()
            self.root.update()
            x = spinbox.winfo_width() - 20
            center = spinbox.winfo_height() // 2
            for y, arrow, value in ((center - 4, "uparrow", "2"), (center + 4, "downarrow", "1")):
                self.assertTrue(spinbox.identify(x, y).endswith(arrow))
                self.assertEqual(sum(spinbox.identify(col, y).endswith(arrow)
                                     for col in range(spinbox.winfo_width())), 23)
                self.assertEqual(sum(spinbox.identify(x, row).endswith(arrow)
                                     for row in range(spinbox.winfo_height())), 9)
                spinbox.event_generate("<ButtonPress-1>", x=x, y=y)
                spinbox.event_generate("<ButtonRelease-1>", x=x, y=y)
                self.assertEqual(spinbox.get(), value)
            for event, value in (("<<Increment>>", "2"), ("<<Decrement>>", "1"),
                                 ("<<Decrement>>", "0"), ("<<Decrement>>", "0")):
                spinbox.event_generate(event)
                self.assertEqual(spinbox.get(), value)
            options.save_previous_versions_button.invoke()
            self.assertEqual(read_previous_versions(previous_versions_preference_path()), 0)
            self.assertEqual(self.ui.previous_versions, 0)
            options.destroy()
            self.ui.open_options()
            self.assertEqual(self.ui.options.selected_app_folder, library)
            self.assertEqual(self.ui.options.previous_versions_entry.get(), "0")
            self.ui.options.destroy()
            self.ui.app_root = library
            key = self.keys[0]
            folder = library / "Uncategorized" / self.ui.jobs[key].id
            folder.mkdir(parents=True)
            with patch("shelf_window.os.startfile", create=True) as launch:
                self.right_click_app(key).buttons["Open app folder"].invoke()
                launch.assert_called_once_with(folder, "opennewwindow")

    def test_install_opens_clicked_published_package(self):
        first, second = self.keys
        root = self.ui.jobs[second].cache_root(self.dest)
        root.mkdir(parents=True)
        package = self.dest / "Setup package.MSI"
        package.touch()
        (root / "current.json").write_text(json.dumps({
            "version": "1", "release": "a" * 32, "sha256": {}, "published": {"path": str(package)},
        }))
        self.ui.tree.selection_set(first)
        with (patch("shelf_window.os.startfile", create=True) as launch,
              patch("shelf_window.STATUS_NOTICE_MS", 0)):
            self.right_click_app(second).buttons["Install"].invoke()
            launch.assert_called_once_with(package, cwd=package.parent)
            self.assertEqual(self.ui.status.get(), f"Started {package.name}")
            self.root.update()
            self.assertEqual(self.ui.status.get(), "")

            self.ui.open_installer(second)
            launch.side_effect = OSError("Launch failed")
            self.ui.open_installer(second)
            self.root.update()
            self.assertEqual(self.ui.status.get(), "Launch failed")

            self.assertTrue(self.right_click_app(first).buttons["Install"].instate(["disabled"]))
            self.ui.app_menu.dismiss()
            package.unlink()
            self.assertTrue(self.right_click_app(second).buttons["Install"].instate(["!disabled"]))

    def test_working_zip_opens_the_published_launcher_without_installing_a_second_copy(self):
        key = self.keys[1]
        recipe = Path(key)
        recipe.write_text(json.dumps({**json.loads(recipe.read_text()), "filename": "Tool.zip",
                                      "working_files": ["Tool.exe", "bin/helper.dll"]}))
        self.ui.reload()
        job = self.ui.jobs[key]
        root = job.cache_root(self.dest)
        live = root / "current"
        live.mkdir(parents=True)
        package = live / "Tool.zip"
        launcher = live / "Tool.exe"
        package.touch()
        launcher.touch()
        (root / "current.json").write_text(json.dumps({
            "version": "1", "release": "a" * 32, "sha256": {}, "recipe": job.fingerprint(),
            "published": {"path": str(package), "stats": {"files/Tool.exe": [0, 0]}},
        }))
        with (patch("shelf_window.os.startfile", create=True) as launch,
              patch("shelf_window.installed_launcher", side_effect=AssertionError),
              patch.object(self.ui, "install_portable_app") as install):
            self.assertEqual(self.ui.app_folder(job), live)
            self.ui.open_installer(key)
            launch.assert_called_once_with(launcher, cwd=live)
            install.assert_not_called()

    def test_automatic_shortcut_opens_detected_launcher_in_the_app_folder(self):
        key = self.keys[0]
        job = self.ui.jobs[key]
        root = job.cache_root(self.dest)
        live = root / "current"
        launcher = live / "bin/Tool.exe"
        launcher.parent.mkdir(parents=True)
        launcher.touch()
        for archive in ("Tool.zip", "Tool.7z", "Tool.rar"):
            (root / "current.json").write_text(json.dumps({
                "version": "1", "release": "b" * 32, "recipe": job.fingerprint(),
                "sha256": {"files/bin/Tool.exe": "digest"}, "shortcut_targets": ["bin/Tool.exe"],
                "published": {"path": str(live / archive), "stats": {"files/bin/Tool.exe": [0, 0]}},
            }))
            with (self.subTest(archive=archive), patch("shelf_window.os.startfile", create=True) as launch,
                  patch("shelf_window.installed_launcher", side_effect=AssertionError),
                  patch("shelf_window.app_is_running", return_value=True)):
                self.assertEqual(self.ui.app_folder(job), live)
                self.assertEqual(self.ui.running_app_path(job), launcher)
                self.ui.open_installer(key)
                launch.assert_called_once_with(launcher, cwd=launcher.parent)

    def test_install_fetches_clicked_item_then_reuses_verified_cache(self):
        first, second = self.keys
        recipe = Path(second)
        recipe.write_text(json.dumps({**json.loads(recipe.read_text()), "filename": "Setup.MSI"}))
        self.ui.reload()
        package = self.dest / "beta" / "current" / "Setup.MSI"
        response = GatedDownload()
        with (
            patch("fetch_sources.read_page", return_value="1") as check,
            patch("fetch_sources.open_url", return_value=response) as download,
            patch("shelf_window.os.startfile", create=True) as launch,
        ):
            self.right_click_app(second).buttons["Install"].invoke()
            try:
                self.wait_for(response.waiting.is_set)
                self.ui.tree.selection_set(first)
                launch.assert_not_called()
            finally:
                response.resume.set()
                self.wait_until_idle()
            self.assertEqual(package.read_bytes(), b"download")
            launch.assert_called_once_with(package, cwd=package.parent)
            self.stage_pending_download_for(second).unlink()
            self.click(self.right_click_app(second).buttons["Install"])
            self.assertEqual(self.ui.results[second].status, "Cached")
            self.assertEqual(launch.call_count, 2)
            download.assert_called_once()
            check.reset_mock()
            self.right_click_app(second).buttons["Install"].invoke()
            self.assertEqual(launch.call_count, 3)
            check.assert_not_called()

    def test_winget_package_downloads_and_installs_the_verified_local_file(self):
        self.ui.add_button.invoke()
        editor = self.ui.editor
        editor.fields["id"].set("sample")
        select_source(editor, "WinGet package")
        editor.fields["winget"].set(" Example.SampleTool ")
        editor.save()
        path = self.ui.catalog / "sample.json"
        key = str(path)
        self.assertEqual(json.loads(path.read_text()), {"id": "sample", "winget": "Example.SampleTool"})
        self.assertTrue(self.ui.can_install(self.ui.jobs[key]))

        url = "https://publisher.example/Setup.exe"
        with (patch("fetch_sources.winget_installer", return_value=("2.0", url, "0" * 64)) as lookup,
              patch("fetch_sources.open_url", side_effect=download_fixture) as download,
              patch("shelf_window.os.startfile", create=True) as launch):
            self.click(self.right_click_app(key).buttons["Install"])
            self.assertIn("SHA-256 mismatch", self.ui.results[key].detail)
            launch.assert_not_called()

            lookup.return_value = ("2.0", url, hashlib.sha256(b"fixture").hexdigest())
            self.click(self.right_click_app(key).buttons["Get updates"])
            package = self.dest / "sample" / "current" / "Setup.exe"
            self.assertEqual(package.read_bytes(), b"fixture")
            launch.assert_not_called()
            self.click(self.right_click_app(key).buttons["Install"])
            launch.assert_called_once_with(package, cwd=package.parent)
            self.assertEqual(download.call_count, 2)

        editor = self.edit_selected("Source")
        self.assertEqual(editor.selected_source(), "WinGet package")
        self.assertEqual(editor.fields["winget"].get(), "Example.SampleTool")
        select_source(editor, "Direct download")
        editor.fields["direct_download"].set(url)
        editor.save()
        self.assertEqual(json.loads(path.read_text()), {"id": "sample", "direct_download": url})

    def test_failed_or_canceled_install_does_not_launch(self):
        key = self.keys[0]
        recipe = Path(key)
        recipe.write_text(json.dumps({**json.loads(recipe.read_text()), "filename": "Setup.exe"}))
        self.ui.reload()
        with patch("shelf_window.os.startfile", create=True) as launch:
            with patch("fetch_sources.read_page", side_effect=OSError("Publisher unavailable")):
                self.click(self.right_click_app(key).buttons["Install"])
                self.assertIn("Publisher unavailable", self.ui.status.get())
            response = GatedDownload()
            with patch("fetch_sources.read_page", return_value="1"), patch("fetch_sources.open_url", return_value=response):
                self.right_click_app(key).buttons["Install"].invoke()
                try:
                    self.wait_for(response.waiting.is_set)
                    self.right_click_app(key, cancel_for="Install").buttons["Install"].invoke()
                finally:
                    response.resume.set()
                    self.wait_until_idle()
            launch.assert_not_called()

    def test_install_local_file(self):
        path = self.ui.catalog / "local.json"
        for name, enabled in (("setup.exe", True), ("download.iso", False)):
            package = self.ui.catalog / name
            package.touch()
            path.write_text(json.dumps({"id": "local", "local_path": name}))
            self.ui.reload()
            self.ui.select_view("local")
            button = self.right_click_app(str(path)).buttons["Install"]
            self.assertTrue(button.instate(["!disabled" if enabled else "disabled"]))
            if enabled:
                with patch("shelf_window.os.startfile", side_effect=OSError("Launch failed"), create=True) as launch:
                    button.invoke()
                    launch.assert_called_once_with(package, cwd=package.parent)
                    self.assertIn("Launch failed", self.ui.status.get())
            self.ui.app_menu.dismiss()

    @unittest.skipUnless(sys.platform == "win32", "Uses Windows tar and the Start menu shell")
    def test_install_portable_archive_uses_programs_and_creates_shortcut(self):
        key = self.keys[1]
        recipe = Path(key)
        recipe.write_text(json.dumps({**json.loads(recipe.read_text()), "name": "Portable Tool", "filename": "tool.zip"}))
        self.ui.reload()
        local = self.dest.parent / "LocalAppData"
        folder = local / "Programs" / "Portable Tool"
        link = self.dest.parent / "Start Menu" / "Portable Tool.lnk"
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as package:
            package.writestr("tool/Portable.exe", "fixture")
            package.writestr("tool/bin/Helper.exe", "helper")
            package.writestr("tool/redist/Setup.exe", "dependency")
            package.writestr("tool/data/book.txt", "data")
        payload.seek(0)
        payload.headers = {"Content-Length": str(len(payload.getbuffer()))}
        show_picker = self.ui.choose_portable_launcher

        def choose_launcher(choices):
            def select():
                picker = next(widget for widget in descendants(self.root) if isinstance(widget, ttk.Combobox))
                picker.set("tool/Portable.exe")
                picker.event_generate("<<ComboboxSelected>>")
                dialog = picker.winfo_toplevel()
                button = next(widget for widget in descendants(dialog)
                              if isinstance(widget, ttk.Button) and widget.cget("text") == "Install")
                button.invoke()

            self.root.after(50, select)
            return show_picker(choices)

        with (patch.dict(os.environ, LOCALAPPDATA=str(local)),
              patch("fetch_sources.read_page", return_value="1"),
              patch("fetch_sources.open_url", return_value=payload) as download,
              patch("shelf_portable_install.shortcut_path", return_value=link),
              patch.object(self.ui, "choose_portable_launcher", side_effect=choose_launcher) as choose,
              patch("shelf_window.os.startfile", create=True) as launch):
            button = self.right_click_app(key).buttons["Install"]
            self.assertTrue(button.instate(["!disabled"]))
            self.click(button)
            self.assertEqual(self.ui.status.get(), "Installed Portable Tool.")
            self.assertEqual((folder / "tool/data/book.txt").read_text(), "data")
            installed = folder / "tool/Portable.exe"
            self.assertEqual(installed.read_text(), "fixture")
            self.assertTrue(link.is_file())
            native = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            script = "(New-Object -ComObject WScript.Shell).CreateShortcut($env:RELF_TEST_LINK).TargetPath"
            target = subprocess.check_output([str(native), "-NoProfile", "-NonInteractive", "-Command", script],
                                             env={**os.environ, "RELF_TEST_LINK": str(link)}, text=True,
                                             creationflags=subprocess.CREATE_NO_WINDOW).strip()
            self.assertEqual(Path(target), installed)
            self.assertEqual(self.ui.app_folder(self.ui.jobs[key]), folder)
            (folder / "notes.txt").write_text("personal data")
            self.click(self.right_click_app(key).buttons["Install"])
            self.assertEqual(self.ui.status.get(), "Installed Portable Tool.")
            self.assertEqual((folder / "notes.txt").read_text(), "personal data")
            original_link = link.read_bytes()
            with patch("shelf_portable_install.write_shortcut", side_effect=OSError("Shortcut write failed")):
                self.click(self.right_click_app(key).buttons["Install"])
            self.assertIn("Shortcut write failed", self.ui.status.get())
            self.assertEqual((folder / "notes.txt").read_text(), "personal data")
            self.assertTrue(installed.is_file())
            self.assertEqual(link.read_bytes(), original_link)
            choose.assert_called_once_with(("tool/Portable.exe", "tool/bin/Helper.exe"))
            download.assert_called_once()
            launch.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Uses Windows tar")
    def test_install_archive_runs_setup_temporarily_instead_of_installing_a_helper(self):
        key = self.keys[1]
        recipe = Path(key)
        recipe.write_text(json.dumps({**json.loads(recipe.read_text()), "filename": "tool.zip",
                                      "restore_script": "restore.ps1", "restore_after_install": False}))
        self.ui.reload()
        local = self.dest.parent / "LocalAppData"
        archive = self.dest.parent / "Library" / "tool.zip"
        self.dest.mkdir()
        self.ui.targets.write_text(json.dumps({"beta": str(archive)}))
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as package:
            package.writestr("Release/ToolInstaller.exe", "setup")
            package.writestr("Release/bin/7z.exe", "helper")
            package.writestr("Release/bin/Files.7z", "payload")
        payload.seek(0)
        payload.headers = {"Content-Length": str(len(payload.getbuffer()))}
        started = []

        def run(*args, cwd, env, **kwargs):
            installer = Path(env["RELEASESHELF_INSTALLER"])
            self.assertEqual(installer, cwd / "ToolInstaller.exe")
            self.assertEqual(installer.read_text(), "setup")
            self.assertEqual((cwd / "bin/Files.7z").read_text(), "payload")
            self.assertFalse(cwd.is_relative_to(archive.parent))
            started.append(installer)
            return subprocess.CompletedProcess(args, 0)

        with (patch.dict(os.environ, LOCALAPPDATA=str(local)),
              patch("fetch_sources.read_page", return_value="1"),
              patch("fetch_sources.open_url", return_value=payload) as download,
              patch("companion_buttons.subprocess.run", side_effect=run),
              patch("companion_buttons.open_companion") as restore,
              patch("shelf_portable_install.write_shortcut") as shortcut,
              patch.object(self.ui, "choose_portable_launcher", return_value=None) as choose):
            for count in (1, 2):
                self.click(self.right_click_app(key).buttons["Install"])
                self.assertEqual(len(started), count, self.ui.status.get())
                self.assertFalse(started[-1].parent.exists())
                self.assertEqual(list(archive.parent.iterdir()), [archive])
                self.assertFalse((local / "Programs" / "beta").exists())
            self.assertIsNone(install_portable_item(self.ui.jobs[key], archive, self.dest, self.fail))
            self.assertFalse(list(local.glob(".relf-install-*")))
            archive.write_bytes(b"changed")
            self.click(self.right_click_app(key).buttons["Install"])
            self.assertIn("SHA-256 mismatch", self.ui.status.get())
            self.assertEqual(len(started), 2)
            download.assert_called_once()
            restore.assert_not_called()
            shortcut.assert_not_called()
            choose.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Uses Windows tar")
    def test_archive_installer_choice_cancel_failure_and_cleanup(self):
        recipe = self.ui.catalog / "local.json"
        archive = self.ui.catalog / "setup.zip"
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("Setup-x64.exe", "setup")
            package.writestr("Tool.msi", "msi")
            package.writestr("Uninstaller.exe", "uninstall")
        recipe.write_text(json.dumps({"id": "local", "local_path": archive.name, "restore_script": "tools.ps1"}))
        self.ui.reload()
        self.ui.select_view("local")
        with (patch.dict(os.environ, LOCALAPPDATA=str(self.dest.parent / "LocalAppData")),
              patch.object(self.ui, "choose_portable_launcher", side_effect=[None, "Tool.msi", "Setup-x64.exe"]) as choose,
              patch("companion_buttons.subprocess.run") as run,
              patch("companion_buttons.open_companion") as restore):
            self.click(self.right_click_app(str(recipe)).buttons["Install"])
            choose.assert_called_once_with(("Setup-x64.exe", "Tool.msi"))
            run.assert_not_called()
            self.assertEqual(self.ui.status.get(), "Canceled")
            run.return_value = subprocess.CompletedProcess([], 1602, stderr="")
            self.click(self.right_click_app(str(recipe)).buttons["Install"])
            self.assertIn("1602", self.ui.status.get())
            self.assertIn("msiexec.exe", run.call_args.args[0][-1])
            self.assertFalse(run.call_args.kwargs["cwd"].exists())
            restore.assert_not_called()
            run.return_value = subprocess.CompletedProcess([], 0)
            self.click(self.right_click_app(str(recipe)).buttons["Install"])
            self.assertEqual(restore.call_args.kwargs["app_folder"], archive.parent)
            self.assertFalse(run.call_args.kwargs["cwd"].exists())

    def test_close_shows_status_and_leaves_install_as_a_separate_action(self):
        key = self.keys[1]
        recipe = self.ui.jobs[key]
        cache = recipe.cache_root(self.dest)
        cache.mkdir(parents=True)
        package = cache / "Portable.exe"
        package.touch()
        (cache / "current.json").write_text(json.dumps({
            "version": "1", "release": "a" * 32, "sha256": {}, "published": {"path": str(package)},
        }))
        closing, exited = Event(), Event()

        def wait_for_exit(_path, *, force):
            closing.set()
            return exited.wait(5)

        with (patch("shelf_window.app_is_running", side_effect=lambda _: not exited.is_set()) as running,
              patch("shelf_window.close_running_app", side_effect=wait_for_exit) as close,
              patch("shelf_window.confirm_force_close") as confirm,
              patch("shelf_window.os.startfile", create=True) as launch):
            menu = self.right_click_app(key, close_available=True)
            self.assertTrue(menu.buttons["Install"].instate(["disabled"]))
            menu.buttons["Close"].invoke()
            try:
                self.wait_for(closing.is_set)
                self.assertIn("Closing ", self.ui.status.get())
                menu = self.right_click_app(key)
                self.assertTrue(menu.buttons["Install"].instate(["disabled"]))
                menu.dismiss()
                running.assert_called_once_with(package)
                close.assert_called_once_with(package, force=False)
                launch.assert_not_called()
                confirm.assert_not_called()
            finally:
                exited.set()
                self.wait_until_idle()
            confirm.assert_not_called()
            launch.assert_not_called()
            self.assertIn("Closed ", self.ui.status.get())
            menu = self.right_click_app(key)
            menu.buttons["Install"].invoke()
            launch.assert_called_once_with(package, cwd=package.parent)

    def test_close_uses_configured_exe_and_stops_if_it_stays_open(self):
        path = self.ui.catalog / "local.json"
        package = self.ui.catalog / "setup.msi"
        package.touch()
        path.write_text(json.dumps({"id": "local", "local_path": package.name}))
        self.ui.reload()
        self.ui.select_view("local")
        self.ui.open_editor(path)
        app = self.ui.catalog / "Installed app.exe"
        self.ui.editor.fields["running_exe"].set(str(app))
        self.ui.editor.save_button.invoke()
        self.assertEqual(self.ui.jobs[str(path)].running_exe, app)
        with (patch("shelf_window.app_is_running", return_value=True) as running,
              patch("shelf_window.close_running_app", return_value=False) as close,
              patch("shelf_window.confirm_force_close", return_value=False),
              patch("shelf_window.os.startfile", create=True) as launch):
            self.click(self.right_click_app(str(path), close_available=True).buttons["Close"])
            running.assert_called_once_with(app)
            close.assert_called_once_with(app, force=False)
            launch.assert_not_called()
            self.assertIn("is still running", self.ui.status.get())
            running.return_value = False
            self.right_click_app(str(path)).buttons["Install"].invoke()
            launch.assert_called_once_with(package, cwd=package.parent)

    @unittest.skipUnless(os.name == "nt", "Windows sharing semantics")
    def test_close_leaves_pending_portable_update_for_install(self):
        key = self.keys[0]
        live = self.dest.parent / "Portable.exe"
        live.write_bytes(b"old")
        self.dest.mkdir()
        self.ui.targets.write_text(json.dumps({"alpha": str(live)}))
        with live.open("rb") as running_file:
            with (patch("fetch_sources.read_page", return_value="1"),
                  patch("fetch_sources.open_url", side_effect=download_fixture)):
                self.ui.start("fetch", key=key)
                self.wait_until_idle()
            self.assertEqual(self.ui.results[key].locked_path, live)
            with (patch("shelf_window.app_is_running", side_effect=lambda _: not running_file.closed),
                  patch("shelf_window.close_running_app", side_effect=lambda _, **kw: running_file.close() or True),
                  patch("fetch_sources.read_page") as publisher,
                  patch("shelf_window.os.startfile", create=True) as launch):
                launch.side_effect = lambda *args, **kwargs: self.assertEqual(live.read_bytes(), b"fixture")
                self.click(self.right_click_app(key, close_available=True).buttons["Close"])
                self.assertEqual(live.read_bytes(), b"old")
                self.assertTrue(self.ui.results[key].manual_install)
                launch.assert_not_called()
                self.click(self.right_click_app(key).buttons["Install"])
                launch.assert_called_once_with(live, cwd=live.parent)
                publisher.assert_not_called()

    def test_close_timeout_prompts_and_keeps_staged_app_for_manual_install(self):
        key = self.keys[0]
        app = self.dest.parent / "Installed app.exe"
        app.touch()
        self.dest.mkdir()
        self.ui.targets.write_text(json.dumps({"alpha": str(app)}))
        self.ui.reload()
        running = True

        def is_running(path):
            return path == app and running

        def close_app(path, *, force):
            nonlocal running
            self.assertEqual(path, app)
            if force:
                running = False
            return not running

        responses = iter(("Ні", "Так"))

        def respond(dialog):
            buttons = {widget.cget("text"): widget for widget in descendants(dialog)
                       if isinstance(widget, ttk.Button)}
            self.assertEqual(set(buttons), {"Так", "Ні"})
            self.assertEqual(dialog.title(), "Закрити")
            self.assertIs(dialog.grab_current(), dialog)
            self.assertIs(dialog.focus_lastfor(), buttons["Ні"])
            palette = PALETTES["Orchid"][self.ui.mode.get()]
            self.assertEqual(dialog.cget("background"), palette.canvas)
            self.assertEqual(self.ui.style.lookup("TFrame", "background"), palette.canvas)
            self.assertEqual(self.ui.style.lookup(buttons["Так"].cget("style"), "background"), palette.accent)
            buttons[next(responses)].invoke()

        with (patch("fetch_sources.read_page", return_value="1") as publisher,
              patch("fetch_sources.open_url", side_effect=download_fixture) as download,
              patch("fetch_store.request_app_close", return_value=True) as request_close,
              patch("fetch_store.app_is_running", side_effect=is_running),
              patch("shelf_window.app_is_running", side_effect=is_running),
              patch("shelf_window.close_running_app", side_effect=close_app),
              patch.object(self.root, "wait_window", side_effect=respond) as confirm,
              patch("shelf_window.os.startfile", create=True) as launch):
            self.click(self.right_click_app(key, close_available=True).buttons["Get updates"])
            self.assertEqual(self.ui.displayed_status(key), "Waiting for the app to close")

            self.ui.change_language("uk")
            self.ui.palette_name.set("Orchid")
            self.ui.mode.set("Dark")
            self.ui.refresh_theme()
            self.click(self.right_click_app(key, close_available=True).buttons["Close"])
            confirm.assert_called_once()
            self.assertTrue(running)
            launch.assert_not_called()
            self.assertEqual(self.ui.results[key].status, "Pending")

            self.ui.mode.set("Light")
            self.ui.refresh_theme()
            self.click(self.right_click_app(key, close_available=True).buttons["Close"])
            self.assertEqual(confirm.call_count, 2)
            self.assertFalse(running)
            self.assertEqual(app.read_bytes(), b"")
            self.ui.reload()
            self.assertTrue(self.ui.results[key].manual_install)
            if self.ui.publication_timer is not None:
                self.root.after_cancel(self.ui.publication_timer)
            self.ui.check_pending_updates()
            self.assertIsNone(self.ui.publication_timer)
            launch.assert_not_called()

            self.click(self.right_click_app(key).buttons["Install"])
            self.assertEqual(app.read_bytes(), b"fixture")
            launch.assert_called_once_with(app, cwd=app.parent)
            request_close.assert_called_once_with(app)
            publisher.assert_called_once()
            download.assert_called_once()
        self.assertFalse((self.dest / "alpha" / "pending.json").exists())

    def test_close_running_apps_confirms_once_then_prompts_for_each_remaining_app(self):
        alpha, beta, tray, stopped = (self.dest.parent / f"{name}.exe"
                                     for name in ("alpha", "beta", "tray", "stopped"))
        for key, path in zip(self.keys, (alpha, beta)):
            recipe = Path(key)
            data = json.loads(recipe.read_text())
            recipe.write_text(json.dumps({**data, "running_exe": str(path)}))
        for path in (tray, stopped):
            path.touch()
            (self.ui.catalog / f"{path.stem}.json").write_text(json.dumps({
                "id": path.stem, "local_path": str(path),
            }))
        self.ui.reload()
        self.ui.search.set("alpha")
        self.root.deiconify()
        self.root.update()
        running = {alpha, beta, tray}
        responses = iter(("No", "Yes", "No", "Yes"))
        button = self.ui.more_menu.buttons["Close running apps"]

        def close_app(path, *, force):
            if path == alpha or force:
                running.remove(path)
                return True
            return False

        def respond(dialog):
            widgets = list(descendants(dialog))
            buttons = {widget.cget("text"): widget for widget in widgets if isinstance(widget, ttk.Button)}
            self.assertIs(dialog.grab_current(), dialog)
            self.assertIs(dialog.focus_lastfor(), buttons["No"])
            answer = next(responses)
            if dialog.title() == "Close running apps":
                names = next(widget for widget in widgets if isinstance(widget, tk.Text))
                self.assertEqual(names.get("1.0", "end-1c"), "alpha\nbeta\ntray")
                close.assert_not_called()
            else:
                app = beta if answer == "No" else tray
                self.assertIn(f"{app.stem} is still running. Force it to close?",
                              next(widget.cget("text") for widget in widgets if isinstance(widget, ttk.Label)))
                self.assertCountEqual([call.args[0] for call in close.call_args_list], [alpha, beta, tray])
            buttons[answer].invoke()

        with (patch("shelf_window.app_is_running", side_effect=running.__contains__),
              patch("shelf_window.close_running_app", side_effect=close_app) as close,
              patch.object(self.root, "wait_window", side_effect=respond) as prompt):
            self.click(button)
            self.assertEqual(self.ui.status.get(), "Canceled")
            close.assert_not_called()

            self.click(button)
            self.assertEqual(prompt.call_count, 4)
            self.assertEqual(running, {beta})
            self.assertEqual([call.args[0] for call in close.call_args_list if call.kwargs["force"]], [tray])
            self.assertEqual(self.ui.status.get(), "Closed 2 of 3 apps.  ·  Still running (beta).")

            running.clear()
            self.click(button)
            self.assertEqual(prompt.call_count, 4)
            self.assertEqual(self.ui.status.get(), "No apps in the app list are running.")

    def test_close_keeps_legacy_separate_installer_ready_for_install(self):
        key = self.keys[0]
        app = self.dest.parent / "Installed app.exe"
        recipe = Path(key)
        data = json.loads(recipe.read_text())
        data.update(download="https://publisher.example/setup.exe", running_exe=str(app))
        recipe.write_text(json.dumps(data))
        self.ui.reload()
        with (patch("fetch_sources.read_page", return_value="1"),
              patch("fetch_sources.open_url", side_effect=download_fixture),
              patch("shelf_window.app_is_running", return_value=True) as running,
              patch("shelf_window.close_running_app", return_value=True) as close,
              patch("shelf_window.os.startfile", create=True) as launch):
            self.click(self.right_click_app(key, close_available=True).buttons["Get updates"])
            root = self.ui.jobs[key].cache_root(self.dest)
            package = self.stage_pending_download_for(key)
            pending = root / "pending.json"
            saved = json.loads(pending.read_text())
            saved["app_update"] = {"app": str(app), "package": str(package)}
            pending.write_text(json.dumps(saved))
            self.ui.reload()

            self.click(self.right_click_app(key, close_available=True).buttons["Close"])
            close.assert_called_once_with(app, force=False)
            launch.assert_not_called()
            self.assertTrue(json.loads(pending.read_text())["manual_install"])

            running.return_value = False
            self.click(self.right_click_app(key).buttons["Install"])
            launch.assert_called_once_with(package, cwd=package.parent)
            self.assertFalse(pending.exists())

    @unittest.skipUnless(sys.platform == "win32", "Windows installation")
    def test_local_post_install_restore_and_saved_opt_out(self):
        path = self.ui.catalog / "local.json"
        package = self.ui.catalog / "setup.msi"
        package.touch()
        path.write_text(json.dumps({"id": "local", "local_path": "setup.msi", "restore_script": "profile.ps1",
                                    "restore_as_admin": True}))
        self.ui.reload()
        self.ui.select_view("local")
        with (patch("companion_buttons.subprocess.run") as run,
              patch("companion_buttons.open_companion") as restore,
              patch("shelf_window.os.startfile", create=True) as launch):
            run.return_value.returncode = 1602
            run.return_value.stderr = ""
            self.right_click_app(str(path)).buttons["Install"].invoke()
            self.wait_for(lambda: not self.ui.installing)
            self.assertIn("1602", self.ui.status.get())
            restore.assert_not_called()
            run.return_value.returncode = 3010
            self.right_click_app(str(path)).buttons["Install"].invoke()
            self.wait_for(lambda: not self.ui.installing)
            restore.assert_called_once_with(path.parent / "companions" / path.stem, Path("profile.ps1"), "run", True,
                                            app_folder=package.parent)
            self.ui.open_editor(path)
            editor = self.ui.editor
            checkbox = next(w for w in descendants(editor) if isinstance(w, ttk.Checkbutton)
                            and w.cget("text") == "Run restore script after installation")
            self.assertTrue(checkbox.instate(["selected"]))
            checkbox.invoke()
            editor.save_button.invoke()
            self.ui.open_editor(path)
            self.assertFalse(self.ui.editor.restore_after_install.get())
            self.ui.editor.destroy()
            self.right_click_app(str(path)).buttons["Install"].invoke()
            launch.assert_called_once_with(package, cwd=package.parent)
            self.assertEqual(run.call_count, 2)

    @unittest.skipUnless(sys.platform == "win32", "Windows installation")
    def test_fetched_install_restores_portable_config_without_a_script(self):
        path = Path(self.keys[1])
        path.write_text(json.dumps({**json.loads(path.read_text()), "filename": "Setup.exe"}))
        seeds = self.ui.catalog / "companions" / path.stem
        seeds.mkdir(parents=True)
        (seeds / "tool.ini").write_text("saved")
        self.ui.reload()
        live = self.dest / "beta" / "current" / "tool.ini"
        def finish_installer(*args, **kwargs):
            self.assertFalse(live.exists())
            live.write_text("defaults")
            return subprocess.CompletedProcess(args, 0)
        with (patch("fetch_sources.read_page", return_value="1"),
              patch("fetch_sources.open_url", side_effect=download_fixture),
              patch("companion_buttons.subprocess.run", side_effect=finish_installer) as run):
            self.right_click_app(str(path)).buttons["Install"].invoke()
            self.wait_for(lambda: not self.ui.busy and not self.ui.installing)
            self.assertEqual(live.read_text(), "saved", self.ui.status.get())
            run.assert_called_once()

    def test_disable_and_enable_from_sidebar(self):
        ui = self.ui
        first, second = self.keys
        ui.results[first] = Result("Update available")
        self.right_click_app(first).buttons["Disable updates"].invoke()
        self.assertEqual(ui.view_counts["updates"].get(), "0")
        self.assertEqual(ui.nav_buttons["disabled"].winfo_manager(), "grid")
        ui.nav_buttons["disabled"].invoke()
        self.assertEqual(ui.tree.get_children(), (first,))
        self.assertEqual(ui.view_counts["disabled"].get(), "1")
        ui.search.set("beta")
        self.assertFalse(ui.tree.get_children())
        self.assertEqual(ui.nav_buttons["disabled"].winfo_manager(), "grid")
        ui.search.set("")
        ui.reload()
        self.assertEqual(ui.tree.get_children(), (first,))
        self.assertEqual(ui.tree.set(first, "Status"), "Disabled")
        self.assertTrue(ui.all_buttons["fetch_selected"].instate(["disabled"]))
        ui.start("fetch", key=first)
        self.assertFalse(ui.busy)
        ui.open_editor(Path(first))
        self.assertTrue(ui.editor.buttons["fetch"].instate(["disabled"]))
        self.assertTrue(ui.editor.buttons["verify"].instate(["!disabled"]))
        ui.editor.destroy()
        with patch("shelf_window.prepare_fetch", return_value=Result("Latest")) as prepare:
            self.click(ui.all_buttons["fetch"])
            self.assertEqual([call.args[0] for call in prepare.call_args_list], [ui.jobs[second]])
        menu = self.right_click_app(first)
        self.assertTrue(menu.buttons["Get updates"].instate(["disabled"]))
        self.assertTrue(menu.buttons["Verify files"].instate(["!disabled"]))
        menu.buttons["Disable updates"].invoke()
        self.assertFalse(ui.nav_buttons["disabled"].winfo_manager())
        self.assertEqual(ui.view.get(), "all")
        self.assertEqual(ui.tree.get_children(), self.keys)
        ui.reload()
        self.assertFalse(ui.jobs[first].updates_disabled)

    def test_local_view_includes_missing_paths(self):
        self.assertFalse(self.ui.nav_buttons["local"].winfo_manager())
        path = self.ui.catalog / "local.json"
        path.write_text(json.dumps({"id": "local", "local_path": "missing"}))
        self.ui.reload()
        self.assertEqual(self.ui.tree.get_children(), self.keys)
        self.assertEqual(self.ui.view_counts["all"].get(), "2")
        self.assertEqual(self.ui.page_title.get(), "Tracked")
        nav = self.ui.nav_buttons
        self.assertEqual(int(nav["local"].grid_info()["row"]), int(nav["all"].grid_info()["row"]) + 1)
        nav["attention"].invoke()
        self.assertIn(str(path), self.ui.tree.get_children())
        nav["local"].invoke()
        self.assertEqual(self.ui.tree.get_children(), (str(path),))
        self.assertEqual(self.ui.view_counts["local"].get(), "1")
        self.assertEqual(self.ui.tree.set(str(path), "Status"), "Error")
        self.assertTrue(self.right_click_app(str(path)).buttons["Disable updates"].instate(["disabled"]))
        self.ui.search.set("no matching item")
        self.assertEqual(self.ui.tree.get_children(), ())
        self.assertEqual(nav["local"].winfo_manager(), "grid")
        path.unlink()
        self.ui.reload()
        self.assertFalse(nav["local"].winfo_manager())
        self.assertEqual(self.ui.view.get(), "all")

    def test_empty_tracked_view_shows_only_its_title(self):
        for key in self.keys:
            Path(key).unlink()
        local = self.ui.catalog / "local.json"
        local.write_text(json.dumps({"id": "local", "local_path": "."}))
        self.ui.reload()
        self.root.deiconify()
        self.root.update()
        self.assertTrue(self.ui.empty_panel.winfo_viewable())
        self.assertEqual(self.ui.empty_title.get(), "No tracked items yet")
        self.assertEqual(self.ui.empty_detail.get(), "")
        self.assertFalse(any(isinstance(widget, ttk.Button) and widget.winfo_viewable()
                             for widget in self.ui.empty_panel.winfo_children()))
        self.assertEqual(self.ui.view_counts["local"].get(), "1")

    def test_local_item_opens_folder_and_edits_without_enabling_updates(self):
        path = self.ui.catalog / "local.json"
        path.write_text(json.dumps({"id": "local", "category": "Hardware", "local_path": "."}))
        self.ui.reload(saved=str(path))
        self.ui.select_view("local")
        key = str(path)
        self.assertEqual(self.ui.tree.set(key, "Status"), "Local only")
        with patch("shelf_window.os.startfile", create=True) as launch:
            menu = self.right_click_app(key)
            self.assertTrue(menu.buttons["Get updates"].instate(["disabled"]))
            menu.buttons["Open app folder"].invoke()
            launch.assert_called_once_with(self.ui.catalog, "opennewwindow")
        self.ui.open_editor(path)
        editor = self.ui.editor
        self.assertEqual(editor.selected_source(), "Local file or folder")
        editor.fields["category"].set("Utilities")
        editor.save()
        self.assertEqual(json.loads(path.read_text()), {"id": "local", "category": "Utilities", "local_path": "."})

    def test_apply_custom_settings_checkbox(self):
        path = Path(self.keys[0])
        self.ui.tree.selection_set(str(path))
        seeds = self.ui.catalog / "companions" / path.stem
        seeds.mkdir(parents=True)
        (seeds / "app.ini").write_text("saved configuration")
        editor = self.edit_selected()
        self.assertFalse(editor.apply_settings.get())
        editor.settings_button.invoke()
        editor.save_button.invoke()
        self.assertIn("Get updates", self.ui.status.get())
        job = self.ui.jobs[str(path)]
        root = job.cache_root(self.dest)
        live = root / "current"
        live.mkdir(parents=True)
        target = live / "app.exe"
        target.write_bytes(b"app")
        (root / "current.json").write_text(json.dumps({"version": "1", "release": "a" * 32,
            "sha256": {}, "recipe": job.fingerprint(), "published": {"path": str(target)}}))
        (live / "app.ini").write_text("old")
        editor = self.edit_selected()
        self.assertTrue(editor.apply_settings.get())
        editor.save_button.invoke()
        self.assertEqual((live / "app.ini").read_text(), "saved configuration")
        self.assertIn("applied", self.ui.status.get())
        editor = self.edit_selected()
        editor.settings_button.invoke()
        (live / "app.ini").write_text("local edit")
        editor.save_button.invoke()
        self.assertEqual((live / "app.ini").read_text(), "local edit")
        (seeds / "app.ini").unlink()
        (seeds / "restore.ps1").touch()
        self.assertFalse(hasattr(self.edit_selected(), "settings_button"))

    def test_language_selector_translates_live_and_survives_restart(self):
        key = self.keys[1]
        self.ui.search.set("beta")
        self.ui.column_menu.buttons["Source"].invoke()
        self.click(self.ui.bulk_buttons["verify"])
        self.ui.options_button.invoke()
        options = self.ui.options
        expected = {"ar", "arz", "bn", "de", "en", "es", "fr", "hi", "id", "ja", "pcm", "pt", "ru", "uk", "ur", "zh"}
        self.assertEqual(set(LANGUAGES), expected)
        self.assertEqual(set(options.language_menu.buttons), expected)
        for code, (native, _) in LANGUAGES.items():
            with self.subTest(code=code):
                options.language_menu.buttons[code].invoke()
                self.root.update()
                self.assertEqual(options.language_button.cget("text"), native)
                self.assertEqual(options.language_button.winfo_height(), self.ui.more_button.winfo_reqheight())
                self.assertEqual(read_language(self.ui.language_file), code)
                self.assertEqual(options.language_heading.cget("text"), tr("Language"))
                self.assertEqual(options.title(), catalog(code)["Settings"] if code != "en" else "Settings")
                self.assertEqual(self.ui.page_title.get(), tr("Tracked"))
                self.assertEqual(self.ui.tree.heading("Name", "text"), tr("Name"))
                self.assertEqual(self.ui.column_menu.buttons["Item icon"].cget("text"), tr("Item icon"))
                self.assertEqual(self.ui.tree.get_children(), (key,))
                self.assertEqual(self.ui.tree.selection(), (key,))
                self.assertNotIn("Source", self.ui.tree["displaycolumns"])
                self.assertEqual(self.ui.tree.set(key, "Status"), tr("Repair needed"))
                self.assertEqual(self.ui.results[key].status, "Repair needed")
        options.language_menu.buttons["ur"].invoke()
        options.destroy()
        self.ui.edit_button.invoke()
        editor = self.ui.editor
        self.assertEqual(editor.title(), f"{tr('Edit item')} — beta")
        self.assertEqual(editor.fields["id"].get(), "beta")
        self.assertIn(tr("Missing manifest: {path}", path=self.dest / "beta" / "current.json"),
                      editor.detail.get("1.0", "end"))
        editor.destroy()
        second = tk.Toplevel(self.root)
        self.addCleanup(second.destroy)
        reopened = ShelfWindow(second, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
        self.assertEqual(reopened.page_title.get(), catalog("ur")["Tracked"])
        reopened.options_button.invoke()
        self.assertEqual(reopened.options.language_button.cget("text"), "اردو")

    def test_options_source_fields_and_recipe_error_use_the_selected_language(self):
        self.ui.change_language("uk")
        translations = catalog("uk")
        with patch.dict(os.environ, LOCALAPPDATA=str(self.appearance.parent)):
            self.ui.options_button.invoke()
        options = self.ui.options
        self.assertEqual(options.app_folder_heading.cget("text"), translations["App folder"])
        self.assertEqual(options.previous_versions_label.cget("text"), translations["Previous versions to keep per app"])
        self.assertEqual(options.app_folder_path.full_text, translations["Use download folder"])
        options.destroy()

        self.ui.add_button.invoke()
        editor = self.ui.editor
        captions = {widget.cget("text") for widget in descendants(editor)
                    if isinstance(widget, (ttk.Label, ttk.Button, ttk.Radiobutton))}
        for source in ("Direct download", "Local file or folder"):
            self.assertIn(translations[source], editor.source_picker["values"])
        for source in ("Version source (optional)", "Local path", "Browse…"):
            self.assertIn(translations[source], captions)
        editor.destroy()

        path = self.ui.catalog / "broken.json"
        path.write_text(json.dumps({"id": "broken", "restore_script": "restore.exe"}))
        self.ui.open_editor(path)
        expected = translations["Unsupported companion action file: {value}"].format(value="restore.exe")
        self.assertIn(expected, self.ui.editor.detail.get("1.0", "end"))

    def test_download_folder_picker_saves_the_default_for_next_launch(self):
        next_folder = self.dest.with_name("Other downloads")
        next_folder.mkdir()
        targets = next_folder / "targets.json"
        targets.write_text('{"alpha": "relative.exe"}', encoding="utf-8")
        with patch.dict(os.environ, LOCALAPPDATA=str(self.appearance.parent)):
            setting = destination_preference_path()
            self.root.deiconify()
            self.ui.options_button.invoke()
            options = self.ui.options
            self.root.update()
            initial_height = options.winfo_height()
            initial_requested_height = options.winfo_reqheight()
            path = options.download_path
            self.assertIsInstance(path, ttk.Label)
            self.assertEqual(path.full_text, str(self.dest))
            self.assertFalse(options.download_hint.winfo_ismapped())
            options.language_button.focus_force()
            self.root.update()
            options.language_button.event_generate("<Tab>")
            self.root.update()
            self.assertIs(options.focus_get(), options.browse_button)
            path.event_generate("<ButtonPress-1>", x=5, y=5)
            path.event_generate("<B1-Motion>", x=50, y=5)
            path.event_generate("<ButtonRelease-1>", x=50, y=5)
            self.root.update()
            self.assertIs(options.focus_get(), options.browse_button)
            with patch("shelf_options.filedialog.askdirectory", return_value="") as picker:
                options.browse_button.event_generate("<space>")
                self.assertEqual(picker.call_args.kwargs["initialdir"], str(self.dest))
            self.root.update()
            self.assertIs(options.focus_get(), options)
            self.assertFalse(setting.exists())

            with patch("shelf_options.filedialog.askdirectory", return_value=str(next_folder)), \
                    patch("shelf_options.messagebox.showerror") as error:
                options.browse_button.invoke()
                error.assert_called_once()
                self.assertFalse(setting.exists())
                self.assertEqual(path.full_text, str(self.dest))
                targets.unlink()
                browse = options.browse_button
                browse.event_generate("<Enter>", x=5, y=5)
                browse.event_generate("<ButtonPress-1>", x=5, y=5)
                browse.event_generate("<ButtonRelease-1>", x=5, y=5)

            self.root.update()
            self.assertEqual(default_destination(), next_folder)
            self.assertEqual(self.ui.dest, self.dest)
            self.assertEqual(path.full_text, str(next_folder))
            self.assertTrue(options.download_hint.winfo_ismapped())
            self.assertGreater(options.winfo_reqheight(), initial_requested_height)
            self.assertGreaterEqual(options.winfo_height(), initial_height)
            self.assertTrue(options.close_button.winfo_viewable())
            self.assertEqual(options.download_hint.cget("text"), "Restart Relf to use the selected folder.")
            options.close_button.invoke()
            self.ui.options_button.invoke()
            options = self.ui.options
            self.root.update()
            self.assertEqual(options.download_path.full_text, str(next_folder))
            self.assertTrue(options.download_hint.winfo_ismapped())
            with patch("shelf_options.filedialog.askdirectory", return_value=str(self.dest)):
                self.dest.mkdir(exist_ok=True)
                options.browse_button.invoke()
            self.root.update()
            self.assertEqual(default_destination(), self.dest)
            self.assertFalse(options.download_hint.winfo_ismapped())
            self.assertEqual(options.winfo_height(), initial_height)

    def test_options_folder_tooltip_clears_when_the_pointer_moves_away(self):
        self.root.deiconify()
        self.ui.options_button.invoke()
        options = self.ui.options
        path = options.download_path
        # Tk filters synthetic motion against the grab on the private desktop.
        options.grab_release()
        long_path = str(self.dest / ("Downloads " * 30))
        path.set_text(long_path)
        self.root.update()
        self.assertNotEqual(path["text"], long_path)
        x, y = path.winfo_width() // 2, path.winfo_height() // 2
        over_path = (path.winfo_rootx() + x, path.winfo_rooty() + y)
        browse = options.browse_button
        off_path = (browse.winfo_rootx() + 5, browse.winfo_rooty() + 5)
        self.assertIs(path.winfo_containing(*over_path), path)
        self.assertIs(path.winfo_containing(*off_path), browse)

        def tip_visible():
            return any(isinstance(widget, ttk.Label) and widget.winfo_ismapped()
                       and widget.cget("text") == long_path for widget in options.winfo_children())

        with patch.object(path, "winfo_pointerxy", return_value=over_path) as pointer:
            path.event_generate("<Motion>", x=x, y=y)
            self.wait_for(tip_visible)
            pointer.return_value = off_path
            self.wait_for(lambda: not tip_visible())

    def test_options_fields_have_equal_side_margins_with_or_without_scrolling(self):
        self.root.deiconify()
        for height, scrolls in ((1200, False), (600, True)):
            with self.subTest(height=height), patch("shelf_theme.work_area", return_value=(0, 0, 1280, height)):
                self.ui.open_options()
                options = self.ui.options
                try:
                    self.root.update()
                    self.assertEqual(options.viewport.yview()[1] < 1, scrolls)
                    left_margin = options.language_button.winfo_rootx() - options.winfo_rootx()
                    right_controls = (options.language_button, options.download_path, options.app_folder_path,
                                      options.save_previous_versions_button, options.mode_buttons["Dark"].master,
                                      next(reversed(options.palette_buttons.values())), options.close_button)
                    for control in right_controls:
                        self.assertEqual(right_edge(options) - right_edge(control), left_margin)
                    for path, browse in ((options.download_path, options.browse_button),
                                         (options.app_folder_path, options.app_folder_browse)):
                        self.assertEqual(browse.winfo_rootx(), path.winfo_rootx())
                        self.assertGreater(browse.winfo_rooty(), path.winfo_rooty() + path.winfo_height())
                finally:
                    options.destroy()

    def test_options_keeps_controls_reachable_on_short_desktops(self):
        self.root.deiconify()
        with patch("shelf_theme.work_area", return_value=(0, 0, 1280, 600)):
            self.ui.options_button.invoke()
            options = self.ui.options
            self.root.update()
            self.assertGreater(options.winfo_reqheight(), options.winfo_height())
            self.assertTrue(options.close_button.winfo_viewable())
            self.assertEqual(options.viewport.yview()[0], 0)
            last_palette = next(reversed(options.palette_buttons.values()))
            last_palette.focus_force()
            self.root.update()
            self.assertGreater(options.viewport.yview()[0], 0)
            self.assertLessEqual(last_palette.winfo_rooty() + last_palette.winfo_height(),
                                 options.viewport.winfo_rooty() + options.viewport.winfo_height())
            self.assertTrue(options.close_button.winfo_viewable())

    def test_options_arrows_follow_the_palette_grid(self):
        self.root.deiconify()
        self.ui.open_options()
        options = self.ui.options
        self.root.update()
        modes = options.mode_buttons
        modes["System"].focus_force()
        self.press_key("Right", modes["Light"])
        self.press_key("Left", modes["System"])
        first, second, third, fourth = tuple(options.palette_buttons.values())[:4]
        self.assertEqual(second.winfo_rootx() - right_edge(first), 8)
        self.assertEqual(fourth.winfo_rootx() - right_edge(third), 8)
        first.focus_set()
        self.root.update()
        self.press_key("Right", second)
        self.press_key("Down", fourth)
        self.press_key("Left", third)
        self.press_key("Up", first)
        self.press_key("Tab", second)
        self.press_key("Shift-Tab", first)

    def assert_dropdown_join(self, trigger, menu, *, below):
        self.assertTrue(trigger.instate(["selected"]))
        self.assertTrue(menu.arrow.instate(["selected"]))
        self.assertTrue(menu.join.winfo_viewable())
        shared_y = trigger.winfo_rooty() + (trigger.winfo_height() - 1 if below else 0)
        self.assertEqual(menu.join.winfo_rooty(), shared_y)
        self.assertEqual(menu.join.winfo_height(), 1)
        self.assertEqual(menu.join.winfo_rootx(), menu.winfo_rootx() + 1)
        self.assertEqual(right_edge(menu.join), right_edge(menu) - 1)

    @unittest.skipUnless(sys.platform == "win32", "Native window activation requires Windows")
    def test_clicking_behind_options_keeps_the_dialog_active(self):
        import ctypes
        from ctypes import wintypes

        user = ctypes.WinDLL("user32")
        user.GetActiveWindow.restype = wintypes.HWND
        self.root.deiconify()
        self.root.update()
        self.ui.options_button.focus_force()
        parent = wintypes.HWND(int(self.root.frame(), 0))
        self.assertTrue(user.IsWindowEnabled(parent))
        self.ui.options_button.event_generate("<space>")
        self.root.update()
        dialog = self.ui.options
        frame = int(dialog.frame(), 0)
        focused = dialog.focus_get()
        self.assertIs(focused.winfo_toplevel(), dialog)

        # Disabling the native frame blocks mouse input on its title bar.
        self.assertFalse(user.IsWindowEnabled(parent))
        self.assertTrue(user.IsWindowEnabled(wintypes.HWND(frame)))
        self.ui.add_button.event_generate("<ButtonPress-1>", x=5, y=5)
        self.ui.add_button.event_generate("<ButtonRelease-1>", x=5, y=5)
        self.root.update()
        self.assertIsNone(self.ui.editor)
        self.assertEqual(user.GetActiveWindow(), frame)
        self.assertIs(dialog.focus_get(), focused)
        self.assertIs(self.root.grab_current(), dialog)

        dialog.close_button.invoke()
        self.root.update()
        self.assertTrue(user.IsWindowEnabled(parent))
        self.assertIsNone(self.root.grab_current())
        self.assertIs(self.root.focus_get(), self.root)
        self.ui.add_button.event_generate("<ButtonPress-1>", x=5, y=5)
        self.ui.add_button.event_generate("<ButtonRelease-1>", x=5, y=5)
        self.root.update()
        self.assertIsNotNone(self.ui.editor)
        self.assertFalse(user.IsWindowEnabled(parent))
        self.ui.editor.destroy()
        self.root.update()
        self.assertTrue(user.IsWindowEnabled(parent))
        self.assertIs(self.root.focus_get(), self.root)
        self.ui.tree.focus_set()
        self.ui.options_button.invoke()
        self.root.update()
        self.ui.options.close_button.invoke()
        self.root.update()
        self.assertIs(self.root.focus_get(), self.ui.tree)

    def test_keyboard_language_picker_previews_cancels_and_commits(self):
        self.root.deiconify()
        self.ui.open_options()
        options = self.ui.options
        self.root.update()
        trigger, menu = options.language_button, options.language_menu
        self.assertEqual(trigger.winfo_height(), self.ui.more_button.winfo_height())
        self.assertIs(self.root.grab_current(), options)
        trigger.focus_force()
        x, y = trigger.winfo_rootx(), trigger.winfo_rooty()
        # Exercise both attachment edges independently of the host monitor size.
        with patch("shelf_menu.work_area", return_value=(0, y, x + 1000, y + 1000)):
            trigger.event_generate("<Down>")
        self.root.update()
        self.assertTrue(menu.winfo_viewable())
        self.assert_dropdown_join(trigger, menu, below=True)
        self.assertEqual(menu.canvas.winfo_height(), menu.items.winfo_reqheight())
        self.assertFalse(menu.scroll.winfo_viewable())
        self.assertIs(menu.focus_get(), menu.buttons["en"])
        index = menu.codes.index("en")
        first, next_row = menu.codes[index:index + 2]
        right = menu.codes[index + menu.rows]
        self.assertEqual(menu.buttons[right].winfo_rootx() - right_edge(menu.buttons[first]), 8)
        self.press_key("Down", menu.buttons[next_row])
        self.press_key("Up", menu.buttons[first])
        self.press_key("Right", menu.buttons[right])
        self.press_key("Right", menu.buttons[right])
        self.press_key("Left", menu.buttons[first])
        self.press_key("Tab", options.browse_button)
        self.assertIs(self.root.grab_current(), options)
        self.press_key("Shift-Tab", trigger)
        self.press_key("Down", menu.buttons["en"])
        self.press_key("Shift-Tab", options.close_button)
        self.assertIs(self.root.grab_current(), options)
        self.press_key("Tab", trigger)
        self.press_key("Down", menu.buttons["en"])
        menu.focus_get().event_generate("<KeyPress-j>")
        self.root.update()
        self.assertIs(menu.focus_get(), menu.buttons["ja"])
        menu.focus_get().event_generate("<Escape>")
        self.root.update()
        self.assertFalse(menu.winfo_viewable())
        self.assertTrue(trigger.instate(["!selected"]))
        self.assertEqual(self.ui.language, "en")
        self.assertIs(self.root.grab_current(), options)
        self.assertIs(options.focus_get(), options)
        with patch("shelf_menu.work_area", return_value=(0, 0, x + 1000, y + trigger.winfo_height())):
            trigger.invoke()
        self.root.update()
        self.assert_dropdown_join(trigger, menu, below=False)
        menu.focus_get().event_generate("<KeyPress-d>")
        self.root.update()
        self.assertIs(menu.focus_get(), menu.buttons["de"])
        menu.focus_get().event_generate("<Return>")
        self.root.update()
        self.assertFalse(menu.winfo_viewable())
        self.assertTrue(trigger.instate(["!selected"]))
        self.assertEqual(trigger.cget("text"), "Deutsch")
        self.assertEqual(read_language(self.ui.language_file), "de")
        self.assertIs(self.root.grab_current(), options)
        self.assertIs(options.focus_get(), options)
        options.close_button.invoke()
        self.assertIsNone(self.root.grab_current())

    @unittest.skipUnless(sys.platform == "win32", "Shell actions require Windows")
    def test_companion_buttons_are_explicit_and_reveal_the_selected_manual(self):
        path = Path(self.keys[0])
        data = json.loads(path.read_text())
        data.update(restore_script="Restore.ps1", manual_files=["Settings/Instructions.txt"])
        path.write_text(json.dumps(data))
        folder = self.ui.catalog / "companions" / path.stem
        manual = folder / data["manual_files"][0]
        manual.parent.mkdir(parents=True)
        manual.write_text("Example")
        (folder / data["restore_script"]).write_text("Write-Output 'Example'")
        self.root.deiconify()
        with patch("companion_buttons.os.startfile", create=True) as launch:
            self.ui.open_editor(path)
            dialog = self.ui.editor
            self.root.update()
            buttons = {str(w.cget("text")): w for w in descendants(dialog) if isinstance(w, ttk.Button)}
            self.assertEqual(buttons["Edit restore script"].winfo_rootx() - right_edge(buttons["Run restore script"]), 8)
            launch.assert_not_called()
            for label in ("Open companion files", "Open app folder", "Open instructions"):
                self.assertNotIn(label, buttons)
            buttons["Show in folder"].invoke()
            self.assertEqual(launch.call_args.kwargs["arguments"], f'/select,"{manual}"')
            buttons["Edit restore script"].invoke()
            self.assertEqual(launch.call_args.args[0].name, "notepad.exe")
            self.assertEqual(launch.call_args.kwargs["arguments"], subprocess.list2cmdline([str(folder / "Restore.ps1")]))
            self.assertTrue(any(str(w.cget("text")) == "Restore.ps1" for w in descendants(dialog)
                                if isinstance(w, ttk.Label)))
            buttons["Run restore script"].invoke()
            self.assertEqual(launch.call_args.args[1], "open")
            self.assertEqual(launch.call_args.args[3], str(folder))
            manual.unlink()
            buttons["Show in folder"].invoke()
            self.assertIn("Missing companion file", dialog.error.get())
            dialog.save_button.invoke()
            self.assertEqual(launch.call_count, 3)

    def test_companion_actions_reject_escaping_paths_and_mismatched_file_types(self):
        from fetch_sources import companion_actions
        for data in ({"restore_script": "../other.ps1"}, {"restore_script": "C:/other.ps1"},
                     {"restore_script": "other.exe"}, {"manual_files": ["other.ps1"]},
                     {"restore_script": "folder/../x.ps1"}, {"restore_as_admin": True},
                     {"restore_after_install": "false"}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                companion_actions(data)

    @unittest.skipUnless(sys.platform == "win32", "Local PowerShell actions require Windows")
    def add_setup_checklist(self):
        path = self.ui.catalog / "setup.json"
        path.write_text(json.dumps({"type": "checklist", "id": "setup", "name": "Setup",
                                    "steps": [{"label": "Check", "description": "Example", "powershell": "echo ok"}]}))
        self.ui.reload(keep_results=True)
        return path

    def test_checklist_navigation_follows_saved_items_not_search(self):
        ui = self.ui
        button = ui.nav_buttons["checklist"]
        self.assertFalse(button.winfo_manager())
        path = self.add_setup_checklist()
        self.assertEqual(button.winfo_manager(), "grid")
        button.invoke()
        self.assertEqual(ui.tree.get_children(), (str(path),))
        ui.search.set("no matching checklist")
        self.assertFalse(ui.tree.get_children())
        self.assertEqual(button.winfo_manager(), "grid")
        ui.search.set("")
        path.write_text(json.dumps({"type": "checklist", "id": "setup", "steps": []}))
        ui.reload(keep_results=True)
        self.assertEqual(button.winfo_manager(), "grid")
        self.assertEqual(ui.tree.get_children(), (str(path),))
        path.unlink()
        ui.reload(keep_results=True)
        self.assertFalse(button.winfo_manager())
        self.assertEqual(ui.view.get(), "all")
        self.assertEqual(ui.tree.get_children(), self.keys)

    def test_checklist_only_applies_explicit_choices(self):
        from releaseshelf import main

        path = self.ui.catalog / "setup.json"
        log = self.ui.catalog / "actions.txt"
        steps = [{"label": name, "description": name, "powershell": script} for name, script in (
            ("one", "'one' | Add-Content actions.txt"),
            ("skip", "'skip' | Add-Content actions.txt"),
            ("failure", "throw 'sample failure'"),
            ("last", "'last' | Add-Content actions.txt"))]
        path.write_text(json.dumps({"type": "checklist", "id": "setup", "name": "Setup",
                                    "category": "Tools", "steps": steps}))
        self.ui.reload(saved=str(path))
        self.assertEqual(self.ui.tree.get_children(), self.keys)
        self.assertEqual(self.ui.view_counts["all"].get(), "2")
        catalog_columns = self.ui.tree["displaycolumns"]
        self.assertFalse(any(str(path) in keys for keys in self.ui.category_groups.values()))
        checklist = self.ui.nav_buttons["checklist"]
        self.assertLess(int(checklist.grid_info()["row"]), int(self.ui.nav_buttons["all"].grid_info()["row"]))
        checklist.invoke()
        self.assertEqual(self.ui.view_counts["checklist"].get(), "1")
        self.assertEqual(self.ui.tree.get_children(), (str(path),))
        self.assertEqual(self.ui.tree["displaycolumns"], ("Name", "Status"))
        self.assertEqual(self.ui.tree.set(str(path), "Status"), "Not applied")
        self.assertEqual(self.ui.count.cget("text"), "1 item")
        self.root.deiconify()
        self.ui.open_editor(path)
        dialog = self.ui.editor
        self.assertTrue(dialog.apply_button.instate(["disabled"]))
        self.assertEqual(dialog.selected, [False] * 4)
        dialog.tabs.select(1)
        self.root.update()
        self.click_checkbox_header(dialog.listing)
        self.assertEqual(dialog.selected, [True] * 4)
        self.click_checkbox_header(dialog.listing)
        self.assertEqual(dialog.selected, [False] * 4)
        self.click_checkbox_header(dialog.listing)
        dialog.toggle(1)
        self.assertEqual(dialog.listing.tk.splitlist(dialog.listing.heading("#0", "image")), (header_image(3, 4),))
        dialog.save_button.invoke()
        with patch("shelf_window.execute", return_value=Result("Verified")) as verify:
            self.click(self.ui.bulk_buttons["verify"])
            self.assertEqual(verify.call_count, 2)
        with patch("releaseshelf.execute", return_value=Result("Verified")) as verify:
            self.assertEqual(main(["verify", "--all", "--catalog", str(self.ui.catalog)]), 0)
            self.assertEqual(verify.call_count, 2)
        self.assertFalse(log.exists())
        self.ui.open_editor(path)
        dialog = self.ui.editor
        self.assertEqual(dialog.selected, [True, False, True, True])
        dialog.tabs.select(1)
        self.root.update()
        dialog.apply_button.invoke()
        self.assertTrue(dialog.running)
        self.assertTrue(dialog.apply_button.instate(["disabled"]))
        self.wait_for(lambda: not dialog.running, timeout=30)
        self.assertEqual(log.read_text().splitlines(), ["one", "last"])
        self.assertEqual(dialog.listing.set("2", "result"), "Error")
        self.assertIn("sample failure", dialog.outputs[2])
        self.assertEqual(dialog.listing.set("1", "result"), "Not applied")
        self.assertEqual(dialog.listing.set("3", "result"), "Applied")
        self.assertEqual(self.ui.tree.set(str(path), "Status"), "Error")
        self.assertEqual(self.ui.view_counts["attention"].get(), "0")
        self.ui.select_view("all")
        self.assertEqual(self.ui.tree["displaycolumns"], catalog_columns)
        self.assertEqual(self.ui.tree.get_children(), self.keys)
        checklist.invoke()
        dialog.toggle(0)
        dialog.toggle(3)
        with patch("shelf_checklist.apply_step", return_value="ok"):
            dialog.apply_button.invoke()
            self.wait_for(lambda: not dialog.running)
            self.assertEqual(self.ui.tree.set(str(path), "Status"), "Partially applied")
            dialog.toggle(2)
            dialog.toggle(1)
            dialog.apply_button.invoke()
            self.wait_for(lambda: not dialog.running)
        self.ui.reload()
        self.assertEqual(self.ui.tree.set(str(path), "Status"), "Applied")
        second = tk.Toplevel(self.root)
        self.addCleanup(second.destroy)
        reopened = ShelfWindow(second, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
        reopened.select_view("checklist")
        self.assertEqual(reopened.tree.set(str(path), "Status"), "Applied")
        path.write_text(path.read_text() + "\n")
        dialog.apply_button.invoke()
        self.assertFalse(dialog.running)
        self.assertIn("changed on disk", dialog.error.get())
        self.assertEqual(log.read_text().splitlines(), ["one", "last"])

    def test_checklist_edit_save_and_apply(self):
        path = self.ui.catalog / "setup.json"
        step = {"label": "First", "description": "Original", "powershell": "'one'", "extra": 42}
        data = {"id": "setup", "type": "checklist", "steps": [step], "software_folder": "old",
                "restore_script": "Restore.ps1", "manual_files": ["Short.txt", "A longer instruction filename.txt"]}
        path.write_text(json.dumps(data))
        self.root.deiconify()
        self.ui.open_editor(path)
        dialog = self.ui.editor
        self.assertEqual(dialog.resizable(), (0, 0))
        self.assertEqual(dialog.tabs.tab("current", "text"), "General")
        self.assertIsNone(dialog.picker)
        dialog.tabs.select(1)
        self.root.update()
        self.assertEqual(dialog.save_button.winfo_rootx() - right_edge(dialog.close_button), 8)
        left = [button for button, icon in dialog.action_icons.items() if icon in ("code_xml", "info")]
        right = [button for button, icon in dialog.action_icons.items()
                 if icon in ("edit", "folder_open") and button.winfo_viewable()]
        self.assertEqual([b.winfo_rootx() - right_edge(a) for a, b in zip(left, right)], [8, 8, 8])
        dialog.label.set("Discard")
        dialog.close_button.invoke()
        self.assertEqual(json.loads(path.read_bytes()), data)

        data["steps"].append({**step, "selected": True})
        path.write_text(json.dumps(data))
        self.ui.open_editor(path)
        dialog = self.ui.editor
        dialog.name.set("Setup tools")
        dialog.folder.set("tools")
        dialog.label.set("First draft")
        dialog.picker.current(1)
        dialog.picker.event_generate("<<ComboboxSelected>>")
        dialog.script.delete("1.0", "end")
        dialog.save_button.invoke()
        self.assertIn("PowerShell", dialog.error.get())
        self.assertEqual(json.loads(path.read_bytes()), data)
        dialog.script.insert("1.0", "'two'\n'new'")
        dialog.description.insert("end", " revised")
        dialog.tabs.select(1)
        self.root.update()
        self.assertEqual(dialog.listing.rows["0"][0], "First draft")
        dialog.listing.selection_set("1")
        self.root.update()
        self.assertEqual(dialog.detail.get(), "Original revised")
        with patch("shelf_checklist.apply_step", return_value="done") as run:
            dialog.save_button.invoke()
            run.assert_not_called()
            saved = json.loads(path.read_bytes())
            self.assertEqual(saved["name"], "Setup tools")
            self.assertEqual(saved["steps"][0], {**step, "label": "First draft", "selected": False})
            self.ui.open_editor(path)
            dialog = self.ui.editor
            dialog.picker.current(1)
            dialog.picker.event_generate("<<ComboboxSelected>>")
            dialog.script.insert("end", "\n'latest'")
            dialog.tabs.select(1)
            self.root.update()
            # Collect the two closed editors on the Tk thread before starting the worker.
            gc.collect()
            dialog.apply_button.invoke()
            self.wait_for(lambda: not dialog.running)
            run.assert_called_once()
            action, folder, directory = run.call_args.args
            self.assertEqual((action.powershell, folder, directory), ("'two'\n'new'\n'latest'", "tools", path.parent))

    def test_disabled_button_icons_match_the_label_color(self):
        ui = self.ui
        for key in self.keys:
            Path(key).unlink()
        ui.reload()
        buttons = (*ui.all_buttons.values(), ui.edit_button, ui.more_menu.buttons["Verify all items"])
        for mode in ("Dark", "Light"):
            ui.mode.set(mode)
            ui.refresh_theme()
            muted = tuple(channel // 257 for channel in self.root.winfo_rgb(ui.palette.muted))
            for button in buttons:
                with self.subTest(mode=mode, button=button["text"]):
                    self.assertTrue(button.instate(["disabled"]))
                    _, state, icon = button["image"]
                    self.assertEqual(str(state), "disabled")
                    self.assertTrue(any(self.root.tk.call(icon, "get", x, y) == muted
                                        for y in range(16) for x in range(16)))

    def test_checklist_toolbar_uses_checked_rows_and_all_rows_across_search(self):
        ui, tree = self.ui, self.ui.tree
        keys = []
        for name in ("first", "second"):
            path = ui.catalog / f"{name}.json"
            steps = [{"label": name + suffix, "description": name, "powershell": "unused"}
                     for suffix in ("1", "2")]
            path.write_text(json.dumps({"id": name, "type": "checklist", "steps": steps}))
            keys.append(str(path))
        ui.reload()
        ui.select_view("checklist")
        self.root.deiconify()
        self.root.update()
        selected, apply_all = (ui.all_buttons[action] for action in ("apply_selected", "apply_all"))
        self.assertNotIn("check", ui.all_buttons)
        self.assertFalse(ui.all_buttons["fetch"].winfo_ismapped())
        self.assertFalse(ui.all_buttons["fetch_selected"].winfo_ismapped())
        self.assertTrue(selected.winfo_ismapped() and apply_all.winfo_ismapped())
        self.assertEqual(apply_all.winfo_rootx() - right_edge(selected), 8)
        self.assertTrue(selected.instate(["disabled"]))
        x, y, w, h = tree.bbox(keys[0], "#0")
        self.assertIn("image", tree.identify_element(x + w // 2, y + h // 2))
        tree.event_generate("<Button-1>", x=x + w // 2, y=y + h // 2)
        tree.event_generate("<ButtonRelease-1>", x=x + w // 2, y=y + h // 2)
        self.assertTrue(tree.tag_has("checked", keys[0]))
        tree.focus_force()
        self.root.update()
        tree.event_generate("<space>")
        self.assertTrue(selected.instate(["disabled"]))
        tree.event_generate("<space>")
        ui.search.set("second")
        self.assertEqual(tree.get_children(), (keys[1],))
        with patch("shelf_checklist.apply_step", return_value="ok") as apply:
            self.click(selected)
            self.assertEqual([c.args[0].label for c in apply.call_args_list], ["first1", "first2"])
            self.assertEqual(tree.set(keys[0], "Status"), "Applied")
            self.assertEqual(tree.set(keys[1], "Status"), "Not applied")
            apply.reset_mock()
            self.click(apply_all)
            self.assertEqual([c.args[0].label for c in apply.call_args_list],
                             ["first1", "first2", "second1", "second2"])
        self.assertEqual(tree.set(keys[1], "Status"), "Applied")
        self.assertEqual(ui.checked_items, {keys[0]})
        ui.show_app_icons.set(True)
        ui.change_app_icons()
        self.assertEqual(tree.tk.splitlist(tree.heading("#0", "image")), (header_image(0, 1),))
        ui.select_view("all")
        self.root.update()
        self.assertTrue(ui.all_buttons["fetch"].winfo_ismapped())
        self.assertFalse(selected.winfo_ismapped())
        ui.select_view("checklist")
        ui.search.set("")
        self.assertTrue(tree.tag_has("checked", keys[0]))
        self.assertEqual(tree.tk.splitlist(tree.heading("#0", "image")), (header_image(1, 2),))
        self.click_checkbox_header(tree)
        self.assertEqual(ui.checked_items, set(keys))
        self.assertEqual(tree.tk.splitlist(tree.heading("#0", "image")), (header_image(2, 2),))
        ui.search.set("second")
        self.click_checkbox_header(tree)
        self.assertEqual(ui.checked_items, {keys[0]})
        ui.search.set("no match")
        self.assertEqual(tree.tk.splitlist(tree.heading("#0", "image")), (header_image(0, 0),))
        ui.search.set("")
        self.click_checkbox_header(tree)
        self.click_checkbox_header(tree)
        self.assertFalse(ui.checked_items)

    def click_checkbox_header(self, tree):
        self.root.update()
        x = tree.column("#0", "width") // 2
        self.assertEqual(tree.identify_region(x, 10), "heading")
        tree.event_generate("<Motion>", x=x, y=10)
        tree.event_generate("<Button-1>", x=x, y=10)
        tree.event_generate("<ButtonRelease-1>", x=x, y=10)
        self.root.update()

    def test_cancel_checklist_batch_finishes_current_step_and_records_partial_status(self):
        path = self.ui.catalog / "setup.json"
        path.write_text(json.dumps({"id": "setup", "type": "checklist", "steps": [
            {"label": name, "description": name, "powershell": "unused"} for name in ("one", "two")]}))
        self.ui.reload()
        self.ui.select_view("checklist")
        step = GatedPage()
        button = self.ui.all_buttons["apply_all"]
        with patch("shelf_checklist.apply_step", side_effect=step) as apply:
            button.invoke()
            try:
                self.wait_for(step.entered.is_set)
                self.assertEqual(button.cget("text"), "Cancel")
                button.invoke()
            finally:
                step.resume.set()
                self.wait_until_idle()
            self.assertEqual([c.args[0].label for c in apply.call_args_list], ["one"])
        self.assertEqual(self.ui.tree.set(str(path), "Status"), "Partially applied")
        self.assertIn("1 canceled", self.ui.status.get())

    def test_invalid_language_preference_uses_english(self):
        self.ui.language_file.parent.mkdir(parents=True, exist_ok=True)
        for contents in (b"unknown", b"", b"\xff"):
            with self.subTest(contents=contents):
                self.ui.language_file.write_bytes(contents)
                self.assertEqual(read_language(self.ui.language_file), "en")

    def test_language_catalogs_preserve_format_arguments(self):
        formatter = Formatter()

        def fields(template):
            return sorted((name, spec, conversion) for _, name, spec, conversion in formatter.parse(template)
                          if name is not None)

        reference = catalog("uk")
        expected_statuses = {
            *RESULT_STATUSES, *SUMMARY_STATUSES, *WORKING.values(), GITHUB_PAUSED,
            "In progress", "Downloading", "Canceling…", "Retry {attempt}/{total}", "{action}…",
            "Not applied", "Running", downgrade_result("2", "1", "1").detail.template,
        }
        self.assertFalse(expected_statuses - reference.keys(), expected_statuses - reference.keys())
        for code in LANGUAGES.keys() - {"en"}:
            translations = catalog(code)
            self.assertEqual(translations.keys(), reference.keys(), code)
            for source, translation in translations.items():
                with self.subTest(code=code, source=source):
                    self.assertTrue(translation.strip())
                    self.assertEqual(fields(translation), fields(source))

    def test_right_click_menu_runs_on_the_clicked_app(self):
        self.root.deiconify()
        self.root.update()
        tree = self.ui.tree
        first, second = self.keys
        self.assertEqual(tree.selection(), (first,))
        x, y, width, height = tree.bbox(second, "Status")
        tree.event_generate("<Button-3>", x=x + width // 2, y=y + height // 2)
        self.root.update()
        self.assertEqual(tree.selection(), (second,))
        self.assertEqual(tree.focus(), second)
        menu = self.ui.app_menu
        self.assertTrue(menu.winfo_viewable())
        for label in ("Get updates", "Verify files", "Edit item"):
            button = menu.buttons[label]
            self.assertTrue(button.instate(["!disabled"]))
            self.assertEqual(str(button.cget("compound")), "left")
            self.assertIn(button.cget("image")[0], self.root.image_names())
        tree.selection_set(first)
        menu.buttons["Verify files"].invoke()
        self.wait_until_idle()
        self.assertFalse(menu.winfo_viewable())
        self.assertEqual(self.ui.results[second].status, "Repair needed")
        self.assertEqual(self.ui.results[first].status, "Unknown")

    def test_delete_local_file_scope_and_confirmation(self):
        path = self.ui.catalog / "local.json"
        app = self.dest.parent / "portable" / "tool.exe"
        folder = app.parent
        settings = folder / "settings.ini"
        for mode in (DELETE, FOLDER):
            with self.subTest(mode=mode):
                folder.mkdir(exist_ok=True)
                app.write_bytes(b"app")
                settings.write_text("settings")
                path.write_text(json.dumps({"id": "local", "local_path": str(app)}))
                self.ui.reload()
                self.ui.select_view("local")
                with patch("shelf_window.deletion_dialog", return_value=False) as confirm:
                    self.right_click_app(str(path)).buttons[mode].invoke()
                    self.assertTrue(path.exists() and app.exists() and settings.exists())
                    if mode == FOLDER:
                        self.assertIn(folder, confirm.call_args.args[-1])
                with patch("shelf_window.deletion_dialog", return_value=True):
                    self.right_click_app(str(path)).buttons[mode].invoke()
                self.assertNotIn(str(path), self.ui.jobs)
                self.assertFalse(path.exists())
                self.assertEqual(app.exists(), mode == DELETE)
                self.assertEqual(settings.exists(), mode != FOLDER)
                self.assertEqual(folder.exists(), mode != FOLDER)
                self.assertEqual(self.ui.view.get(), "all")
                self.assertEqual(self.ui.tree.get_children(), self.keys)

    def test_delete_dialog_actions_and_safe_default(self):
        self.root.deiconify()
        self.root.update()
        paths = [Path("folder") / f"file-{i}.txt" for i in range(30)]
        for action in ("Return", "Escape", "Delete item with data"):
            observed = {}

            def choose():
                dialog = self.root.grab_current()
                buttons = {w.cget("text"): w for w in descendants(dialog) if isinstance(w, ttk.Button)}
                listing = next(w for w in descendants(dialog) if isinstance(w, tk.Text))
                # The private desktop may have no active window. Check which control
                # receives focus on activation before sending a keyboard event.
                observed["focus"] = dialog.focus_lastfor()
                observed["cancel"] = buttons["Cancel"]
                observed["icons"] = all(w.cget("image") for w in buttons.values())
                observed["paths"] = listing.get("1.0", "end-1c").splitlines()
                if action == "Delete item with data":
                    buttons[action].invoke()
                else:
                    buttons["Cancel"].focus_force()
                    buttons["Cancel"].event_generate(f"<{action}>")

            def timeout_close():
                observed["timeout"] = True
                self.root.grab_current().destroy()

            self.root.after(100, choose)
            timeout = self.root.after(5000, timeout_close)
            confirmed = deletion_dialog(self.root, self.ui.palette, FOLDER, "Sample", "Files", paths)
            self.root.after_cancel(timeout)
            self.assertNotIn("timeout", observed)
            self.assertEqual(confirmed, action == "Delete item with data")
            self.assertIs(observed["focus"], observed["cancel"])
            self.assertTrue(observed["icons"])
            self.assertEqual(observed["paths"], list(map(str, paths)))

    def test_delete_download_removes_app_folder_and_cache(self):
        path = Path(self.keys[0])
        root = self.dest / "old-id"
        live = root / "current"
        live.mkdir(parents=True)
        payload = ("tool.exe", "support.dll", "settings.ini", "manual.txt")
        for name in (*payload, "user.log"):
            (live / name).write_text(name)
        raw = json.loads(path.read_text())
        raw["previous_ids"] = ["old-id"]
        path.write_text(json.dumps(raw))
        companions = self.ui.catalog / "companions" / path.stem
        companions.mkdir(parents=True)
        (companions / "manual.txt").write_text("instructions")
        release = "a" * 32
        saved = root / "releases" / release
        saved.mkdir(parents=True)
        (saved / "download.zip").write_bytes(b"cache")
        (root / ".download.part").write_bytes(b"partial")
        (root / ".download.json").write_text("{}")
        hashes = {"files/" + name: "hash" for name in payload}
        manifest = {"release": release, "version": "1", "sha256": hashes,
                    "published": {"path": str(live / "tool.exe"), "stats": hashes, "companions": ["manual.txt"]}}
        (root / "current.json").write_text(json.dumps(manifest))
        self.ui.reload()
        with patch("shelf_window.deletion_dialog", return_value=True):
            self.right_click_app(str(path)).buttons["Delete item with data"].invoke()
        self.assertFalse(path.exists() or saved.exists() or (root / "current.json").exists())
        self.assertFalse(list(root.glob(".download.*")))
        self.assertFalse(live.exists())
        self.assertTrue((companions / "manual.txt").exists())

    def test_stale_delete_confirmation_keeps_replacement(self):
        path = Path(self.keys[0])

        def replace(*args, **kwargs):
            if kwargs.get("blocked"):
                return False
            path.write_text(json.dumps({"id": "replacement", "local_path": str(self.dest)}))
            return True

        with patch("shelf_window.deletion_dialog", side_effect=replace):
            self.right_click_app(str(path)).buttons[DELETE].invoke()
        self.assertEqual(json.loads(path.read_text())["id"], "replacement")
        self.assertEqual(self.ui.jobs[str(path)].id, "replacement")

    def test_external_download_folder_and_retry_after_locked_file(self):
        path = Path(self.keys[0])
        job = self.ui.jobs[str(path)]
        root = self.dest / job.id
        root.mkdir(parents=True)
        app = self.dest.parent / "mapped" / "tool.exe"
        app.parent.mkdir()
        app.write_bytes(b"app")
        settings = app.with_suffix(".ini")
        settings.write_text("personal")
        targets = self.ui.targets
        targets.write_text(json.dumps({job.id: str(app)}))
        manifest = root / "current.json"
        manifest.write_text(json.dumps({"release": "a" * 32, "version": "1", "sha256": {},
                                        "published": {"path": str(app)}}))
        original = path.read_bytes()
        full = deletion_plan(FOLDER, path, job, self.dest, targets)
        self.assertEqual(full.folders, (app.parent,))
        with patch("shelf_delete.shutil.rmtree", side_effect=PermissionError("locked")), self.assertRaises(PermissionError):
            delete_item(FOLDER, path, job, original, full, self.dest, targets)
        self.assertTrue(path.exists() and manifest.exists() and settings.exists())
        delete_item(FOLDER, path, job, original, full, self.dest, targets)
        self.assertFalse(app.parent.exists() or path.exists() or manifest.exists())
        self.assertEqual(json.loads(targets.read_text()), {job.id: str(app)})

    def test_delete_with_data_opens_a_dialog_for_local_folders_and_files(self):
        path = Path(self.keys[0])
        folder = self.dest.parent / "portable"
        folder.mkdir()
        payload = folder / "tool.exe"
        payload.touch()
        for target in (folder, payload):
            path.write_text(json.dumps({"id": "local", "local_path": str(target)}))
            self.ui.reload()
            self.ui.select_view("local")
            menu = self.right_click_app(str(path))

            observed = {}

            def dismiss(dialog):
                widgets = list(descendants(dialog))
                buttons = {w.cget("text"): w for w in widgets if isinstance(w, ttk.Button)}
                observed.update(title=dialog.title(), modal=dialog.grab_current() == dialog,
                                buttons=set(buttons), icons=all(b.cget("image") for b in buttons.values()),
                                labels=[w.cget("text") for w in widgets if isinstance(w, ttk.Label)],
                                lists=[w.get("1.0", "end-1c").splitlines() for w in widgets if isinstance(w, tk.Text)])
                buttons["Cancel"].invoke()

            with patch.object(self.root, "wait_window", side_effect=dismiss) as wait:
                menu.buttons["Delete item with data"].invoke()
                wait.assert_called_once()
            self.assertEqual(observed["title"], "Delete entire app folder")
            self.assertTrue(observed["modal"] and observed["icons"])
            self.assertEqual(observed["buttons"], {"Cancel", "Delete item with data"})
            self.assertIn("Everything inside the listed folders will be lost.", "\n".join(observed["labels"]))
            self.assertIn(str(folder), observed["lists"][0])
            self.assertTrue(payload.exists() and path.exists())

    def test_delete_local_folder_with_readonly_settings(self):
        path = Path(self.keys[0])
        folder = self.dest.parent / "local folder"
        folder.mkdir()
        settings = folder / "Settings"
        settings.mkdir()
        config = settings / "config.ini"
        config.touch()
        if sys.platform == "win32":
            for entry in (config, settings, folder):
                entry.chmod(stat.S_IREAD)
        path.write_text(json.dumps({"id": "local", "local_path": str(folder)}))
        self.ui.reload()
        job = self.ui.jobs[str(path)]
        full = deletion_plan(FOLDER, path, job, self.dest, self.ui.targets)
        delete_item(FOLDER, path, job, path.read_bytes(), full, self.dest, self.ui.targets)
        self.assertFalse(folder.exists() or path.exists())

    def test_right_click_below_rows_leaves_selection_alone(self):
        self.root.deiconify()
        self.root.update()
        tree = self.ui.tree
        x, y, _, height = tree.bbox(self.keys[-1], "Name")
        with (patch.object(self.ui.app_menu, "popup") as row_popup,
              patch.object(self.ui.column_menu, "popup") as column_popup):
            tree.event_generate("<Button-3>", x=x + 10, y=y + height + 5)
            row_popup.assert_not_called()
            column_popup.assert_not_called()
        self.assertEqual(tree.selection(), (self.keys[0],))

    def test_more_menu_opens_with_mouse_and_keyboard(self):
        self.root.deiconify()
        self.root.update()
        trigger, menu = self.ui.more_button, self.ui.more_menu
        first, second = (self.ui.all_buttons[action] for action in ("fetch", "fetch_selected"))
        for width in (760, 1120):
            self.root.geometry(f"{width}x680")
            self.root.update()
            self.assertEqual(second.winfo_rootx() - right_edge(first), 8)
            self.assertEqual(self.ui.edit_button.winfo_rootx() - right_edge(self.ui.add_button), 8)
            self.assertEqual(trigger.winfo_rootx() - right_edge(self.ui.edit_button), 8)
        x, y = trigger.winfo_rootx(), trigger.winfo_rooty()
        with patch("shelf_menu.work_area", return_value=(0, y, x + 1000, y + 1000)):
            menu.arrow.event_generate("<ButtonPress-1>", x=4, y=4)
            menu.arrow.event_generate("<ButtonRelease-1>", x=4, y=4)
        self.root.update()
        self.assertTrue(menu.winfo_viewable())
        self.assert_dropdown_join(trigger, menu, below=True)
        self.assertEqual(tuple(menu.buttons), ("Reload", "Verify all items", "Close running apps", "Check for Relf updates"))
        row_style = self.ui.app_menu.buttons["Edit item"].cget("style")
        for button in menu.buttons.values():
            self.assertEqual(button.cget("style"), row_style)
            self.assertEqual(str(button.cget("compound")), "left")
            self.assertIn(button.cget("image")[0], self.root.image_names())
        menu.buttons["Reload"].invoke()
        self.root.update()
        self.assertFalse(menu.winfo_viewable())
        self.assertTrue(trigger.instate(["!selected"]))
        # Give the four-row menu enough space to attach above the trigger.
        self.root.geometry(f"+40+{menu.winfo_reqheight()}")
        self.root.update()
        x, y = trigger.winfo_rootx(), trigger.winfo_rooty()
        trigger.focus_force()
        with patch("shelf_menu.work_area", return_value=(0, 0, x + 1000, y + trigger.winfo_height())):
            trigger.event_generate("<Down>")
        self.root.update()
        self.assertTrue(menu.winfo_viewable())
        self.assert_dropdown_join(trigger, menu, below=False)
        first = menu.buttons["Reload"]
        second = menu.buttons["Verify all items"]
        self.assertIs(self.root.focus_get(), first)
        px, py = trigger.winfo_pointerxy()
        # Tk can send crossing and motion events as the popup appears under a still pointer.
        for sequence in ("<Enter>", "<Motion>", "<Leave>"):
            second.event_generate(sequence, rootx=px, rooty=py)
            self.root.update()
            self.assertIs(self.root.focus_get(), first)
        second.event_generate("<Motion>", rootx=px + 1, rooty=py)
        self.root.update()
        self.assertIs(self.root.focus_get(), second)
        lookup = self.ui.style.lookup
        self.assertEqual(lookup(second.cget("style"), "background", second.state()),
                         lookup("LanguageItem.TButton", "background", ("focus",)))
        second.event_generate("<Escape>")
        self.root.update()
        self.assertFalse(menu.winfo_viewable())
        self.assertTrue(trigger.instate(["!selected"]))
        self.assertIs(self.root.focus_get(), self.root)
        trigger.focus_set()
        self.root.update()
        self.press_key("Down", first)
        self.press_key("Tab", self.ui.tree)
        self.press_key("Shift-Tab", trigger)
        self.press_key("Down", first)
        self.press_key("Shift-Tab", self.ui.edit_button)

    def test_dropdowns_indicate_focus_with_fills(self):
        self.ui.options_button.invoke()
        language = self.ui.options.language_button
        self.root.update_idletasks()
        self.assertEqual(language.identify(0, 0), "Relf.languageField")
        palette = self.ui.palette
        for menu in (self.ui.more_menu, self.ui.options.language_menu):
            button = menu.master
            arrow_style = menu.arrow.cget("style")
            self.assertEqual(self.root.tk.splitlist(self.ui.style.lookup(arrow_style, "image")), ("RelfDropdownDown",))
            self.assertEqual(self.root.tk.splitlist(self.ui.style.lookup(arrow_style, "image", ("selected",))),
                             ("RelfDropdownUp",))
            style = button.cget("style")
            for state, fill in (((), palette.surface), (("focus",), palette.selection),
                                (("active",), palette.subtle), (("active", "pressed", "focus"), palette.selection),
                                (("disabled", "focus"), palette.subtle)):
                with self.subTest(style=style, state=state):
                    lookup = self.ui.style.lookup
                    self.assertEqual(lookup(style, "bordercolor", state), palette.line)
                    self.assertEqual(int(lookup(style, "borderwidth", state)), 1)
                    for option in ("background", "lightcolor", "darkcolor"):
                        self.assertEqual(lookup(style, option, state), fill)
                    self.assertEqual(lookup(arrow_style, "background", state), fill)

    def test_focus_outlines_follow_keyboard_and_mouse_input(self):
        self.root.deiconify()
        self.ui.open_options()
        options = self.ui.options
        self.root.update()
        choice = options.mode_buttons[self.ui.mode.get()]
        choice.focus_force()
        self.root.update()
        self.assertTrue(choice.instate(["focus", "selected", "!user1"]))

        choice.event_generate("<Tab>")
        self.root.update()
        focused = self.root.focus_get()
        self.assertIsNot(focused, choice)
        self.assertTrue(focused.instate(["focus", "user1"]))
        self.assertTrue(choice.instate(["!user1"]))

        # A widget that consumes the click must still clear the outline.
        focused.bind("<Button-1>", lambda _: "break")
        focused.event_generate("<Button-1>", x=5, y=5)
        self.root.update()
        self.assertIs(self.root.focus_get(), focused)
        self.assertTrue(focused.instate(["focus", "!user1"]))
        focused.event_generate("<KeyPress-Shift_L>")
        self.assertTrue(focused.instate(["!user1"]))
        focused.event_generate("<Shift-Tab>")
        self.root.update()
        self.assertIs(self.root.focus_get(), choice)
        self.assertTrue(choice.instate(["focus", "selected", "user1"]))

        trigger = options.language_button
        trigger.focus_set()
        self.root.update()
        trigger.event_generate("<Down>")
        self.root.update()
        menu = options.language_menu
        item = menu.focus_get()
        self.assertIs(item, menu.buttons[self.ui.language])
        self.assertTrue(item.instate(["focus", "user1"]))
        item.event_generate("<Escape>")
        self.root.update()
        self.assertIs(options.focus_get(), options)
        self.assertTrue(trigger.instate(["!focus", "!user1"]))
        trigger.event_generate("<Button-1>", x=5, y=5)
        self.root.update()
        self.assertTrue(trigger.instate(["focus", "!user1"]))

    def click_header(self, column, *, tree=None):
        tree = self.ui.tree if tree is None else tree
        x, y, width, _ = tree.bbox(tree.get_children()[0], column)
        point = {"x": x + width // 2, "y": y // 2}
        tree.event_generate("<ButtonPress-1>", **point)
        tree.event_generate("<ButtonRelease-1>", **point)
        self.root.update()

    def test_header_sort_defaults_to_category_and_survives_filtering(self):
        catalog = self.ui.catalog
        recipe = json.loads((catalog / "alpha.json").read_text())
        for app_id, name, category in (("alpha", "Zulu Tool", "Utilities"),
                                       ("beta", "bravo Tool", "audio"),
                                       ("gamma", "alpha Viewer", "Media")):
            (catalog / f"{app_id}.json").write_text(json.dumps({
                **recipe, "id": app_id, "name": name, "category": category,
            }))
        self.ui.reload()
        self.root.deiconify()
        self.root.update()
        tree = self.ui.tree
        alpha, beta, gamma = (str(catalog / f"{app_id}.json") for app_id in ("alpha", "beta", "gamma"))
        self.assertEqual(tree.get_children(), (beta, gamma, alpha))
        self.assertEqual(tree.heading("Category", "text"), "Category")
        self.assertEqual(tree.tk.splitlist(tree.heading("Category", "image")), ("RelfSortUp",))
        tree.selection_set(beta)
        self.click_header("Category")
        self.assertEqual(tree.get_children(), (alpha, gamma, beta))
        self.assertEqual(tree.tk.splitlist(tree.heading("Category", "image")), ("RelfSortDown",))
        self.click_header("Category")
        self.assertEqual(tree.get_children(), (beta, gamma, alpha))
        self.click_header("Name")
        self.assertEqual(tree.get_children(), (gamma, beta, alpha))
        self.assertEqual(tree.tk.splitlist(tree.heading("Category", "image")), ())
        self.assertEqual(tree.tk.splitlist(tree.heading("Name", "image")), ("RelfSortUp",))
        self.click_header("Name")
        self.assertEqual(tree.get_children(), (alpha, beta, gamma))
        self.ui.search.set("tool")
        self.assertEqual(tree.get_children(), (alpha, beta))
        self.ui.search.set("")
        self.assertEqual(tree.get_children(), (alpha, beta, gamma))
        self.assertEqual(tree.selection(), (beta,))

    def test_status_header_sorts_and_reorders_after_an_operation(self):
        self.root.deiconify()
        self.root.update()
        tree = self.ui.tree
        alpha, beta = self.keys
        self.ui.start("verify", key=alpha)
        self.wait_until_idle()
        self.assertEqual(tree.set(alpha, "Status"), "Repair needed")
        self.click_header("Status")
        self.assertEqual(tree.get_children(), (alpha, beta))
        self.click_header("Status")
        self.assertEqual(tree.get_children(), (beta, alpha))
        with patch("shelf_window.prepare_fetch", return_value=Result("Updated")):
            self.ui.start("fetch", key=alpha)
            self.wait_until_idle()
        self.assertEqual(tree.set(alpha, "Status"), "Updated")
        self.assertEqual(tree.get_children(), (alpha, beta))

    def test_header_menu_hides_and_restores_a_column_even_in_an_empty_view(self):
        self.root.deiconify()
        self.root.update()
        tree, menu = self.ui.tree, self.ui.column_menu
        columns = tree["columns"]
        tree.selection_set(self.keys[1])
        tree.event_generate("<ButtonPress-3>", x=15, y=5, time=1000)
        tree.event_generate("<ButtonRelease-3>", x=15, y=5, time=1030)
        self.root.update()
        self.assertTrue(menu.winfo_viewable())
        self.assertFalse(self.ui.app_menu.winfo_viewable())
        self.assertEqual(tuple(menu.buttons), ("Item icon", *columns))
        self.assertTrue(menu.buttons["Item icon"].instate(["!selected", "!disabled"]))
        for name in columns:
            self.assertTrue(menu.buttons[name].instate(["selected"]))
        category = menu.buttons["Category"]
        category.invoke()
        self.root.update()
        self.assertEqual(tree["displaycolumns"], tuple(col for col in columns if col != "Category"))
        self.assertEqual(tree.selection(), (self.keys[1],))
        self.assertEqual(tree.rows[self.keys[1]][columns.index("Category")], "Uncategorized")
        self.ui.search.set("uncategorized")
        self.assertEqual(tree.get_children(), self.keys)
        self.ui.search.set("no matches")
        self.assertEqual(tree.get_children(), ())
        menu.dismiss()
        self.root.update()
        tree.event_generate("<ButtonPress-3>", x=15, y=5, time=3000)
        tree.event_generate("<ButtonRelease-3>", x=15, y=5, time=3030)
        self.root.update()
        self.assertTrue(menu.winfo_viewable())
        self.assertTrue(category.instate(["!selected"]))
        category.invoke()
        self.assertEqual(tree["displaycolumns"], columns)

    def test_app_icons_toggle_preserves_filtered_rows_and_survives_restart(self):
        self.root.geometry("760x430")
        self.root.deiconify()
        tree = self.ui.tree
        self.ui.column_menu.buttons["Source"].invoke()
        columns = tree["displaycolumns"]
        self.ui.search.set("beta")
        key = self.keys[1]
        self.ui.options_button.invoke()
        settings = self.ui.options
        checkbuttons = [widget.cget("text") for widget in descendants(settings) if isinstance(widget, ttk.Checkbutton)]
        self.assertNotIn(tr("Show item icons"), checkbuttons)
        settings.destroy()
        icon_column = self.ui.column_menu.buttons["Item icon"]
        self.root.update()
        self.assertTrue(icon_column.instate(["!selected"]))
        self.assertEqual(tree.bbox(key, "Name")[0], 0)

        icon_column.invoke()
        self.root.update()
        self.assertTrue(icon_column.instate(["selected"]))
        self.assertTrue(self.ui.show_app_icons.get())
        self.assertEqual(tree.get_children(), (key,))
        self.assertEqual(tree.selection(), (key,))
        self.assertEqual(tree["displaycolumns"], columns)
        self.assertEqual(tree.heading("#0", "text"), "")
        self.assertEqual(tree.tk.splitlist(tree.heading("#0", "image")), (str(self.ui.app_column_icon),))
        for name in tree["columns"]:
            self.assertEqual(str(tree.heading(name, "anchor")), "center")
            self.assertEqual(str(tree.column(name, "anchor")), "center")
        x, _, width, _ = tree.bbox(key, "#0")
        self.assertEqual(x, 0)
        self.assertGreater(width, 0)
        self.assertEqual(tree.bbox(key, "Name")[0], width)
        self.assertEqual(tree.xview(), (0.0, 1.0))
        x, _, width, _ = tree.bbox(key, columns[-1])
        self.assertEqual(x + width, tree.winfo_width())

        self.ui.search.set("")
        self.assertEqual(tree.get_children(), self.keys)
        self.assertEqual(tree.selection(), (key,))
        for row in self.keys:
            image, = tree.item(row, "image")
            self.assertIn(image, self.root.image_names())
            self.assertGreater(self.root.tk.call("image", "width", image), 0)

        second = tk.Toplevel(self.root)
        self.addCleanup(second.destroy)
        reopened = ShelfWindow(second, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
        restored_column = reopened.column_menu.buttons["Item icon"]
        self.assertTrue(restored_column.instate(["selected"]))
        self.assertIn(reopened.tree.item(key, "image")[0], self.root.image_names())
        restored_column.invoke()
        self.root.update()
        self.assertFalse(reopened.show_app_icons.get())
        self.assertTrue(restored_column.instate(["!selected", "!disabled"]))
        self.assertEqual(reopened.tree.bbox(key, "Name")[0], 0)
        self.assertEqual(reopened.tree["displaycolumns"], columns)

    def test_app_icon_column_uses_the_heading_icon_for_missing_icons(self):
        local_icon = tk.PhotoImage(master=self.root, width=16, height=16)
        data = local_icon.tk.call(str(local_icon), "data", "-format", "png")
        self.ui.show_app_icons.set(True)
        with patch("shelf_app_icons.load_app_icon", side_effect=(None, data)):
            self.ui.change_app_icons()
            self.wait_for(lambda: not self.ui.icon_requests)
        tree = self.ui.tree
        for mode, language in (("Light", "en"), ("Dark", "fr")):
            with self.subTest(mode=mode, language=language):
                self.ui.mode.set(mode)
                self.ui.refresh_theme()
                self.ui.change_language(language)
                self.root.update_idletasks()
                self.assertEqual(tree.heading("#0", "text"), "")
                image, = tree.tk.splitlist(tree.heading("#0", "image"))
                self.assertIn(image, self.root.image_names())
                self.assertEqual(tree.item(self.keys[0], "image"), (image,))
                self.assertEqual(tree.item(self.keys[1], "image"), (str(self.ui.app_images[self.keys[1]]),))
                self.assertEqual(self.ui.app_images[self.keys[1]].data(format="png"), data)
                self.assertEqual(tree.heading("Name", "text"), tr("Name"))
                self.assertEqual(tree.set(self.keys[0], "Name"), "alpha")
                self.assertEqual(tree.item(self.keys[0], "text"), "")

    @unittest.skipUnless(sys.platform == "win32", "Executable icons require Windows")
    def test_zip_app_icons_use_a_shallow_executable_and_skip_missing_icons(self):
        key, local_key = self.keys
        job = self.ui.jobs[key]
        root = job.cache_root(self.dest)
        release = "1" * 32
        folder = root / "releases" / release
        folder.mkdir(parents=True)
        archive = folder / "bundle.ZIP"
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("nested/bin/helper.exe", b"helper")
            package.writestr("app/empty.exe", b"no icon")
            package.write(sys.executable, "app/main.EXE")
        (root / "current.json").write_text(json.dumps({
            "version": "1", "release": release, "archive": archive.name,
            "sha256": {archive.name: hashlib.sha256(archive.read_bytes()).hexdigest()},
        }))
        Path(local_key).write_text(json.dumps({"id": "local", "local_path": str(archive)}))
        from shelf_app_icons import _executable_icon
        data = _executable_icon(Path(sys.executable))
        self.assertIsNotNone(data)
        expected = tk.PhotoImage(master=self.root, data=data, format="png")
        self.ui.show_app_icons.set(True)
        with patch("shelf_app_icons._executable_icon", wraps=_executable_icon) as extract:
            self.ui.reload()
            self.wait_for(lambda: not self.ui.icon_requests)
            self.ui.reload()
            self.wait_for(lambda: not self.ui.icon_requests)
        self.assertEqual(extract.call_count, 2)
        for item in (key, local_key):
            icon = self.ui.app_images[item]
            self.assertEqual(icon.data(format="png"), expected.data(format="png"))
            self.assertEqual(self.ui.tree.item(item, "image"), (str(icon),))
        self.assertFalse(any(call.args[0].exists() for call in extract.call_args_list))

    @unittest.skipUnless(sys.platform == "win32", "Executable icons require Windows")
    def test_catalog_icon_prefers_configured_executables_and_falls_back_to_installer(self):
        key = self.keys[0]
        recipe_path = Path(key)
        installed = self.dest.parent / "app.exe"
        installed.touch()
        icon_exe = self.dest.parent / "icon.exe"
        icon_exe.touch()
        recipe = json.loads(recipe_path.read_text())
        recipe_path.write_text(json.dumps({**recipe, "running_exe": str(installed), "icon_exe": str(icon_exe)}))
        self.ui.reload()
        root = self.ui.jobs[key].cache_root(self.dest)
        release = "1" * 32
        installer = root / "releases" / release / "setup.exe"
        installer.parent.mkdir(parents=True)
        installer.touch()
        (root / "current.json").write_text(json.dumps({
            "version": "1", "release": release, "archive": installer.name,
            "sha256": {installer.name: hashlib.sha256(b"").hexdigest()},
        }))

        artwork = tk.PhotoImage(master=self.root, width=16, height=16)
        icons = {}
        for executable, color in ((icon_exe, "#56eb34"), (installed, "#eb3456"), (installer, "#3456eb")):
            artwork.put(color, to=(0, 0, 16, 16))
            icons[executable] = artwork.data(format="png")
        self.ui.show_app_icons.set(True)
        with patch("shelf_app_icons.file_icon", side_effect=lambda path, _: icons[path]):
            for expected in icons:
                self.ui.reload()
                self.wait_for(lambda: not self.ui.icon_requests)
                icon = self.ui.app_images[key]
                self.assertEqual(icon.data(format="png"), icons[expected])
                self.assertEqual(self.ui.tree.item(key, "image"), (str(icon),))
                expected.unlink()

    def test_catalog_icon_supplies_artwork_for_an_app_without_an_embedded_icon(self):
        key, other = self.keys
        folder = self.ui.catalog / "icons"
        folder.mkdir()
        icon = tk.PhotoImage(master=self.root, width=16, height=16)
        icon.put("#eb3456", to=(0, 0, 16, 16))
        icon.write(str(folder / (Path(key).stem + ".png")), format="png")
        (folder / (Path(other).stem + ".png")).write_bytes(b"incomplete PNG")
        self.ui.show_app_icons.set(True)
        self.ui.reload()
        self.wait_for(lambda: not self.ui.icon_requests)
        self.assertEqual(self.ui.app_images[key].get(0, 0), (235, 52, 86))
        self.assertEqual(self.ui.tree.item(key, "image"), (str(self.ui.app_images[key]),))
        self.assertEqual(self.ui.tree.item(other, "image"), (str(self.ui.app_column_icon),))

    @unittest.skipUnless(sys.platform == "win32", "Windows icon resources")
    def test_zip_supplies_packaged_ico_without_an_executable(self):
        from shelf_app_icons import _executable_icon, _zip_icon
        source = Path(__file__).parent / "assets" / "relf.ico"
        archive = self.ui.catalog / "scripts.zip"
        with zipfile.ZipFile(archive, "w") as package:
            package.write(source, "resources/app.ico")
            package.writestr("start.cmd", "echo ready")
        self.assertEqual(_zip_icon(archive), _executable_icon(source))

    def test_iso_recipes_show_disc_icons_before_download(self):
        for key, source in zip(self.keys, (
                {"page": "https://publisher.example", "version_pattern": "(1)",
                 "download": "https://publisher.example/install-{version}.ISO"},
                {"github": "owner/project", "asset_pattern": "live-*.iso"})):
            path = Path(key)
            path.write_text(json.dumps({"id": path.stem, **source}))
        self.ui.reload()
        self.ui.column_menu.buttons["Item icon"].invoke()
        self.wait_for(lambda: not self.ui.icon_requests)

        for key in self.keys:
            icon = self.ui.app_images[key]
            self.assertIsNotNone(icon)
            self.assertEqual(self.ui.tree.item(key, "image"), (str(icon),))
            self.assertEqual((icon.width(), icon.height()), (16, 16))
            self.assertTrue(icon.transparency_get(8, 8))
            self.assertFalse(icon.transparency_get(3, 8))

    def test_store_installer_logo_uses_product_id_and_survives_offline_reload(self):
        key = self.keys[0]
        path = Path(key)
        recipe = json.loads(path.read_text())
        product = "9P4CLT2RJ1RS"
        recipe["download"] = f"https://get.microsoft.com/installer/download/{product}"
        path.write_text(json.dumps(recipe))
        self.ui.reload()
        photo = tk.PhotoImage(master=self.root, width=16, height=16)
        photo.put("#ff9900", to=(0, 0, 16, 16))
        png = photo.tk.call(str(photo), "data", "-format", "png")
        images = [{"ImagePurpose": "Screenshot", "Uri": "//store-images.s-microsoft.com/image/screen"},
                  {"ImagePurpose": "Logo", "Uri": "//store-images.s-microsoft.com/image/bee"}]
        catalog = {"Product": {"LocalizedProperties": [{"Images": images}]}}
        with patch("shelf_app_icons.read_page", return_value=json.dumps(catalog)) as lookup, \
             patch("shelf_app_icons.open_url", return_value=io.BytesIO(png)) as download:
            self.ui.show_app_icons.set(True)
            self.ui.change_app_icons()
            until = monotonic() + 5
            while self.ui.store_icon_queue and monotonic() < until:
                self.root.update()
                sleep(0.01)
            self.assertFalse(self.ui.store_icon_queue)
            self.assertEqual(self.ui.app_images[key].get(8, 8), (255, 153, 0))
            self.ui.reload()
            self.assertEqual(self.ui.app_images[key].get(8, 8), (255, 153, 0))
            self.assertEqual(self.ui.tree.item(key, "image"), (str(self.ui.app_images[key]),))
            lookup.assert_called_once_with(
                f"https://displaycatalog.mp.microsoft.com/v7.0/products/{product}?market=US&languages=en-US")
            download.assert_called_once_with("https://store-images.s-microsoft.com/image/bee?w=16&h=16&format=png")

    def test_icon_column_supports_row_context_menu_and_double_click(self):
        self.root.deiconify()
        self.ui.column_menu.buttons["Item icon"].invoke()
        self.root.update()
        tree = self.ui.tree
        key = self.keys[1]
        left, top, width, height = tree.bbox(key, "#0")
        x, y = left + width // 2, top + height // 2
        self.assertEqual(tree.identify_region(x, y), "tree")
        with patch.object(self.ui.app_menu, "popup") as popup:
            tree.event_generate("<Button-3>", x=x, y=y)
            popup.assert_called_once()
        self.assertEqual(self.ui.app_menu_key, key)
        self.assertEqual(tree.selection(), (key,))
        tree.selection_set(self.keys[0])
        with patch.object(self.ui, "open_editor") as edit:
            for timestamp in (1000, 1070):
                tree.event_generate("<ButtonPress-1>", x=x, y=y, time=timestamp)
                tree.event_generate("<ButtonRelease-1>", x=x, y=y, time=timestamp + 20)
            edit.assert_called_once_with(Path(key))

    def assert_columns_fill_table(self, tree):
        self.root.update()
        self.assertEqual(tree.xview(), (0.0, 1.0))
        self.assertEqual(right_edge(tree), right_edge(tree.master) - 1)
        columns = tree["displaycolumns"]
        key = tree.get_children()[0]
        self.assertEqual(tree.bbox(key, columns[0])[0], 0)
        x, _, width, _ = tree.bbox(key, columns[-1])
        self.assertEqual(x + width, tree.winfo_width())
        bars = (child for child in tree.master.winfo_children() if isinstance(child, ttk.Scrollbar))
        self.assertFalse(any(bar.winfo_ismapped() for bar in bars))

    def test_divider_drag_and_autofit_survive_switching_pages(self):
        ui = self.ui
        self.root.geometry("1150x680")
        self.root.deiconify()
        self.root.update()
        tree = ui.tree

        def divider(column):
            return next(x for x in range(tree.winfo_width()) if tree.identify_region(x, 10) == "separator"
                        and tree.column(tree.identify_column(x), "id") == column)

        def drag(column, distance, timestamp):
            x = divider(column)
            tree.event_generate("<ButtonPress-1>", x=x, y=10, time=timestamp)
            tree.event_generate("<B1-Motion>", x=x + distance, y=10, time=timestamp + 20)
            tree.event_generate("<ButtonRelease-1>", x=x + distance, y=10, time=timestamp + 40)
            self.root.update()

        def width():
            return tree.column("Name", "width")

        before = width()
        drag("Name", 48, 1000)
        tracked = width()
        self.assertGreater(tracked, before + 40)
        ui.select_view("local")
        self.root.update()
        self.assertEqual(width(), tracked)
        ui.select_view("checklist")
        self.root.update()
        before = width()
        drag("Name", -68, 2000)
        checklist = width()
        self.assertLess(checklist, before - 60)
        ui.select_view("all")
        self.root.update()
        self.assertEqual(width(), tracked)
        ui.select_view("checklist")
        self.root.update()
        self.assertEqual(width(), checklist)
        ui.select_view("all")
        self.root.update()
        ui.search.set("alpha")
        tree.set_values(self.keys[1], ("Hidden long name " * 10, "", "", "", "", ""))
        label = "A column value wider than its heading"
        tree.set_values(self.keys[0], (label, "", "", "", "", ""))
        x = divider("Name")
        for timestamp in (3000, 3070):
            tree.event_generate("<ButtonPress-1>", x=x, y=10, time=timestamp)
            tree.event_generate("<ButtonRelease-1>", x=x, y=10, time=timestamp + 20)
        self.root.update()
        fitted = tree.measure(tree.row_font, label) + tree.cell_insets
        self.assertEqual(width(), fitted)
        self.assertIsNone(ui.editor)
        ui.select_view("checklist")
        ui.select_view("all")
        self.root.update()
        self.assertEqual(width(), fitted)
        second = tk.Toplevel(self.root)
        self.addCleanup(second.destroy)
        reopened = ShelfWindow(second, ui.catalog, self.dest, ui.targets, appearance_file=self.appearance)
        # Tk redistributes column widths to fit each window's viewport.
        self.assertEqual(reopened.saved_widths, ui.saved_widths)
        self.assertIn("Name", reopened.saved_widths["tracked"])
        self.assertIn("Name", reopened.saved_widths["checklist"])

        drag("Name", -width(), 4000)
        self.assertEqual(width(), 80)

    def test_visible_columns_fill_table_after_hiding_and_resizing(self):
        self.root.geometry("1120x680")
        self.root.deiconify()
        self.root.update()
        tree = self.ui.tree
        buttons = self.ui.column_menu.buttons
        buttons["Source"].invoke()
        buttons["Status"].invoke()
        self.assert_columns_fill_table(tree)
        for name in ("Category", "Local version", "Available version"):
            buttons[name].invoke()
        self.assert_columns_fill_table(tree)
        self.root.geometry("960x540")
        self.assert_columns_fill_table(tree)
        buttons["Category"].invoke()
        self.assert_columns_fill_table(tree)

    def test_all_columns_fit_in_a_narrow_window(self):
        self.root.geometry("760x430")
        self.root.deiconify()
        tree = self.ui.tree
        self.assert_columns_fill_table(tree)
        self.ui.change_language("fr")
        buttons = self.ui.column_menu.buttons
        buttons["Source"].invoke()
        buttons["Source"].invoke()
        self.assert_columns_fill_table(tree)
        # A vertical scrollbar takes width away from these same columns.
        for _ in range(40):
            tree.insert("", "end")
        bar = self.assert_scrollbar_visible(tree, True)
        self.assertEqual(right_edge(tree), bar.winfo_rootx())
        self.assertEqual(tree.xview(), (0.0, 1.0))

    def test_app_list_expands_old_narrow_columns_and_scrolls_when_needed(self):
        widths = dict.fromkeys(self.ui.tree["columns"], 37)
        self.ui.widths_file.parent.mkdir(exist_ok=True)
        self.ui.widths_file.write_text(json.dumps({"tracked": widths}), encoding="utf-8")
        window = tk.Toplevel(self.root)
        self.addCleanup(window.destroy)
        ui = ShelfWindow(window, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
        window.geometry("760x430")
        self.root.update()
        ui.panes.sash_place(0, 310, 0)
        tree = ui.tree
        for _ in range(40):
            tree.insert("", "end")
        bar = self.assert_scrollbar_visible(tree, True, orient="horizontal")
        for name in tree["displaycolumns"]:
            self.assertGreaterEqual(tree.column(name, "width"), 80)
        row = tree.get_children()[0]
        values = list(tree.rows[row])
        values[2:4] = "12.34.5", "12.35.0"
        tree.set_values(row, values)
        self.assertEqual(tree.set(row, "Local version"), "12.34.5")
        self.assertEqual(tree.set(row, "Available version"), "12.35.0")
        self.assertLessEqual(bar.winfo_rooty() + bar.winfo_height(),
                             ui.table_area.winfo_rooty() + ui.table_area.winfo_height())
        tree.focus_force()
        self.root.update()
        self.press_key("Right", tree)
        self.assertGreater(tree.xview()[0], 0)
        self.press_key("Left", tree)
        self.assertEqual(tree.xview()[0], 0)
        tree.xview_moveto(1)
        self.root.update()
        self.assertGreater(tree.xview()[0], 0)
        self.assertEqual(tree.xview()[1], 1)
        window.geometry("1120x680")
        self.assert_scrollbar_visible(tree, False, orient="horizontal")

    def test_clipped_catalog_text_refits_and_full_values_remain_searchable(self):
        ui = self.ui
        path = Path(self.keys[0])
        name = "Desktop application with a searchable suffix"
        category = "Long category name " * 5 + "Utilities"
        data = {**json.loads(path.read_text()), "name": name, "category": category}
        path.write_text(json.dumps(data))
        ui.reload()
        self.root.geometry("760x430")
        self.root.deiconify()
        self.root.update()

        tree = ui.tree
        self.assertTrue(tree.set(str(path), "Name").endswith("..."))
        self.assertTrue(ui.category_list.set("category:" + category, "name").endswith("..."))
        ui.search.set("searchable suffix")
        self.assertEqual(tree.get_children(), (str(path),))
        for column in tree["columns"][1:]:
            ui.column_menu.buttons[column].invoke()
        self.root.geometry("1120x680")
        self.root.update()
        self.assertEqual(tree.set(str(path), "Name"), name)
        self.assertEqual(ui.name(str(path)), name)

    def test_names_still_fit_after_minimize_and_restore(self):
        ui = self.ui
        name = "Open the advanced mouse settings"
        checklist = ui.catalog / "mouse.json"
        checklist.write_text(json.dumps({"id": "mouse", "type": "checklist", "name": name,
                                         "steps": [{"label": name, "description": name, "powershell": "unused"}]}))
        app = Path(self.keys[0])
        app.write_text(json.dumps({**json.loads(app.read_text()), "name": name}))
        ui.reload()
        self.root.geometry("1120x680")
        self.root.deiconify()
        self.root.update()
        for column in ui.tree["columns"][1:]:
            ui.column_menu.buttons[column].invoke()
        for view, path in (("checklist", checklist), ("all", app)):
            with self.subTest(view=view):
                ui.select_view(view)
                self.root.update()
                self.assertEqual(ui.tree.set(str(path), "Name"), name)
                self.root.iconify()
                self.root.update()
                self.root.deiconify()
                self.root.update()
                self.assertEqual(ui.tree.set(str(path), "Name"), name)

    @unittest.skipUnless(sys.platform == "win32", "Windows restore presentation")
    def test_restore_paints_page_before_revealing_window(self):
        from shelf_paint import map_staged_window, show_window, stage_window

        root = self.root
        stage_window(root)
        map_staged_window(root)
        show_window(root)
        widgets = (self.ui.tree, self.ui.title_label, self.ui.sidebar)
        painted = set()
        for widget in widgets:
            widget.bind("<Expose>", lambda event: painted.add((event.widget, root.attributes("-alpha"))), add="+")
        for state in ("normal", "zoomed"):
            with self.subTest(state=state):
                root.state(state)
                root.update()
                root.iconify()
                root.update()
                self.assertEqual(root.attributes("-alpha"), 0)
                painted.clear()
                root.deiconify()
                root.update()
                self.assertTrue(all((widget, 0.0) in painted for widget in widgets))
                self.assertEqual(root.attributes("-alpha"), 1)

    @unittest.skipUnless(sys.platform == "win32", "Windows caption presentation")
    def test_native_window_commands_paint_before_revealing_restored_window(self):
        argv = ["Relf", "--recipes", str(self.ui.catalog), "--dest", str(self.dest)]
        dwm = ctypes.windll.dwmapi
        post = ctypes.windll.user32.PostMessageW
        post.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        ui = None

        def remember_window(window):
            nonlocal ui
            ui = window

        def check(root):
            try:
                root.update()
                frame = wintypes.HWND(int(root.frame(), 0))
                opacity = wintypes.BYTE()

                def native_opacity():
                    self.assertTrue(ctypes.windll.user32.GetLayeredWindowAttributes(
                        frame, None, ctypes.byref(opacity), None))
                    return opacity.value

                self.assertEqual(native_opacity(), 255)
                widgets = (ui.tree, ui.title_label, ui.sidebar)
                painted = set()
                for widget in widgets:
                    widget.bind("<Expose>", lambda event: painted.add(
                        (event.widget, root.attributes("-alpha"))), add="+")
                with patch.object(dwm, "DwmSetWindowAttribute", wraps=dwm.DwmSetWindowAttribute) as set_attribute:
                    def run_command(command, state):
                        with self.subTest(state=state):
                            self.assertTrue(post(frame, 0x0112, command, 0))  # WM_SYSCOMMAND
                            root.update()
                            self.assertEqual(root.state(), state)
                            self.assertEqual(root.attributes("-alpha"), 0 if state == "iconic" else 1)
                            self.assertEqual(native_cloak_state(root), 0)
                            self.assertEqual(native_opacity(), 0 if state == "iconic" else 255)

                    for _ in range(2):
                        run_command(0xF030, "zoomed")
                        run_command(0xF120, "normal")
                    for state in ("normal", "zoomed"):
                        if state == "zoomed":
                            run_command(0xF030, "zoomed")  # SC_MAXIMIZE
                        run_command(0xF020, "iconic")  # SC_MINIMIZE
                        painted.clear()
                        run_command(0xF120, state)  # SC_RESTORE
                        with self.subTest(restored=state):
                            self.assertTrue(all((widget, 0.0) in painted for widget in widgets), painted)
                    run_command(0xF120, "normal")
                    set_attribute.assert_not_called()
            finally:
                root.destroy()

        with (patch.object(sys, "argv", argv), patch("shelf_window.preference_path", return_value=self.appearance),
              patch.object(ShelfWindow, "start_relf_update_checks", remember_window),
              patch("shelf_window.finish_relaunch"),
              patch.object(tk.Tk, "mainloop", check)):
            main()

    def test_resizing_skips_writes_for_rows_that_still_fit(self):
        self.root.geometry("1120x680")
        self.root.deiconify()
        self.root.update()
        tree = self.ui.tree
        first, second = self.keys
        for column in tree["columns"][1:]:
            self.ui.column_menu.buttons[column].invoke()
        short = ("A", "B", "C", "D", "E", "F")
        tree.set_values(first, short)
        tree.set_values(second, ("Windows configuration " * 30, *short[1:]))
        self.root.update()
        old = tree.set(second, "Name")
        with patch.object(tree, "item", wraps=tree.item) as item:
            self.root.geometry("800x600")
            self.root.update()
        writes = {call.args[0] for call in item.call_args_list if "values" in call.kwargs}
        self.assertEqual(writes, {second})
        self.assertLess(len(tree.set(second, "Name")), len(old))

    def test_hover_reveals_only_clipped_text_in_the_displayed_column(self):
        self.root.geometry("760x430")
        self.root.deiconify()
        tree = self.ui.tree
        tree.configure(displaycolumns=("Status", "Name"))
        self.root.update()
        row = self.keys[0]
        name = "Very long application name " * 10
        values = list(tree.rows[row])
        values[tree["columns"].index("Name")] = name
        tree.set_values(row, values)
        caption = "A very long heading " * 10
        tree.set_caption("Name", caption, image="RelfSortUp")
        x, y, width, height = tree.bbox(row, "Name")
        x += width // 2
        self.assertEqual(tree.clipped_text_at(x, 5), caption)
        y += height // 2
        pointer = (tree.winfo_rootx() + x, tree.winfo_rooty() + y)
        with patch.object(tree, "winfo_pointerxy", return_value=pointer):
            tree.event_generate("<Motion>", x=x, y=y)
            self.root.after(650, self.root.quit)
            self.root.mainloop()
        tips = [w for w in self.root.winfo_children()
                if isinstance(w, ttk.Label) and w.winfo_ismapped()]
        self.assertEqual([w["text"] for w in tips], [name])
        tree.event_generate("<Leave>")
        self.assertFalse(tips[0].winfo_exists())
        values[tree["columns"].index("Name")] = "Done..."
        tree.set_values(row, values)
        self.assertIsNone(tree.clipped_text_at(x, y))

    def test_last_visible_column_can_restore_others_after_restart(self):
        tree = self.ui.tree
        columns = tree["columns"]
        for name in columns[:-1]:
            self.ui.column_menu.buttons[name].invoke()
        self.assertEqual(tree["displaycolumns"], ("Source",))

        # Older releases persisted the Name column as "App name".
        prefs = self.ui.columns_file
        prefs.write_text(prefs.read_text(encoding="utf-8").replace("Name\n", "App name\n"), encoding="utf-8")
        second = tk.Toplevel(self.root)
        self.addCleanup(second.destroy)
        reopened = ShelfWindow(second, self.ui.catalog, self.dest, self.ui.targets,
                               appearance_file=self.appearance)
        second.geometry("1120x680")
        self.assertEqual(reopened.tree["displaycolumns"], ("Source",))
        self.assert_columns_fill_table(reopened.tree)
        buttons = reopened.column_menu.buttons
        self.assertTrue(buttons["Source"].instate(["selected", "disabled"]))
        buttons["Item icon"].invoke()
        self.assertTrue(buttons["Item icon"].instate(["selected", "!disabled"]))
        self.assertTrue(buttons["Source"].instate(["selected", "disabled"]))
        buttons["Source"].invoke()
        self.assertEqual(reopened.tree["displaycolumns"], ("Source",))
        buttons["Item icon"].invoke()
        buttons["Name"].invoke()
        self.assertEqual(reopened.tree["displaycolumns"], ("Name", "Source"))
        self.assertTrue(buttons["Source"].instate(["!disabled"]))
        self.assert_columns_fill_table(reopened.tree)
        for name in columns[1:-1]:
            buttons[name].invoke()
        self.assert_columns_fill_table(reopened.tree)

    def test_page_title_already_fits_when_a_view_is_clicked(self):
        self.root.deiconify()
        title = self.ui.title_label
        for language, geometry in (("en", "1120x680"), ("es", "760x430")):
            self.root.geometry(geometry)
            self.ui.change_language(language)
            self.ui.nav_buttons["all"].invoke()
            self.root.update()
            for view in ("attention", "progress", "updates", "all"):
                with self.subTest(language=language, view=view):
                    width, height = title.winfo_width(), title.winfo_height()
                    button = self.ui.nav_buttons[view]
                    button.invoke()
                    self.assertEqual(title.full_text, self.ui.view_title(view))
                    displayed = title.cget("text")
                    if displayed != title.full_text:
                        self.assertTrue(displayed.endswith("..."))
                        self.assertTrue(title.full_text.startswith(displayed[:-3]))
                    self.assertEqual(title.master.winfo_height(), title.winfo_reqheight())
                    self.root.update_idletasks()
                    self.assertEqual((title.winfo_width(), title.winfo_height()), (width, height))

    def test_category_header_stays_one_line_when_resized(self):
        category = "OS Setup and Recovery"
        path = Path(self.keys[0])
        recipe = json.loads(path.read_text())
        path.write_text(json.dumps({**recipe, "category": category}))
        self.ui.reload()
        self.root.deiconify()
        self.ui.select_view(f"category:{category}")
        title = self.ui.title_label
        for width in (1400, 760, 1400):
            self.root.geometry(f"{width}x680")
            self.root.update()
            if width == 760:
                self.assertTrue(title.cget("text").endswith("..."))
                self.assertEqual(title.master.winfo_height(), full_height)
            else:
                self.assertEqual(title.cget("text"), category)
                full_height = title.master.winfo_height()

    def test_sidebar_toggle_sits_beside_options_and_stacks_above_when_collapsed(self):
        self.add_setup_checklist()
        self.root.deiconify()
        options = self.ui.options_button
        toggle = self.ui.sidebar_toggle
        all_apps = self.ui.nav_buttons["all"]
        rail = self.ui.sidebar
        nav = (*self.ui.nav_buttons.values(), self.ui.categories_button)

        def icon_left(button):
            center_y = button.winfo_height() // 2
            label_x = next(x for x in range(button.winfo_width()) if button.identify(x, center_y) == "label")
            return button.winfo_rootx() - rail.winfo_rootx() + label_x

        for mode, geometry in (("Light", "760x430"), ("Dark", "1120x680")):
            with self.subTest(mode=mode, geometry=geometry):
                self.ui.mode.set(mode)
                self.ui.refresh_theme()
                self.root.geometry(geometry)
                self.root.update()
                inset = options.winfo_rootx() - rail.winfo_rootx()
                self.assertGreater(inset, 0)
                for button in nav:
                    if button.winfo_viewable():
                        self.assertEqual(button.winfo_rootx() - rail.winfo_rootx(), inset)
                        self.assertEqual(right_edge(rail) - right_edge(button), inset)
                self.assertEqual(right_edge(rail) - right_edge(toggle), inset)
                self.assertEqual(toggle.winfo_rootx() - right_edge(options), 8)
                left, _, right, _ = options["padding"]
                self.assertEqual(left, right)
                self.assertEqual(toggle.winfo_rooty(), options.winfo_rooty())
                self.assertEqual(options.winfo_height(), all_apps.winfo_height())
                self.assertIn(options.cget("image")[0], self.root.image_names())
                expanded = (options.winfo_geometry(), toggle.winfo_geometry())
                icon_positions = {button: icon_left(button) for button in (*nav, options) if button.winfo_viewable()}

                toggle.invoke()
                self.root.update()
                collapsed_toggle_width = toggle.winfo_width()
                for button, expected in icon_positions.items():
                    self.assertEqual(icon_left(button), expected, button["text"])
                self.assertEqual(toggle.winfo_rootx(), options.winfo_rootx())
                self.assertEqual(right_edge(toggle), right_edge(options))
                self.assertEqual(right_edge(rail) - right_edge(options),
                                 options.winfo_rootx() - rail.winfo_rootx())
                gap = options.winfo_rooty() - (toggle.winfo_rooty() + toggle.winfo_height())
                checklist = self.ui.nav_buttons["checklist"]
                nav_gap = all_apps.winfo_rooty() - (checklist.winfo_rooty() + checklist.winfo_height())
                self.assertEqual(gap, nav_gap)

                toggle.invoke()
                self.root.update()
                self.assertEqual((options.winfo_geometry(), toggle.winfo_geometry()), expanded)
                self.assertEqual(toggle.winfo_width(), collapsed_toggle_width)

    @unittest.skipUnless(sys.platform == "win32", "Windows sidebar presentation")
    def test_sidebar_toggle_reveals_only_the_finished_layout(self):
        self.add_setup_checklist()
        ui = self.ui
        self.root.deiconify()
        self.root.geometry("1120x680")
        self.root.update()
        expanded_width = ui.sidebar.winfo_width()
        revealed = []

        def reveal(_):
            buttons = (ui.options_button, ui.categories_button, ui.nav_buttons["all"], ui.nav_buttons["checklist"])
            revealed.append((ui.sidebar.winfo_width(), [str(button["compound"]) for button in buttons]))

        with (patch("shelf_paint._cover_client", return_value=1),
              patch("shelf_paint._user.DestroyWindow", side_effect=reveal)):
            ui.sidebar_toggle.invoke()
            compact_width = ui.sidebar.winfo_reqwidth()
            ui.sidebar_toggle.invoke()

        self.assertLess(compact_width, expanded_width)
        self.assertEqual(revealed, [(compact_width, ["image"] * 4), (expanded_width, ["left"] * 4)])

    def test_compact_category_arrows_scroll_when_icons_overflow(self):
        ui = self.ui
        listing = ui.category_list
        up, down = ui.category_scroll_arrows
        self.root.deiconify()
        self.root.update()
        ui.sidebar_toggle.invoke()
        self.root.update()
        self.assertFalse(up.winfo_viewable() or down.winfo_viewable())

        recipe = json.loads(Path(self.keys[0]).read_text())
        for number in range(8):
            recipe.update(id=f"tool-{number}", category=f"Group {number:02}")
            (ui.catalog / f"tool-{number}.json").write_text(json.dumps(recipe))
        ui.reload()
        self.root.geometry("1120x430")
        self.root.update()
        rail_width = ui.sidebar.winfo_width()
        self.assertFalse(ui.category_scrollbar.winfo_viewable())
        self.assertTrue(up.winfo_viewable() and down.winfo_viewable())
        self.assertLessEqual(up.winfo_rooty() + up.winfo_height(), listing.winfo_rooty())
        self.assertLessEqual(listing.winfo_rooty() + listing.winfo_height(), down.winfo_rooty())
        self.assertTrue(up.instate(["disabled"]))
        self.assertTrue(down.instate(["!disabled"]))
        for mode in ("Light", "Dark"):
            ui.mode.set(mode)
            ui.refresh_theme()
            style = up.cget("style")
            for hover in ((), ("active",)):
                disabled = (*up.state(), *hover)
                self.assertNotEqual(ui.style.lookup(style, "foreground", disabled),
                                    ui.style.lookup(style, "foreground", down.state()))
                self.assertEqual(ui.style.lookup(style, "background", disabled), ui.palette.subtle)
        down.invoke()
        self.root.update()
        self.assertGreater(listing.yview()[0], 0)
        self.assertTrue(up.instate(["!disabled"]) and down.instate(["!disabled"]))
        up.invoke()
        self.root.update()
        self.assertEqual(listing.yview()[0], 0)
        listing.yview_moveto(1)
        self.root.update()
        self.assertTrue(down.instate(["disabled"]))
        self.assertTrue(up.instate(["!disabled"]))

        self.root.geometry("1120x680")
        self.root.update()
        self.assertFalse(up.winfo_viewable() or down.winfo_viewable())
        self.assertTrue(up.instate(["disabled"]) and down.instate(["disabled"]))
        self.assertEqual(ui.sidebar.winfo_width(), rail_width)
        self.root.geometry("1120x430")
        ui.sidebar_toggle.invoke()
        self.root.update()
        self.assertFalse(up.winfo_viewable() or down.winfo_viewable())
        self.assertTrue(ui.category_scrollbar.winfo_viewable())

    def test_options_keeps_navigation_gap_at_bottom_after_toggle_scroll_or_resize(self):
        self.add_setup_checklist()
        self.root.deiconify()
        listing = self.ui.category_list
        recipe = json.loads(Path(self.keys[0]).read_text())
        for count in (1, 24):
            for number in range(1, count):
                recipe.update(id=f"tool-{number}", category=f"Group {number:02}")
                (self.ui.catalog / f"tool-{number}.json").write_text(json.dumps(recipe))
            self.ui.reload()
            for height in (680, 557, 430):
                with self.subTest(categories=count, height=height):
                    self.root.geometry(f"1120x{height}")
                    self.root.update()
                    options = self.ui.options_button
                    header = self.ui.categories_button
                    header.invoke()
                    self.root.update()
                    self.assertFalse(listing.winfo_viewable())
                    rail = self.ui.sidebar_body.master
                    rail_bottom = rail.winfo_rooty() + rail.winfo_height()
                    tracked = self.ui.nav_buttons["all"]
                    checklist = self.ui.nav_buttons["checklist"]
                    nav_gap = tracked.winfo_rooty() - checklist.winfo_rooty() - checklist.winfo_height()
                    self.assertEqual(rail_bottom - options.winfo_rooty() - options.winfo_height(), nav_gap)
                    header.invoke()
                    self.root.update()
                    self.assertTrue(listing.winfo_viewable())
                    listing.yview_moveto(1)
                    self.root.update()
                    last = listing.get_children()[-1]
                    _, y, _, h = listing.bbox(last)
                    bottom = y + h
                    if count == 24:
                        self.assertEqual(listing.winfo_height(), self.ui.sidebar_body.winfo_height()
                                         - self.ui.sidebar_footer.winfo_height())
                        self.assertLess(listing.winfo_height() - bottom, h)
                        self.assertLessEqual(bottom, listing.winfo_height())
                    else:
                        self.assertEqual(bottom, listing.winfo_height())
                    gap_above = options.winfo_rooty() - (listing.winfo_rooty() + bottom)
                    gap_below = rail_bottom - (options.winfo_rooty() + options.winfo_height())
                    self.assertEqual(listing.winfo_rooty() - (header.winfo_rooty() + header.winfo_height()), 2)
                    self.assertGreaterEqual(gap_above, nav_gap)
                    self.assertEqual(gap_below, nav_gap)
                    bar = self.assert_scrollbar_visible(listing, count == 24)
                    self.assertEqual(right_edge(listing), right_edge(header))
                    if bar.winfo_ismapped():
                        self.assertEqual(right_edge(bar), right_edge(header))
                        self.assertIs(bar.winfo_containing(bar.winfo_rootx() + 1, bar.winfo_rooty() + 1), bar)
                    expected_right = bar.winfo_rootx() if bar.winfo_ismapped() else right_edge(header)
                    x, _, width, _ = listing.bbox(last, "count")
                    self.assertEqual(expected_right - (listing.winfo_rootx() + x + width), 8)

    def test_narrow_sidebar_fits_every_caption_between_its_icon_and_badge(self):
        ui = self.ui
        self.root.deiconify()
        self.root.update()
        for language in ("en", "uk"):
            ui.change_language(language)
            for name, button in ui.nav_buttons.items():
                ui.view_counts[name].set("105")
                button.grid()
            for width in (150, 340):
                ui.panes.sash_place(0, width, 0)
                self.root.update()
                for button, (label, badge) in ui.sidebar_labels.items():
                    with self.subTest(language=language, width=width, label=label):
                        text = button["text"]
                        self.assertTrue(button.winfo_viewable())
                        self.assertLessEqual(button.winfo_reqwidth(), button.winfo_width())
                        self.assertEqual(button.identify(13, button.winfo_height() // 2), "label")
                        if text != tr(label):
                            self.assertEqual(width, 150)
                            self.assertTrue(text.endswith("..."))
                            self.assertTrue(tr(label).startswith(text[:-3]))
                            target = badge if badge is not None and badge.winfo_viewable() else button
                            pointer = (target.winfo_rootx() + target.winfo_width() // 2,
                                       target.winfo_rooty() + target.winfo_height() // 2)
                            with patch.object(button, "winfo_pointerxy", return_value=pointer):
                                button.event_generate("<Enter>")
                                self.assertEqual(ui.sidebar_hint["text"], tr(label))
                                self.assertEqual(ui.sidebar_hint.winfo_manager(), "place")
                                button.event_generate("<Leave>")
                        if badge is not None:
                            self.assertLessEqual(right_edge(badge), right_edge(button))
                if width == 150:
                    self.assertTrue(ui.options_button["text"].endswith("..."))
                    if language == "en":
                        self.assertTrue(ui.categories_button["text"].endswith("..."))
                    listing = ui.category_list
                    for row in listing.get_children():
                        self.assertTrue(listing.set(row, "name").strip("."))
                        self.assertEqual(listing.set(row, "count"), "2")

    def test_sidebar_tooltip_tracks_hover_and_supports_keyboard_focus(self):
        self.root.deiconify()
        self.ui.sidebar_toggle.invoke()
        self.root.update()
        button = self.ui.options_button
        hint = self.ui.sidebar_hint
        over_button = (button.winfo_rootx() + 5, button.winfo_rooty() + 5)
        off_button = (self.ui.tree.winfo_rootx() + 10, self.ui.tree.winfo_rooty() + 10)

        with patch.object(button, "winfo_pointerxy", return_value=off_button) as pointer:
            button.event_generate("<Enter>")
            self.assertFalse(hint.winfo_manager())

            pointer.return_value = over_button
            button.event_generate("<Enter>")
            self.assertEqual(hint["text"], "Settings")
            self.assertEqual(hint.winfo_manager(), "place")

            pointer.return_value = off_button
            self.wait_for(lambda: not hint.winfo_manager())

            button.event_generate("<FocusIn>")
            self.assertEqual(hint.winfo_manager(), "place")
            button.event_generate("<FocusOut>")
            self.assertFalse(hint.winfo_manager())

    def test_sidebar_category_ellipsis_at_text_boundary(self):
        listing = self.ui.category_list
        name = "Virtualization"
        path = Path(self.keys[0])
        path.write_text(json.dumps({**json.loads(path.read_text()), "category": name}))
        self.ui.reload()
        self.root.deiconify()
        self.root.update()
        row = "category:" + name
        font = self.ui.style.lookup("Categories.Treeview", "font")
        measure = lambda text: int(listing.tk.call("font", "measure", font, "-displayof", listing, text))
        panes = self.ui.panes
        # Each cell has a four-pixel Tk inset on either side.
        fit_at = panes.sash_coord(0)[0] - listing.column("name", "width") + measure(name) + 8
        for delta in (0, -1, 0):
            panes.sash_place(0, fit_at + delta, 0)
            self.root.update()
            self.assertEqual(listing.set(row, "name") == name, delta == 0)
            if delta < 0:
                self.assertTrue(listing.set(row, "name").endswith("..."))
            self.assertEqual(listing.set(row, "count"), "1")
        self.assertEqual(listing.column("count", "width"), measure("1") + 8)

    def test_category_count_column_grows_for_two_digits(self):
        listing = self.ui.category_list
        initial_width = listing.column("count", "width")
        recipe = json.loads(Path(self.keys[0]).read_text())
        for number in range(8):
            recipe["id"] = f"tool-{number}"
            (self.ui.catalog / f"tool-{number}.json").write_text(json.dumps(recipe))
        self.ui.reload()
        self.root.deiconify()
        self.root.update()
        category, = listing.get_children()
        self.assertEqual(listing.set(category, "count"), "10")
        x, _, width, _ = listing.bbox(category, "count")
        self.assertGreater(width, initial_width)
        self.assertLessEqual(x + width, listing.winfo_width())

        recipe.update(id="long-category", category="A long category name " * 4)
        (self.ui.catalog / "long-category.json").write_text(json.dumps(recipe))
        self.ui.reload()
        self.root.update()
        self.assertEqual(listing.xview(), (0.0, 1.0))
        x, _, width, _ = listing.bbox(category, "count")
        self.assertEqual(listing.winfo_width() - (x + width), 8)

    def test_category_picker_shares_one_outline_in_both_directions(self):
        window = tk.Toplevel(self.root)
        window.overrideredirect(True)
        field = combobox(window, values=tuple(range(12)), width=36)
        field.pack()
        call = field.tk.call
        popup = f"{field}.popdown"
        scrollbar = f"{popup}.f.sb"
        for below, y in ((True, 100), (False, window.winfo_screenheight() - 100)):
            with self.subTest(below=below):
                window.geometry(f"+100+{y}")
                window.update()
                field.focus_force()
                window.update()
                field.event_generate("<Down>")
                window.update()
                popup_y = call("winfo", "rooty", popup)
                height = call("winfo", "height", popup)
                self.assertEqual(popup_y if below else popup_y + height - 1,
                                 field.winfo_rooty() + (field.winfo_height() - 1 if below else 0))
                self.assertEqual(call("winfo", "width", popup), field.winfo_width())
                self.assertEqual(call("winfo", "rooty", f"{popup}.f") - popup_y, 0 if below else 1)
                self.assertTrue(call("winfo", "viewable", scrollbar))
                self.assertEqual(call("winfo", "rootx", scrollbar) + call("winfo", "width", scrollbar),
                                 field.winfo_rootx() + field.winfo_width() - 1)
                call("ttk::combobox::Unpost", field)
                window.update()

    def test_edit_item_category_picker_lists_catalog_and_accepts_new_names(self):
        first, second = map(Path, self.keys)
        for path, category in ((first, "Utilities"), (second, "audio")):
            data = json.loads(path.read_text())
            path.write_text(json.dumps({**data, "category": category}))
        self.root.deiconify()
        self.ui.open_editor(first)
        editor = self.ui.editor
        combo = next(w for w in descendants(editor) if isinstance(w, ttk.Combobox))
        entry = combo.master.grid_slaves(row=0, column=1)[0]
        font = combo.tk.call("font", "actual", entry.cget("font"))
        self.assertEqual(combo.tk.call("font", "actual", combo.cget("font")), font)
        self.assertEqual(combo.winfo_reqheight(), entry.winfo_reqheight())
        self.assertEqual(combo["values"], ("audio", "Utilities"))
        self.assertEqual(combo.get(), "Utilities")
        self.root.update()
        combo.tk.call("ttk::combobox::Post", combo)
        self.root.update()
        listing = f"{combo}.popdown.f.l"
        self.assertEqual(combo.tk.call("font", "actual", combo.tk.call(listing, "cget", "-font")), font)
        self.assertEqual(combo.tk.call(listing, "cget", "-background"), self.ui.palette.surface)
        self.assertEqual(combo.tk.call(listing, "cget", "-selectbackground"),
                         self.ui.style.lookup("LanguageItem.TButton", "background", ("focus",)))
        self.assertEqual(combo.tk.call(listing, "cget", "-selectforeground"), editor.detail.cget("selectforeground"))
        combo.tk.call("event", "generate", listing, "<Up>")
        combo.tk.call("event", "generate", listing, "<Return>")
        self.assertEqual(editor.form_data()["category"], "audio")
        combo.set("New category")
        editor.save()
        self.assertEqual(json.loads(first.read_text())["category"], "New category")

    def test_add_and_edit_item_tabs_leave_first_fields_unselected(self):
        self.root.deiconify()
        for button in (self.ui.add_button, self.ui.edit_button):
            with self.subTest(dialog=button.cget("text")):
                button.invoke()
                self.root.update()
                editor = self.ui.editor
                tabs = editor.tabs
                tabs_by_name = {tabs.tab(tab, "text"): tab for tab in tabs.tabs()}
                editor.fields["filename"].set("archive.zip")
                self.assertEqual(tabs.select(), tabs_by_name["General"])
                self.assertIs(editor.focus_lastfor(), tabs)
                editor.focus_force()
                tabs.focus_set()
                self.root.update()
                for name in ("Download options", "Source", "General"):
                    current = tabs.nametowidget(tabs.select())
                    first = next(w for w in descendants(current) if isinstance(w, ttk.Entry))
                    self.press_key("Tab", first)
                    self.click_editor_tab(tabs, tabs_by_name[name])
                    self.assertEqual(tabs.select(), tabs_by_name[name])
                    self.assertIs(editor.focus_get(), tabs)
                    selected = tabs.nametowidget(tabs.select())
                    field = next(w for w in descendants(selected) if isinstance(w, ttk.Entry))
                    self.assertFalse(field.selection_present())
                editor.cancel_button.invoke()

    @unittest.skipUnless(sys.platform == "win32", "Windows tab presentation")
    def test_editor_tab_switch_reveals_the_pane_and_its_footer_together(self):
        self.root.deiconify()
        editor = self.edit_selected()
        select_source(editor, "GitHub release")
        self.root.update()
        tabs = editor.tabs
        source = next(index for index, tab in enumerate(tabs.tabs()) if tabs.tab(tab, "text") == "Source")
        x = next(x for x in range(tabs.winfo_width()) if tabs.tk.call(tabs, "index", f"@{x},12") == source)
        captured, revealed = [], []

        def view():
            selected = tabs.select()
            self.assertTrue(tabs.nametowidget(selected).winfo_viewable())
            return (tabs.tab(selected, "text"), editor.find_releases_button.winfo_viewable(),
                    editor.buttons["fetch"].winfo_viewable())

        def capture(window):
            self.assertIs(window, editor)
            captured.append(view())
            return 1

        with (patch("shelf_paint._cover_client", side_effect=capture),
              patch("shelf_paint._user.DestroyWindow", side_effect=lambda _: revealed.append(view()))):
            tabs.event_generate("<Button-1>", x=x, y=12)
            tabs.focus_force()
            self.root.update()
            tabs.event_generate("<Right>")
            tabs.event_generate("<Control-Shift-Tab>")

        general, source, info = ("General", False, False), ("Source", True, False), ("Item info", False, True)
        self.assertEqual(captured, [general, source, info])
        self.assertEqual(revealed, [source, info, source])
        self.assertIs(self.root.focus_get(), tabs)

    @unittest.skipUnless(sys.platform == "win32", "Windows source form presentation")
    def test_source_type_switch_reveals_the_form_and_its_footer_together(self):
        self.root.deiconify()
        editor = self.edit_selected("Source")
        self.root.update()
        picker = editor.source_picker
        self.assertTrue(picker.instate(["readonly"]))
        self.assertEqual(picker["values"], ("Publisher page", "GitHub release", "WinGet package",
                                            "Direct download", "Local file or folder"))
        captured, revealed = [], []

        def view():
            forms = [name for name, frame in editor.source_frames.items() if frame.winfo_viewable()]
            self.assertEqual(len(forms), 1)
            return forms[0], editor.find_releases_button.winfo_viewable(), picker.selection_present()

        def capture(window):
            self.assertIs(window, editor)
            captured.append(view())
            return 1

        page, github = ("Publisher page", False, False), ("GitHub release", True, False)
        winget = ("WinGet package", False, False)
        direct, local = ("Direct download", False, False), ("Local file or folder", False, False)
        picker.focus_force()
        self.root.update()
        with (patch("shelf_paint._cover_client", side_effect=capture),
              patch("shelf_paint._user.DestroyWindow", side_effect=lambda _: revealed.append(view()))):
            picker.event_generate("<Down>")
            self.root.update()
            listing = f"{picker}.popdown.f.l"
            self.assertTrue(picker.tk.call("winfo", "viewable", listing))
            picker.tk.call("event", "generate", listing, "<Down>")
            picker.tk.call("event", "generate", listing, "<Return>")
            self.root.update()
            self.assertEqual(view(), github)

            picker.event_generate("<ButtonPress-1>", x=picker.winfo_width() - 15, y=12)
            self.root.update()
            call = picker.tk.call
            x, y, _, height = map(int, picker.tk.splitlist(call(listing, "bbox", 2)))
            for sequence in ("<ButtonPress-1>", "<ButtonRelease-1>"):
                call("event", "generate", listing, sequence, "-x", x + 5, "-y", y + height // 2)
            self.root.update()
            self.assertEqual(view(), winget)
            for source in ("Direct download", "Local file or folder", "Publisher page", "Publisher page"):
                select_source(editor, source)

        self.assertEqual(captured, [page, github, winget, direct, local])
        self.assertEqual(revealed, [github, winget, direct, local, page])

    def test_edit_item_text_selection_matches_item_info_in_both_modes(self):
        self.root.deiconify()
        self.ui.open_editor(Path(self.keys[0]))
        editor = self.ui.editor
        entries = {str(w.cget("textvariable")): w for w in descendants(editor) if isinstance(w, ttk.Entry)}
        general = editor.tabs.select()
        info = next(tab for tab in editor.tabs.tabs() if editor.tabs.tab(tab, "text") == "Item info")
        filename = entries[str(editor.fields["filename"])]
        multiline = editor.text_area
        multiline.insert("1.0", "Example")
        for mode in ("Light", "Dark"):
            self.ui.mode.set(mode)
            self.ui.refresh_theme()
            palette = self.ui.palette
            selection_bg = editor.detail.cget("selectbackground")
            selection_fg = editor.detail.cget("selectforeground")
            editor.tabs.select(general)
            self.root.update()
            for key in ("id", "name", "category"):
                with self.subTest(mode=mode, field=key):
                    editor.fields[key].set("Example")
                    entry = entries[str(editor.fields[key])]
                    entry.focus_force()
                    entry.selection_range(0, 3)
                    self.root.update()
                    self.assertTrue(entry.selection_present())
                    self.assertTrue(entry.instate(("focus",)))
                    style, state = entry.winfo_class(), entry.state()
                    lookup = self.ui.style.lookup
                    self.assertNotEqual(lookup(style, "selectbackground", state),
                                        lookup(style, "fieldbackground", state))
                    self.assertEqual(lookup(style, "selectbackground", state), selection_bg)
                    self.assertEqual(lookup(style, "selectforeground", state), selection_fg)
                    expected_field = "Relf.comboField" if key == "category" else "Relf.entryField"
                    self.assertEqual(self.ui.style.layout(style)[0][0], expected_field)
            editor.tabs.select(filename.master)
            self.root.update()
            self.assertEqual(right_edge(multiline), right_edge(filename))
            multiline.focus_force()
            multiline.tag_add("sel", "1.0", "1.3")
            self.root.update()
            self.assertNotEqual(multiline.cget("background"), selection_bg)
            self.assertEqual(multiline.cget("selectbackground"), selection_bg)
            self.assertEqual(multiline.cget("selectforeground"), selection_fg)
            self.assertEqual(int(multiline.cget("highlightthickness")), 1)
            self.assertEqual(multiline.cget("highlightbackground"), palette.line)
            self.assertEqual(multiline.cget("highlightcolor"), palette.line)
            editor.tabs.select(info)
            self.root.update()
            editor.detail.focus_force()
            editor.detail.tag_add("sel", "1.0", "1.3")
            self.root.update()
            self.assertIs(self.root.focus_get(), editor.detail)
            self.assertTrue(editor.detail.tag_ranges("sel"))
            self.assertEqual(int(editor.detail.cget("highlightthickness")), 0)

    def test_move_and_rename_categories_from_context_menus(self):
        ui = self.ui
        first, second = self.keys
        local = ui.catalog / "local.json"
        local.write_text(json.dumps({"id": "local", "local_path": ".", "category": "Tools", "extra": 42}))
        ui.reload()
        ui.results[first] = Result("Latest")

        self.right_click_app(first).buttons[MOVE].invoke()
        dialog = self.root.grab_current()
        self.assertIsInstance(dialog, CategoryDialog)
        combo = next(w for w in descendants(dialog) if isinstance(w, ttk.Combobox))
        self.assertIn("Tools", combo["values"])
        dialog.value.set("Tools")
        dialog.save()
        self.assertEqual(ui.tree.set(first, "Category"), "Tools")
        self.assertEqual(ui.results[first].status, "Latest")

        listing = ui.category_list
        self.root.update()
        x, y, width, height = listing.bbox("category:Tools", "name")
        listing.event_generate("<Button-3>", x=x + width // 2, y=y + height // 2)
        self.root.update()
        self.assertTrue(ui.category_menu.winfo_viewable())
        ui.category_menu.buttons[RENAME].invoke()
        dialog = self.root.grab_current()
        self.assertEqual(dialog.value.get(), "Tools")
        save = next(w for w in descendants(dialog) if isinstance(w, ttk.Button) and w["text"] == "Save")
        dialog.value.set("")
        self.assertTrue(save.instate(["disabled"]))
        self.assertEqual(str(save["image"][1]), "disabled")
        ui.search.set("alpha")
        dialog.value.set("Utilities")
        dialog.save()
        self.root.update()
        self.assertEqual(ui.view.get(), "category:Utilities")
        self.assertEqual(ui.tree.get_children(), (first,))
        self.assertEqual(listing.set(ui.view.get(), "count"), "2")
        self.assertEqual(json.loads(local.read_text()), {
            "id": "local", "local_path": ".", "category": "Utilities", "extra": 42})
        self.assertNotIn("category", json.loads(Path(second).read_text()))

        self.right_click_app(first).buttons[MOVE].invoke()
        dialog = self.root.grab_current()
        dialog.value.set("")
        dialog.save()
        self.assertNotIn("category", json.loads(Path(first).read_text()))
        self.assertEqual(listing.set("category:Utilities", "count"), "1")

    def test_category_rename_detects_stale_members_and_rolls_back_failed_write(self):
        paths = [Path(key) for key in self.keys]
        originals = {path: path.read_bytes() for path in paths}
        members = {path: path.stem for path in paths}
        with self.assertRaises(ValueError):
            change_category(self.ui.catalog, {paths[0]: paths[0].stem}, "", "Tools", rename=True)

        replace = Path.replace
        def fail_second(staged, target):
            if target == paths[1]:
                raise PermissionError("File is in use")
            return replace(staged, target)

        with patch.object(Path, "replace", fail_second), self.assertRaises(PermissionError):
            change_category(self.ui.catalog, members, "", "Tools", rename=True)
        self.assertEqual(originals, {path: path.read_bytes() for path in paths})

    @unittest.skipUnless(sys.platform == "win32", "Windows startup presentation")
    def test_startup_paints_maximized_frame_before_revealing_saved_placement(self):
        import shelf_paint

        argv = ["Relf", "--recipes", str(self.ui.catalog), "--dest", str(self.dest)]
        placement = self.ui.window_file
        placement.parent.mkdir(parents=True, exist_ok=True)
        finish_paint = shelf_paint._finish_paint
        deiconify, state = tk.Tk.deiconify, tk.Tk.state

        def observe_deiconify(root):
            self.assertEqual(native_cloak_state(root), 1)
            return deiconify(root)

        def observe_state(root, newstate=None):
            if newstate in ("normal", "zoomed"):
                self.assertEqual(native_cloak_state(root), 1)
            return state(root, newstate)

        def presentation(root):
            return root.tk.call("wm", "frame", root._w), root.geometry(), root.state()

        for mode in (None, "normal", "zoomed"):
            with self.subTest(mode=mode):
                if mode is not None:
                    placement.write_text(f"{mode} 81 72 870 510\n", encoding="utf-8")
                painted = []

                def observe(root):
                    finish_paint(root)
                    self.assertEqual(native_cloak_state(root), 1)
                    painted.append(presentation(root))
                    if mode != "zoomed" and root.state() == "zoomed":
                        self.assertEqual(root.attributes("-alpha"), 1)

                def check(root):
                    try:
                        root.update()
                        expected = ["zoomed"] if mode == "zoomed" else ["zoomed", "normal"]
                        self.assertEqual([state for _, _, state in painted], expected)
                        self.assertEqual(painted[-1], presentation(root))
                        self.assertTrue(all(frame == root.frame() for frame, _, _ in painted))
                        self.assertEqual(root.state(), mode or "normal")
                        self.assertEqual(root.attributes("-alpha"), 1)
                        self.assertEqual(native_cloak_state(root), 0)
                        if mode == "normal":
                            self.assertEqual(root.geometry(), "870x510+81+72")
                    finally:
                        root.destroy()

                with (patch.object(sys, "argv", argv), patch("shelf_window.preference_path", return_value=self.appearance),
                      patch.object(ShelfWindow, "start_relf_update_checks"), patch("shelf_window.finish_relaunch"),
                      patch.object(tk.Tk, "deiconify", observe_deiconify), patch.object(tk.Tk, "state", observe_state),
                      patch.object(shelf_paint, "_finish_paint", observe), patch.object(tk.Tk, "mainloop", check)):
                    main()

    @unittest.skipUnless(sys.platform == "win32", "Windows startup presentation")
    def test_startup_skips_hidden_maximize_if_windows_cannot_cloak_the_frame(self):
        import shelf_paint

        shelf_paint.stage_window(self.root)
        with (patch.object(shelf_paint, "_cloak_frame", return_value=False),
              patch.object(shelf_paint, "_finish_paint") as paint):
            shelf_paint.map_staged_window(self.root, prepare_maximize=True)
            paint.assert_not_called()
        self.assertEqual(self.root.state(), "normal")
        self.assertEqual(self.root.attributes("-alpha"), 0)

    def test_main_window_restores_size_and_position_on_reopen(self):
        def reopen():
            window = tk.Toplevel(self.root)
            ui = ShelfWindow(window, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
            window.update()
            return ui

        ui = reopen()
        geometry = "870x510+81+72"
        ui.root.geometry(geometry)
        ui.root.update()
        with patch("shelf_window.confirmation_dialog") as confirm:
            ui.close()
            confirm.assert_not_called()
        self.assertFalse(ui.root.winfo_exists())
        ui = reopen()
        self.assertEqual(ui.root.geometry(), geometry)
        if sys.platform == "win32":
            post = ctypes.windll.user32.PostMessageW
            post.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
            frame = int(ui.root.frame(), 0)
            self.assertTrue(post(frame, 0x0112, 0xF030, 0))  # WM_SYSCOMMAND / SC_MAXIMIZE
            ui.root.update()
            self.assertEqual(ui.root.state(), "zoomed")
            self.assertEqual(int(ui.root.frame(), 0), frame)
            ui.close()
            ui = reopen()
            self.assertEqual(ui.root.state(), "zoomed")
            frame = int(ui.root.frame(), 0)
            self.assertTrue(post(frame, 0x0112, 0xF120, 0))  # WM_SYSCOMMAND / SC_RESTORE
            ui.root.update()
            self.assertEqual(ui.root.state(), "normal")
            self.assertEqual(int(ui.root.frame(), 0), frame)
            self.assertEqual(ui.root.geometry(), geometry)
        ui.close()

    def test_main_window_can_exit_while_waiting_for_another_app_to_close(self):
        window = tk.Toplevel(self.root)
        ui = ShelfWindow(window, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
        key = self.keys[0]
        app = self.dest.parent / "Tray app.exe"
        waiting = GatedPage()
        answers = iter(("Keep Relf open", "Close Relf"))

        def close_app(path, *, force):
            self.assertEqual(path, app)
            self.assertFalse(force)
            waiting()
            return False

        def respond(dialog):
            self.assertEqual(dialog.title(), "Close Relf")
            self.assertIs(dialog.grab_current(), dialog)
            buttons = {widget.cget("text"): widget for widget in descendants(dialog) if isinstance(widget, ttk.Button)}
            self.assertIs(dialog.focus_lastfor(), buttons["Keep Relf open"])
            set_icon.assert_any_call(buttons["Close Relf"], "checkmark", ui.palette.on_accent, ui.palette.muted)
            buttons[next(answers)].invoke()

        with (patch("shelf_window.close_running_app", side_effect=close_app) as close_app,
              patch("shelf_window.confirm_force_close") as force,
              patch("shelf_window.set_button_icon", wraps=set_button_icon) as set_icon,
              patch.object(window, "wait_window", side_effect=respond) as prompt):
            ui.close_apps({app: [key]})
            try:
                self.wait_for(waiting.entered.is_set)
                ui.close()
                self.assertTrue(window.winfo_viewable())
                self.assertTrue(ui.busy)

                ui.close()
                self.assertEqual(window.state(), "withdrawn")
                self.assertTrue(ui.busy)
                self.assertEqual(prompt.call_count, 2)
            finally:
                waiting.resume.set()
            self.wait_for(lambda: not window.winfo_exists())
            close_app.assert_called_once_with(app, force=False)
            force.assert_not_called()

    def test_exit_during_a_download_preserves_completed_work_and_allows_retry_on_reopen(self):
        alpha, beta = self.keys
        window = tk.Toplevel(self.root)
        ui = ShelfWindow(window, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
        with (patch("fetch_sources.read_page", return_value="1"),
              patch("fetch_sources.open_url", side_effect=download_fixture)):
            ui.start("fetch", key=alpha)
            self.wait_for(lambda: not ui.busy)
        alpha_file = self.dest / "alpha" / "current" / "alpha.bin"
        self.assertEqual(alpha_file.read_bytes(), b"fixture")

        response = GatedDownload()
        response.headers["ETag"] = '"beta"'
        with (patch("fetch_sources.read_page", return_value="1"),
              patch("fetch_sources.open_url", return_value=response),
              patch("shelf_window.confirmation_dialog", return_value=True)):
            ui.start("fetch", key=beta)
            try:
                self.wait_for(lambda: ui.download_progress.percent["text"] == "50%")
                ui.close()
                self.assertEqual(window.state(), "withdrawn")
                self.wait_for(lambda: not window.winfo_exists())
                self.assertFalse(list(self.dest.rglob(".stage-*")))
                self.assertFalse((self.dest / "beta" / "pending.json").exists())
            finally:
                response.resume.set()

        window = tk.Toplevel(self.root)
        reopened = ShelfWindow(window, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
        self.assertEqual(set(reopened.jobs), {alpha, beta})
        self.assertEqual(reopened.results[alpha].local, "1")
        self.assertEqual(alpha_file.read_bytes(), b"fixture")
        rest = io.BytesIO(b"load")
        rest.status = 206
        rest.headers = {"Content-Range": "bytes 4-7/8", "ETag": '"beta"'}
        with (patch("fetch_sources.read_page", return_value="1"),
              patch("fetch_sources.open_url", return_value=rest) as network):
            reopened.start("fetch", key=beta)
            self.wait_for(lambda: not reopened.busy)
        self.assertEqual(network.call_args.kwargs["headers"], {"Range": "bytes=4-", "If-Range": '"beta"'})
        self.assertEqual((self.dest / "beta" / "current" / "beta.bin").read_bytes(), b"download")

    def test_close_prompt_follows_the_download_outcome(self):
        key = self.keys[0]
        for outcome in ("success", "failure", "escape"):
            with self.subTest(outcome=outcome):
                window = tk.Toplevel(self.root)
                dest = self.dest / outcome
                ui = ShelfWindow(window, self.ui.catalog, dest, dest / "targets.json", appearance_file=self.appearance)
                response = GatedDownload(fail=outcome == "failure")
                wait_window = window.wait_window

                def respond(dialog):
                    timed_out = False

                    def dismiss_on_timeout():
                        nonlocal timed_out
                        timed_out = True
                        dialog.destroy()

                    timeout = window.after(5000, dismiss_on_timeout)
                    try:
                        if outcome == "escape":
                            focused = dialog.focus_lastfor()
                            focused.focus_force()
                            focused.event_generate("<Escape>", when="tail")
                        else:
                            response.resume.set()
                        wait_window(dialog)
                        response.resume.set()
                        self.assertFalse(timed_out, "Close prompt did not dismiss")
                    finally:
                        window.after_cancel(timeout)

                with (patch("fetch_sources.read_page", return_value="1"),
                      patch("fetch_sources.open_url", return_value=response),
                      patch.object(window, "wait_window", side_effect=respond) as prompt):
                    ui.start("fetch", key=key)
                    try:
                        self.wait_for(response.waiting.is_set)
                        ui.close()
                        prompt.assert_called_once()
                        if outcome == "success":
                            self.assertFalse(window.winfo_exists())
                        else:
                            self.wait_for(lambda: not ui.busy)
                            self.assertTrue(window.winfo_viewable())
                            self.assertIsNone(window.grab_current())
                            if outcome == "failure":
                                self.assertIn("Interrupted download", ui.status.get())
                                self.assertEqual(ui.results[key].status, "Error")
                    finally:
                        response.resume.set()
                        if window.winfo_exists():
                            self.wait_for(lambda: not ui.busy)
                            window.destroy()

    def test_close_prompt_waits_for_the_remaining_install(self):
        window = tk.Toplevel(self.root)
        ui = ShelfWindow(window, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
        alpha, beta = self.keys
        response = GatedDownload()
        installed = Queue()

        def respond(dialog):
            response.resume.set()
            self.wait_for(lambda: not ui.busy)
            self.assertTrue(dialog.winfo_viewable())
            installed.put(None)
            ui.finish_install(beta, installed)
            self.assertFalse(dialog.winfo_exists())

        with (patch("fetch_sources.read_page", return_value="1"),
              patch("fetch_sources.open_url", return_value=response),
              patch.object(window, "wait_window", side_effect=respond)):
            ui.installing.add(beta)
            ui.start("fetch", key=alpha)
            try:
                self.wait_for(response.waiting.is_set)
                ui.close()
                self.assertFalse(window.winfo_exists())
            finally:
                response.resume.set()

    def test_update_all_keeps_close_prompt_open_after_an_item_fails(self):
        window = tk.Toplevel(self.root)
        ui = ShelfWindow(window, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
        alpha, _ = self.keys
        failed_item, remaining_item = GatedPage(), GatedPage()

        def prepare(job, *_args, **_kwargs):
            if job.id == "alpha":
                failed_item()
                return Result("Source error", detail="Publisher unavailable")
            remaining_item()
            return Result("Latest")

        def respond(dialog):
            failed_item.resume.set()
            self.wait_for(lambda: ui.results[alpha].status == "Source error")
            self.assertTrue(ui.busy)
            self.assertTrue(dialog.winfo_exists())
            self.assertTrue(dialog.winfo_viewable())
            self.assertIs(window.grab_current(), dialog)
            remaining_item.resume.set()
            self.wait_for(lambda: not dialog.winfo_exists())

        with (patch("shelf_window.prepare_fetch", side_effect=prepare),
              patch.object(window, "wait_window", side_effect=respond) as prompt):
            ui.all_buttons["fetch"].invoke()
            try:
                self.wait_for(lambda: failed_item.entered.is_set() and remaining_item.entered.is_set())
                ui.close()
                prompt.assert_called_once()
                self.assertTrue(window.winfo_viewable())
                self.assertFalse(ui.busy)
                self.assertIn("Publisher unavailable", ui.status.get())
            finally:
                failed_item.resume.set()
                remaining_item.resume.set()
                self.wait_for(lambda: not ui.busy)
                window.destroy()

    def test_close_prompt_keeps_focus_when_an_install_needs_a_launcher(self):
        window = tk.Toplevel(self.root)
        ui = ShelfWindow(window, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
        key = self.keys[0]
        installing = GatedPage()
        choices = ("Primary.exe", "Secondary.exe")

        def install(_job, _path, _dest, choose, *, run_installer):
            installing()
            return choose(choices)

        def respond(dialog):
            installing.resume.set()
            self.wait_for(lambda: answer.call_count >= 2)
            self.assertIs(window.grab_current(), dialog)
            choose_launcher.assert_not_called()
            keep_open = next(button for button in descendants(dialog)
                             if isinstance(button, ttk.Button) and button.cget("text") == "Keep Relf open")
            keep_open.invoke()

        with (patch("shelf_window.install_portable_item", side_effect=install),
              patch.object(ui, "answer_launcher_prompt", wraps=ui.answer_launcher_prompt) as answer,
              patch.object(ui, "choose_portable_launcher", return_value=choices[0]) as choose_launcher,
              patch.object(window, "wait_window", side_effect=respond)):
            ui.install_portable_app(key, self.dest / "app.zip")
            try:
                self.wait_for(installing.entered.is_set)
                ui.close()
                self.wait_for(lambda: not ui.busy)
                self.assertTrue(window.winfo_viewable())
                choose_launcher.assert_called_once_with(choices)
            finally:
                installing.resume.set()
                self.wait_for(lambda: not ui.busy)
                window.destroy()

    def test_close_prompt_follows_a_manual_self_update_check(self):
        for outcome in ("up to date", "failure"):
            with self.subTest(outcome=outcome):
                window = tk.Toplevel(self.root)
                ui = ShelfWindow(window, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
                gate = GatedPage()
                wait_window = window.wait_window

                def check():
                    gate()
                    if outcome == "failure":
                        raise OSError("Update check failed")
                    return __version__, None

                def respond(dialog):
                    gate.resume.set()
                    timeout = window.after(5000, dialog.destroy)
                    try:
                        wait_window(dialog)
                    finally:
                        window.after_cancel(timeout)

                with (patch("shelf_window.relf_executable", return_value=self.dest.parent / "Relf.exe"),
                      patch("shelf_window.check_for_update", side_effect=check),
                      patch.object(window, "wait_window", side_effect=respond) as prompt):
                    ui.check_relf_updates()
                    try:
                        self.wait_for(gate.entered.is_set)
                        ui.close()
                        prompt.assert_called_once()
                        if outcome == "failure":
                            self.assertTrue(window.winfo_viewable())
                            self.assertIsNotNone(ui.relf_dialog)
                            self.assertIn("Update check failed", ui.relf_dialog.detail.cget("text"))
                        else:
                            self.assertFalse(window.winfo_exists())
                    finally:
                        gate.resume.set()
                        if window.winfo_exists():
                            self.wait_for(lambda: not ui.relf_checking)
                            window.destroy()

    def test_running_checklist_can_close_relf_and_preserves_the_completed_step(self):
        path = self.ui.catalog / "setup.json"
        path.write_text(json.dumps({
            "id": "setup", "type": "checklist",
            "steps": [{"label": label, "description": label, "powershell": "Write-Output 'ok'", "selected": True}
                      for label in ("First", "Second")],
        }))
        window = tk.Toplevel(self.root)
        ui = ShelfWindow(window, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
        ui.open_editor(path)
        editor = ui.editor
        run = GatedPage()
        with (patch("shelf_checklist.apply_step", side_effect=run) as step,
              patch("shelf_window.confirmation_dialog", return_value=True) as confirm):
            editor.apply_button.invoke()
            try:
                self.wait_for(run.entered.is_set)
                editor.close()
                self.assertEqual(window.state(), "withdrawn")
                self.assertFalse(editor.winfo_viewable())
                self.assertIs(confirm.call_args.args[0], editor)
                self.assertEqual(step.call_count, 1)
            finally:
                run.resume.set()
            self.wait_for(lambda: not window.winfo_exists())
            self.assertEqual(step.call_count, 1)
        window = tk.Toplevel(self.root)
        reopened = ShelfWindow(window, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
        self.assertEqual(reopened.results[str(path)].status, "Partially applied")

    def test_category_expansion_survives_restart(self):
        ui = self.ui
        self.root.deiconify()
        self.root.update()
        self.assertTrue(ui.category_list.winfo_viewable())
        for expanded in (False, True):
            if expanded:
                ui.categories_button.invoke()
            else:
                ui.categories_arrow.event_generate("<ButtonPress-1>", x=5, y=5)
                ui.categories_arrow.event_generate("<ButtonRelease-1>", x=5, y=5)
            window = tk.Toplevel(self.root)
            self.addCleanup(window.destroy)
            reopened = ShelfWindow(window, ui.catalog, self.dest, ui.targets, appearance_file=self.appearance)
            self.root.update()
            for current in (ui, reopened):
                self.assertEqual(bool(current.category_list.winfo_viewable()), expanded)
                self.assertEqual(current.categories_button.cget("text"), tr("Categories"))
                arrow = current.categories_arrow
                icon = current.images[arrow][0]
                self.assertEqual(arrow.cget("image"), str(icon))
                self.assertEqual((icon.width(), icon.height()), (20, 20))
                self.assertEqual(icon.transparency_get(13, 8), not expanded)
                self.assertEqual(icon.transparency_get(13, 11), expanded)
            ui = reopened

    def test_sidebar_categories_filter_search_and_follow_catalog_changes(self):
        ui = self.ui
        first, second = self.keys
        path = Path(first)
        recipe = json.loads(path.read_text())
        recipe["category"] = "Hardware"
        path.write_text(json.dumps(recipe))
        ui.reload()
        self.root.deiconify()
        self.root.update()
        # This test checks the full category captions in the resizable sidebar.
        ui.panes.sash_place(0, 300, 0)
        self.root.update()
        listing = ui.category_list
        hardware, unassigned = listing.get_children()
        self.assertEqual(listing.set(hardware, "name"), "Hardware")
        self.assertEqual(listing.set(hardware, "count"), "1")
        self.assertEqual(listing.set(unassigned, "name"), "Uncategorized")
        self.assertEqual(listing.item(hardware, "tags"), ("cpu",))
        self.assertEqual(listing.item(unassigned, "tags"), ("inbox",))
        self.assertTrue(listing.tag_configure("cpu", "image"))
        x, y, width, height = listing.bbox(hardware, "#0")
        listing.event_generate("<ButtonPress-1>", x=x + width // 2, y=y + height // 2)
        listing.event_generate("<ButtonRelease-1>", x=x + width // 2, y=y + height // 2)
        self.root.update()
        self.assertEqual(ui.tree.get_children(), (first,))
        self.assertEqual(ui.page_title.get(), "Hardware")
        self.assertEqual(ui.icon_widgets[ui.title_icon][0], "cpu")
        header = ui.categories_button
        local = ui.nav_buttons["local"]
        self.assertEqual(header.cget("style"), local.cget("style"))
        self.assertEqual(header.winfo_height(), local.winfo_reqheight())
        last_nav = [button for button in ui.nav_buttons.values() if button.winfo_viewable()][-1]
        self.assertEqual(header.winfo_rooty(), last_nav.winfo_rooty() + last_nav.winfo_height() + 4)
        header_position = (header.winfo_rootx(), header.winfo_rooty())
        self.assertEqual(listing.winfo_rootx() + x, header.winfo_rootx())
        header.invoke()
        ui.refresh_categories()
        self.root.update()
        self.assertFalse(listing.winfo_viewable())
        self.assertEqual((header.winfo_rootx(), header.winfo_rooty()), header_position)
        self.assertEqual(ui.view.get(), hardware)
        header.invoke()
        self.root.update()
        self.assertTrue(listing.winfo_viewable())
        self.assertEqual((header.winfo_rootx(), header.winfo_rooty()), header_position)
        self.assertEqual(listing.selection(), (hardware,))
        ui.search.set("beta")
        self.assertFalse(ui.tree.get_children())
        self.assertEqual(ui.empty_title.get(), "No matching items")
        ui.sidebar_toggle.invoke()
        self.root.update()
        compact_width = ui.sidebar.winfo_width()
        self.assertTrue(listing.winfo_viewable())
        self.assertFalse(listing["displaycolumns"])
        self.assertFalse(ui.categories_arrow.winfo_viewable())
        self.assertTrue(header.instate(["selected"]))
        for visible in (False, True):
            header.invoke()
            self.root.update()
            self.assertEqual(bool(listing.winfo_viewable()), visible)
            self.assertFalse(ui.categories_arrow.winfo_viewable())
            self.assertEqual(header.instate(["selected"]), visible)
            icon = ui.images[header][0]
            self.assertEqual(header.cget("image")[0], str(icon))
            self.assertEqual((icon.width(), icon.height()), (20, 26))
            self.assertEqual(icon.transparency_get(9, 21), not visible)
            self.assertEqual(icon.transparency_get(9, 24), visible)
            self.assertTrue(ui.sidebar_compact)
            self.assertEqual(ui.sidebar.winfo_width(), compact_width)
        self.assertEqual(listing.selection(), (hardware,))
        ui.select_view("all")
        self.assertTrue(header.instate(["selected"]))
        x, y, width, height = listing.bbox(unassigned, "#0")
        x, y = x + width // 2, y + height // 2
        self.assertEqual(listing.clipped_text_at(x, y), "Uncategorized")
        listing.event_generate("<ButtonPress-1>", x=x, y=y)
        listing.event_generate("<ButtonRelease-1>", x=x, y=y)
        self.root.update()
        self.assertEqual(ui.tree.get_children(), (second,))
        ui.change_language("uk")
        self.assertEqual(ui.page_title.get(), tr("Uncategorized"))
        self.assertEqual(listing.selection(), (unassigned,))
        ui.change_language("en")
        ui.search.set("")
        editor = self.edit_selected()
        editor.fields["category"].set("Hardware")
        editor.save()
        self.root.update()
        self.assertEqual(ui.view.get(), "all")
        self.assertEqual(listing.get_children(), (hardware,))
        self.assertEqual(listing.set(hardware, "count"), "2")
        self.assertEqual(set(ui.tree.get_children()), set(self.keys))

    def test_sidebar_count_matches_button_through_selection(self):
        self.ui.results[self.keys[1]] = Result("Pending")
        self.ui.refresh_view()
        self.root.deiconify()
        self.root.update()
        button = self.ui.nav_buttons["attention"]
        count = self.ui.nav_counts["attention"]

        def background(widget):
            return self.ui.style.lookup(widget.cget("style"), "background", widget.state())

        for target in (button, count):
            self.ui.nav_buttons["all"].invoke()
            target.event_generate("<Enter>")
            target.event_generate("<ButtonPress-1>")
            self.root.update()
            self.assertTrue(button.instate(["pressed", "!selected"]))
            self.assertEqual(background(count), background(button))
            target.event_generate("<ButtonRelease-1>")
            self.root.update()
            self.assertTrue(button.instate(["!pressed", "selected"]))
            self.assertEqual(background(count), background(button))
            target.event_generate("<Leave>")

        self.ui.nav_buttons["all"].invoke()
        button.event_generate("<<Invoke>>")
        self.root.update()
        self.assertTrue(count.instate(["selected", "!pressed"]))
        self.assertEqual(background(count), background(button))
        button.focus_force()
        self.wait_for(lambda: count.instate(["focus"]))
        self.assertEqual(background(count), background(button))
        self.assertNotEqual(background(button), self.ui.palette.selection)
        self.assertNotIn("focus", button.identify(0, 0).lower())
        self.ui.tree.focus_set()
        self.wait_for(lambda: count.instate(["!focus"]))
        self.assertEqual(background(button), self.ui.palette.selection)

    def test_sidebar_drag_resizes_app_list_and_survives_collapse(self):
        self.root.deiconify()
        self.root.geometry("1120x680")
        self.root.update()
        panes, sidebar = self.ui.panes, self.ui.sidebar

        def drag(distance):
            x, y = panes.sash_coord(0)
            y += 20
            panes.event_generate("<ButtonPress-1>", x=x, y=y)
            panes.event_generate("<B1-Motion>", x=x + distance, y=y)
            panes.event_generate("<ButtonRelease-1>", x=x + distance, y=y)
            self.root.update()

        def reopen():
            window = tk.Toplevel(self.root)
            self.addCleanup(window.destroy)
            ui = ShelfWindow(window, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
            self.root.update()
            return ui

        self.assertEqual(int(panes.cget("sashwidth")), 1)
        old_width = sidebar.winfo_width()
        old_list_width = self.ui.tree.winfo_width()
        grip = self.ui.sidebar_grip
        grip.event_generate("<ButtonPress-1>", x=2, y=20)
        grip.event_generate("<B1-Motion>", x=102, y=20)
        grip.event_generate("<ButtonRelease-1>", x=102, y=20)
        self.root.update()
        self.assertGreater(sidebar.winfo_width(), old_width)
        self.assertLess(self.ui.tree.winfo_width(), old_list_width)
        expanded_width = sidebar.winfo_width()
        reopened = reopen()
        self.assertFalse(reopened.sidebar_compact)
        self.assertEqual(reopened.sidebar.winfo_width(), expanded_width)
        self.ui.sidebar_toggle.invoke()
        self.root.update()
        self.assertLess(sidebar.winfo_width(), old_width)
        reopened = reopen()
        self.assertTrue(reopened.sidebar_compact)
        self.assertEqual(reopened.sidebar.winfo_width(), sidebar.winfo_width())
        reopened.sidebar_toggle.invoke()
        self.root.update()
        self.assertEqual(reopened.sidebar.winfo_width(), expanded_width)
        self.ui.sidebar_toggle.invoke()
        self.root.update()
        self.assertEqual(sidebar.winfo_width(), expanded_width)
        self.root.geometry("760x430")
        self.root.update()
        drag(1000)
        self.assertGreaterEqual(self.ui.table_area.master.winfo_width(), 440)
        drag(-1000)
        self.assertEqual(sidebar.winfo_width(), 150)
        self.assertEqual(reopen().sidebar.winfo_width(), 150)

    def test_sidebar_toggle_reclaims_space_and_restores_labels_and_counts(self):
        self.root.deiconify()
        self.ui.results[self.keys[1]] = Result("Pending")
        self.ui.search_entry.insert(0, "alpha")
        nav = self.ui.nav_buttons
        nav["updates"].invoke()
        self.root.update()
        sidebar, tree = nav["all"].master, self.ui.tree
        sidebar_width, tree_width = sidebar.winfo_width(), tree.winfo_width()
        buttons = [*nav.values(), self.ui.options_button]
        placements = {badge: badge.place_info() for badge in self.ui.nav_counts.values()}

        self.ui.sidebar_toggle.invoke()
        self.root.update()
        self.assertLess(sidebar.winfo_width(), sidebar_width)
        self.assertGreater(tree.winfo_width(), tree_width)
        for button in buttons:
            self.assertEqual(str(button.cget("compound")), "image")
            self.assertIn(button.cget("image")[0], self.root.image_names())
        for badge in placements:
            self.assertFalse(badge.winfo_viewable())
        self.assertEqual(self.ui.search.get(), "alpha")
        self.assertTrue(nav["updates"].instate(["selected"]))
        nav["attention"].invoke()
        self.assertEqual(self.ui.view.get(), "attention")

        badge_positions = []

        def record_badge_position(event):
            badge = event.widget
            button = badge.master
            icon_right = 1 + int(button["padding"][0]) + self.ui.images[button][0].width()
            badge_positions.append((badge.winfo_x(), icon_right))

        for badge in (*placements, self.ui.categories_arrow):
            badge.bind("<Map>", record_badge_position, add="+")
        self.ui.sidebar_toggle.invoke()
        self.root.update()
        self.assertTrue(badge_positions)
        for x, icon_right in badge_positions:
            self.assertGreaterEqual(x, icon_right)
        self.assertEqual(sidebar.winfo_width(), sidebar_width)
        self.assertEqual(tree.winfo_width(), tree_width)
        for button in buttons:
            self.assertEqual(str(button.cget("compound")), "left")
        for view, badge in self.ui.nav_counts.items():
            self.assertEqual(bool(badge.winfo_viewable()), view not in ("checklist", "disabled", "local"))
            self.assertEqual(badge.place_info(), placements[badge])
        self.assertEqual(self.ui.search.get(), "alpha")
        self.assertTrue(nav["attention"].instate(["selected"]))

    def test_keyboard_app_menu_respects_selection_and_action_availability(self):
        valid, invalid = self.keys
        Path(invalid).write_text("{")
        self.ui.reload()
        self.root.deiconify()
        tree, menu = self.ui.tree, self.ui.app_menu
        tree.focus_force()
        self.root.update()
        with patch.object(menu, "popup") as popup:
            tree.selection_remove(*tree.selection())
            tree.event_generate("<Shift-F10>")
            popup.assert_not_called()

            self.ui.select_view("attention")
            tree.selection_set(invalid)
            tree.event_generate("<Shift-F10>")
            popup.assert_called_once()
            for label in ("Get updates", "Verify files"):
                self.assertTrue(menu.buttons[label].instate(["disabled"]))
            self.assertTrue(menu.buttons["Edit item"].instate(["!disabled"]))
            with patch.object(self.ui, "open_editor") as edit:
                menu.buttons["Edit item"].invoke()
                edit.assert_called_once_with(Path(invalid))

            self.ui.select_view("all")
            tree.selection_set(valid)
            self.ui.busy = True
            tree.event_generate("<Shift-F10>")
            self.assertEqual(popup.call_count, 2)
            for label in ("Get updates", "Verify files", "Edit item"):
                self.assertTrue(menu.buttons[label].instate(["disabled"]))

    def test_keyboard_app_menu_navigation_and_dismissal(self):
        self.root.deiconify()
        tree, menu = self.ui.tree, self.ui.app_menu
        tree.focus_force()
        self.root.update()
        tree.event_generate("<Shift-F10>")
        self.root.update()
        first, second = menu.buttons["Get updates"], menu.buttons["Verify files"]
        self.assertTrue(menu.winfo_viewable())
        self.assertIs(self.root.focus_get(), first)
        first.event_generate("<Down>")
        self.root.update()
        self.assertIs(self.root.focus_get(), second)
        second.event_generate("<Escape>")
        self.root.update()
        self.assertFalse(menu.winfo_viewable())
        self.assertIsNone(self.root.grab_current())
        self.assertIs(self.root.focus_get(), tree)

    def test_main_window_navigation_skips_unavailable_controls(self):
        self.add_setup_checklist()
        self.root.deiconify()
        self.root.update()
        ui = self.ui
        ui.nav_buttons["checklist"].focus_force()
        self.press_key("Down", ui.nav_buttons["all"])
        self.press_key("Down", ui.categories_button)
        self.press_key("Up", ui.nav_buttons["all"])

        ui.add_button.focus_set()
        self.root.update()
        self.press_key("Right", ui.edit_button)
        ui.edit_button.state(["disabled"])
        self.press_key("Left", ui.add_button)
        self.press_key("Right", ui.more_button)
        self.press_key("Shift-Tab", ui.add_button)
        self.press_key("Tab", ui.more_button)

        ui.category_list.focus_force()
        self.root.update()
        self.press_key("Down", ui.category_list)
        self.assertEqual(ui.category_list.selection(), ("category:",))
        self.assertEqual(ui.view.get(), "category:")

        ui.tree.focus_force()
        self.root.update()
        self.press_key("Down", ui.tree)
        self.assertEqual(ui.tree.selection(), (self.keys[1],))
        self.press_key("Up", ui.tree)
        self.assertEqual(ui.tree.selection(), (self.keys[0],))

    def test_editor_keyboard_navigation_through_multiline_fields(self):
        path = self.ui.catalog / "setup.json"
        step = {"label": "First", "description": "Description", "powershell": "'one'"}
        path.write_text(json.dumps({"id": "setup", "type": "checklist", "steps": [step, step]}))
        self.root.deiconify()
        self.root.update()
        self.ui.open_editor(path)
        self.root.update()
        editor = self.ui.editor
        self.assertIs(editor.focus_lastfor(), editor.tabs)
        editor.tabs.focus_force()
        self.press_key("Right", editor.tabs)
        self.assertEqual(editor.tabs.tab("current", "text"), "Checklist")
        self.press_key("Tab", editor.listing)
        self.press_key("Down", editor.listing)
        self.assertEqual(editor.listing.selection(), ("1",))
        self.click_editor_tab(editor.tabs, 0)
        self.assertEqual(editor.tabs.tab("current", "text"), "General")
        self.assertIs(editor.focus_get(), editor.tabs)

        editor.picker.focus_set()
        self.root.update()
        editor.picker.event_generate("<Down>")
        self.root.update()
        popdown = str(self.root.tk.call("ttk::combobox::PopdownWindow", editor.picker))
        listbox = f"{popdown}.f.l"
        self.assertEqual(str(self.root.tk.call("focus")), listbox)
        self.root.tk.call("event", "generate", listbox, "<Down>")
        self.root.tk.call("event", "generate", listbox, "<Tab>")
        self.root.update()
        self.assertIs(self.root.focus_get(), editor.label_entry)
        self.assertIs(self.root.grab_current(), editor)
        self.press_key("Shift-Tab", editor.picker)
        previous_field = editor.picker.tk_focusPrev()
        editor.picker.event_generate("<Down>")
        self.root.update()
        self.root.tk.call("event", "generate", listbox, "<Shift-Tab>")
        self.root.update()
        self.assertIs(self.root.focus_get(), previous_field)
        self.assertIs(self.root.grab_current(), editor)
        self.press_key("Tab", editor.picker)
        self.press_key("Tab", editor.label_entry)
        self.press_key("Tab", editor.description)
        editor.description.mark_set("insert", "1.0")
        self.press_key("Right", editor.description)
        self.assertEqual(editor.description.index("insert"), "1.1")
        self.press_key("Tab", editor.script)
        self.press_key("Shift-Tab", editor.description)
        self.press_key("Shift-Tab", editor.label_entry)
        self.assertEqual(editor.description.get("1.0", "end-1c"), step["description"])
        editor.close_button.invoke()

        self.ui.open_editor(Path(self.keys[0]))
        editor = self.ui.editor
        self.root.update()
        editor.tabs.focus_force()
        self.press_key("Right", editor.tabs)
        self.assertEqual(editor.tabs.tab("current", "text"), "Download options")
        self.press_key("Tab", editor.text_area.tk_focusPrev())
        self.press_key("Tab", editor.text_area)
        next_field = editor.text_area.tk_focusNext()
        self.press_key("Tab", next_field)
        self.press_key("Shift-Tab", editor.text_area)
        info = next(tab for tab in editor.tabs.tabs() if editor.tabs.tab(tab, "text") == "Item info")
        editor.tabs.select(info)
        self.root.update()
        editor.tabs.focus_set()
        self.root.update()
        self.press_key("Tab", editor.detail)
        editor.detail.mark_set("insert", "1.0")
        self.press_key("Down", editor.detail)
        self.assertNotEqual(editor.detail.index("insert"), "1.0")
        self.press_key("Shift-Tab", editor.tabs)

    def test_theme_switch_persistence_and_system_changes(self):
        self.ui.tree.selection_set(self.keys[1])
        with patch("shelf_window.system_mode", return_value="Dark") as windows:
            self.ui.options_button.invoke()
            options = self.ui.options
            options.mode_buttons["System"].invoke()
            self.assertIs(self.ui.palette, DARK)
            options.palette_buttons["OLED mint"].invoke()
            mint = PALETTES["OLED mint"]
            self.assertIs(self.ui.palette, mint["Dark"])
            windows.return_value = "Light"
            deadline = monotonic() + 3
            while self.ui.palette is mint["Dark"] and monotonic() < deadline:
                self.root.update()
                sleep(.01)
            self.assertIs(self.ui.palette, mint["Light"])
            self.assertEqual(self.ui.palette_name.get(), "OLED mint")
            self.assertEqual(read_appearance(self.appearance), ("System", "OLED mint"))
            options.mode_buttons["Dark"].invoke()
            self.assertIs(self.ui.palette, mint["Dark"])
            self.assertIsNone(self.ui.theme_timer)
            self.assertEqual(self.ui.tree.selection(), (self.keys[1],))
            options.destroy()
            second = tk.Toplevel(self.root)
            reopened = ShelfWindow(second, self.ui.catalog, self.dest, self.ui.targets,
                                   appearance_file=self.appearance)
            self.assertEqual(reopened.mode.get(), "Dark")
            self.assertEqual(reopened.palette_name.get(), "OLED mint")
            reopened.edit_button.invoke()
            self.assertEqual(reopened.editor.detail.cget("background"), mint["Dark"].surface)
            reopened.options_button.invoke()
            self.assertTrue(reopened.options.mode_buttons["Dark"].instate(["selected"]))
            reopened.options.mode_buttons["Light"].invoke()
            self.assertEqual(reopened.editor.detail.cget("background"), mint["Light"].surface)
            second.destroy()

    def test_options_previews_applies_and_saves_each_palette_in_both_modes(self):
        for widget in descendants(self.root):
            if isinstance(widget, ttk.Radiobutton):
                self.assertNotIn(str(widget.cget("value")), {"System", "Light", "Dark"})
        self.ui.options_button.invoke()
        options = self.ui.options
        names = {"OLED mint", "Pure carbon", "Soft graphite", "Blue ink", "Warm amber", "Slate mint",
                 "Orchid", "Rosewood"}
        headings = {w.cget("text") for w in descendants(options) if isinstance(w, ttk.Label)}
        self.assertIn("Palette", headings)
        self.assertEqual(set(options.palette_buttons), names)
        self.assertEqual(set(options.mode_buttons), {"System", "Light", "Dark"})
        button_style = self.ui.app_menu.buttons["Edit item"].cget("style")
        for mode in ("Dark", "Light"):
            options.mode_buttons[mode].invoke()
            for name in sorted(names):
                with self.subTest(mode=mode, name=name):
                    palette = PALETTES[name][mode]
                    swatch = options.swatches[name]
                    accent = tuple(channel // 257 for channel in self.root.winfo_rgb(palette.accent))
                    self.assertEqual(swatch.get(5, 5), accent)
                    options.palette_buttons[name].invoke()
                    self.assertIs(self.ui.palette, palette)
                    self.assertEqual(self.ui.style.lookup("Primary.TButton", "background"), palette.accent)
                    for image, color in (("RelfFocusOutline", palette.tab_indicator or palette.accent),
                                         ("RelfFocusOnAccent", palette.on_accent)):
                        rgb = tuple(channel // 257 for channel in self.root.winfo_rgb(color))
                        self.assertEqual(self.root.tk.call(image, "get", 0, 0), rgb)
                    self.assertEqual(self.ui.style.lookup("Treeview", "background", ["selected", "focus"]),
                                     palette.selection)
                    self.assertEqual(self.ui.style.lookup(button_style, "background", ["focus"]), palette.line)
                    for menu in (self.ui.app_menu, self.ui.column_menu, self.ui.more_menu):
                        self.assertEqual(self.ui.style.lookup(menu.border.cget("style"), "background"), palette.line)
                    self.assertEqual(read_appearance(self.appearance), (mode, name))
        options.palette_buttons["Pure carbon"].invoke()
        options.destroy()
        self.ui.options_button.invoke()
        self.assertTrue(self.ui.options.palette_buttons["Pure carbon"].instate(["selected"]))
        self.ui.options.mode_buttons["Dark"].invoke()
        self.assertIs(self.ui.palette, PALETTES["Pure carbon"]["Dark"])

    def test_legacy_mode_preferences_use_the_original_default_palette(self):
        self.assertEqual(read_appearance(self.appearance), ("System", "Slate mint"))
        self.appearance.parent.mkdir(parents=True, exist_ok=True)
        for mode in ("Light", "Dark", "System"):
            with self.subTest(mode=mode):
                self.appearance.write_text(mode + "\n", encoding="utf-8")
                self.assertEqual(read_appearance(self.appearance), (mode, "Slate mint"))
                self.appearance.write_text(f"{mode}\nCurrent mint\n", encoding="utf-8")
                self.assertEqual(read_appearance(self.appearance), (mode, "Slate mint"))
        self.assertIs(PALETTES["Slate mint"]["Light"], LIGHT)
        self.assertIs(PALETTES["Slate mint"]["Dark"], DARK)
        self.appearance.write_text("Dark\nRetired palette", encoding="utf-8")
        self.assertEqual(read_appearance(self.appearance), ("Dark", "Slate mint"))

    @unittest.skipUnless(sys.platform == "win32", "Window opacity is staged on Windows")
    def test_item_editors_keep_their_first_native_frame(self):
        self.root.deiconify()
        self.root.update()
        update_idletasks = tk.Toplevel.update_idletasks

        def frame(window):
            return window.tk.call("wm", "frame", window)

        for path in (None, Path(self.keys[0])):
            with self.subTest(path=path):
                frames = set()

                def observe(window):
                    update_idletasks(window)
                    if window.winfo_ismapped():
                        frames.add(frame(window))

                with patch.object(tk.Toplevel, "update_idletasks", observe):
                    self.ui.open_editor(path)
                editor = self.ui.editor
                try:
                    self.assertEqual(frames, {frame(editor)})
                    self.assertEqual(editor.resizable(), (0, 0))
                finally:
                    editor.destroy()

    @unittest.skipUnless(sys.platform == "win32", "Window opacity is staged on Windows")
    def test_editor_is_populated_and_positioned_when_revealed(self):
        path = Path(self.keys[0])
        recipe = json.loads(path.read_text())
        recipe.update(name="Alpha utility", category="Tools")
        path.write_text(json.dumps(recipe))
        self.root.deiconify()
        self.root.update()
        revealed = []
        fields = []
        attributes = tk.Toplevel.attributes

        def geometry(window):
            return window.geometry(), [w.winfo_geometry() for w in fields]

        def observe(window, *args):
            if args == ("-alpha", 1):
                self.assertEqual(float(attributes(window, "-alpha")), 0)
                self.assertEqual(native_cloak_state(window), 1)
                self.assertEqual(window.resizable(), (0, 0))
                catalog = window.nametowidget(window.tabs.select())
                fields.extend(w for w in catalog.winfo_children() if isinstance(w, ttk.Entry) and w.winfo_viewable())
                labels = {w.cget("text") for w in catalog.winfo_children()
                          if isinstance(w, ttk.Label) and w.winfo_viewable()}
                self.assertTrue({"Item ID", "Name", "Category", "Running app EXE (optional)"} <= labels)
                self.assertEqual([w.get() for w in fields], ["alpha", "Alpha utility", "Tools", ""])
                self.assertEqual(window.detail_title.cget("text"), "Alpha utility")
                self.assertIn("Item ID: alpha", window.detail.get("1.0", "end"))
                revealed.append(geometry(window))
            return attributes(window, *args)

        with patch.object(tk.Toplevel, "attributes", observe):
            self.ui.open_editor(path)
            self.root.update()
        editor = self.ui.editor
        self.assertEqual(revealed, [geometry(editor)])
        self.assertEqual(native_cloak_state(editor), 0)
        self.assertIs(editor.focus_lastfor(), editor.tabs)
        editor.cancel_button.invoke()
        self.assertIsNone(self.ui.editor)

    def test_edit_item_cannot_shrink_past_the_footer_buttons(self):
        self.root.deiconify()
        for language in LANGUAGES:
            with self.subTest(language=language):
                self.ui.change_language(language)
                editor = self.edit_selected("Item info")
                buttons = (editor.buttons["fetch"], editor.buttons["verify"], editor.cancel_button, editor.save_button)
                pairs = tuple(zip(buttons, buttons[1:]))
                editor.geometry(f"860x{editor.winfo_height()}")
                self.root.update()
                tabs = editor.tabs
                last_tab = tabs.index("end") - 1
                tab_y = tabs.nametowidget(tabs.select()).winfo_y() // 2
                last_tab_end = max(x for x in range(tabs.winfo_width())
                                   if tabs.tk.call(tabs, "index", f"@{x},{tab_y}") == last_tab) + 1
                wide_gaps = [b.winfo_rootx() - right_edge(a) for a, b in pairs]

                editor.geometry(f"300x{editor.winfo_height()}")
                self.root.update()
                minimum_gaps = [b.winfo_rootx() - right_edge(a) for a, b in pairs]

                self.assertEqual(wide_gaps[0], wide_gaps[2])
                self.assertGreater(wide_gaps[1], wide_gaps[0])
                self.assertEqual(minimum_gaps, [8, 8, 8])
                self.assertEqual(editor.footer.winfo_rootx(), buttons[0].winfo_rootx())
                self.assertEqual(right_edge(editor.footer), right_edge(buttons[-1]))
                for button in buttons:
                    self.assertTrue(button.winfo_viewable())
                    self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth())
                self.assertEqual(tabs.tk.call(tabs, "index", f"@{last_tab_end - 1},{tab_y}"), last_tab)
            if self.ui.editor is not None:
                self.ui.editor.destroy()

    def test_recipe_fields_align_and_fill_the_available_width(self):
        self.root.deiconify()
        self.root.update()
        for language, path in (("en", Path(self.keys[0])), ("zh", Path(self.keys[0])), ("de", None)):
            with self.subTest(language=language, editing=path is not None):
                self.ui.change_language(language)
                self.ui.open_editor(path)
                editor = self.ui.editor
                tabs = {editor.tabs.tab(tab, "text"): tab for tab in editor.tabs.tabs()}
                for window_width in (None, 520, 860, 300 if path is not None else 440):
                    with self.subTest(window_width=window_width):
                        if window_width is not None:
                            editor.geometry(f"{window_width}x560")
                        self.root.update()
                        bounds = set()
                        for name in ("General", "Download options", "Source"):
                            pane = editor.nametowidget(tabs[tr(name)])
                            editor.tabs.select(pane)
                            for source in editor.source_frames if name == "Source" else (None,):
                                if source is not None:
                                    select_source(editor, source)
                                self.root.update()
                                inputs = [widget for widget in descendants(pane)
                                          if isinstance(widget, ttk.Entry) and widget.winfo_viewable()]
                                self.assertTrue(inputs)
                                if name == "General":
                                    running_exe = next(widget for widget in inputs
                                                       if widget["textvariable"] == str(editor.fields["running_exe"]))
                                    inset = pane.winfo_pixels(pane["padding"][0])
                                    self.assertEqual(right_edge(running_exe), right_edge(pane) - inset)
                                    browse = editor.browse_button
                                    self.assertTrue(browse.winfo_viewable())
                                    self.assertLessEqual(right_edge(browse), right_edge(pane) - inset)
                                    self.assertEqual(browse.winfo_rootx(), running_exe.winfo_rootx())
                                    self.assertLessEqual(running_exe.winfo_rooty() + running_exe.winfo_height(),
                                                         browse.winfo_rooty())
                                if name == "Download options":
                                    inputs.append(editor.text_area.master)
                                bounds.update((widget.winfo_rootx(), widget.winfo_width()) for widget in inputs)
                        self.assertEqual(len(bounds), 1, bounds)
                editor.destroy()

    def test_recipe_fields_share_input_height_and_tab_top_margin(self):
        self.root.deiconify()
        editor = self.edit_selected()
        tabs = editor.tabs
        panes = {tabs.tab(tab, "text"): tabs.nametowidget(tab) for tab in tabs.tabs()}
        self.root.update()
        first = min((widget for widget in descendants(panes["General"]) if isinstance(widget, ttk.Entry)),
                    key=lambda widget: widget.winfo_rooty())
        top, height = first.winfo_rooty(), first.winfo_height()
        for name in ("General", "Download options", "Source", "Item info"):
            with self.subTest(tab=name):
                pane = panes[name]
                tabs.select(pane)
                self.root.update()
                if name == "Item info":
                    self.assertEqual(editor.detail_title.master.winfo_rooty(), top)
                    continue
                inputs = [widget for widget in descendants(pane)
                          if isinstance(widget, ttk.Entry) and widget.winfo_viewable()]
                self.assertEqual(min(widget.winfo_rooty() for widget in inputs), top)
                self.assertEqual({widget.winfo_height() for widget in inputs}, {height})

        tabs.select(panes["Source"])
        self.root.update()
        source_top = None
        for name, group in editor.source_frames.items():
            with self.subTest(source=name):
                select_source(editor, name)
                self.root.update()
                inputs = [widget for widget in descendants(group)
                          if isinstance(widget, ttk.Entry) and widget.winfo_viewable()]
                first_top = min(widget.winfo_rooty() for widget in inputs)
                if source_top is None:
                    source_top = first_top
                self.assertEqual(first_top, source_top)
                self.assertEqual({widget.winfo_height() for widget in inputs}, {height})

    def test_editor_footer_buttons_share_the_larger_size(self):
        self.root.deiconify()
        self.root.update()
        self.ui.add_button.invoke()
        self.assertEqual(self.ui.editor.resizable(), (0, 0))
        save = self.ui.editor.save_button
        cancel = next(w for w in save.master.winfo_children() if w.cget("text") == tr("Cancel"))
        for label in (tr("Save"), "Save the application settings"):
            with self.subTest(label=label):
                save.configure(text=label)
                self.root.update()
                self.assertGreaterEqual(save.winfo_width(), max(save.winfo_reqwidth(), cancel.winfo_reqwidth()))
                self.assertEqual(cancel.winfo_width(), save.winfo_width())
                self.assertEqual(cancel.winfo_height(), save.winfo_height())

    def test_details_and_actions_appear_only_in_the_editor(self):
        self.root.deiconify()
        labels = {"Get updates", "Verify files"}
        for widget in descendants(self.root):
            if widget.winfo_toplevel() != self.root:
                continue
            if isinstance(widget, ttk.Button):
                self.assertNotIn(widget.cget("text"), labels | {"Check all items", "Check for updates"})
            elif isinstance(widget, tk.Text):
                self.assertNotIn(str(self.dest / "alpha"), widget.get("1.0", "end"))
        editor = self.edit_selected()
        tabs = next(w for w in descendants(editor) if isinstance(w, ttk.Notebook))
        self.assertEqual(tabs.tab(tabs.select(), "text"), "General")
        self.assertEqual([tabs.tab(tab, "text") for tab in tabs.tabs()],
                         ["General", "Download options", "Source", "Item info"])
        self.assertEqual({button.cget("text") for button in editor.buttons.values()}, labels)
        detail = editor.detail.get("1.0", "end")
        self.assertIn("https://publisher.example", detail)
        self.assertIn(str(self.dest / "alpha"), detail)
        self.assertIn("Unknown", detail)
        self.assertEqual(str(editor.detail.cget("state")), "disabled")

        find, status = editor.find_releases_button, editor.release_search_status
        for tab, source, visible in (
            ("General", "Publisher page", ()),
            ("Source", "Publisher page", ()),
            ("Source", "GitHub release", (find, status)),
            ("Item info", "GitHub release", tuple(editor.buttons.values())),
            ("Download options", "GitHub release", ()),
        ):
            with self.subTest(tab=tab, source=source):
                tabs.select(next(page for page in tabs.tabs() if tabs.tab(page, "text") == tab))
                select_source(editor, source)
                self.root.update()
                for control in (find, status, *editor.buttons.values()):
                    self.assertEqual(bool(control.winfo_viewable()), control in visible)
                for control in visible:
                    self.assertLessEqual(right_edge(control), editor.cancel_button.winfo_rootx())
                    self.assertAlmostEqual(control.winfo_rooty() + control.winfo_height() / 2,
                                           editor.save_button.winfo_rooty() + editor.save_button.winfo_height() / 2,
                                           delta=1)

    def test_editor_save_and_cancel_share_size_for_long_labels(self):
        self.root.deiconify()
        editor = self.edit_selected()
        save = editor.save_button
        cancel = next(w for w in descendants(editor) if isinstance(w, ttk.Button) and w.cget("text") == tr("Cancel"))
        for label in (tr("Save"), "Save changes to this application"):
            with self.subTest(label=label):
                save.configure(text=label)
                self.root.update()
                self.assertTrue(save.winfo_viewable())
                self.assertEqual(cancel.winfo_width(), save.winfo_width())
                self.assertEqual(cancel.winfo_height(), save.winfo_height())
                self.assertGreaterEqual(save.winfo_width(), max(save.winfo_reqwidth(), cancel.winfo_reqwidth()))

    def assert_scrollbar_visible(self, widget, visible, orient="vertical"):
        self.root.update()
        bar = next(w for w in widget.master.winfo_children()
                   if isinstance(w, ttk.Scrollbar) and str(w.cget("orient")) == orient)
        self.assertTrue(widget.winfo_viewable())
        self.assertEqual(bool(bar.winfo_ismapped()), visible)
        if visible:
            self.assertEqual(bar.get(), widget.yview() if orient == "vertical" else widget.xview())
        return bar

    def test_app_table_shows_partial_rows_on_resize_and_fits_filtered_results(self):
        recipe = json.loads(Path(self.keys[0]).read_text())
        for number in range(24):
            recipe["id"] = f"tool-{number}"
            (self.ui.catalog / f"tool-{number}.json").write_text(json.dumps(recipe))
        self.ui.reload()
        self.root.deiconify()
        tree = self.ui.tree
        card = tree.master.master
        for height, query in ((680, ""), (681, ""), (680, ""), (430, ""), (800, "tool-23"), (800, "")):
            with self.subTest(height=height, query=query):
                self.root.geometry(f"1120x{height}")
                self.ui.search.set(query)
                self.root.update()
                self.assert_scrollbar_visible(tree, not query)
                if not query:
                    self.assertEqual(card.winfo_height(), self.ui.table_area.winfo_height())
                    tree.yview_moveto(0)
                    self.root.update()
                    bottom = tree.winfo_height()
                    _, top, _, row_height = tree.bbox(tree.get_children()[0])
                    visible_pixels = (bottom - top) % row_height
                    if visible_pixels:
                        item = tree.get_children()[(bottom - top) // row_height]
                        self.assertEqual(tree.bbox(item)[1], bottom - visible_pixels)
                tree.yview_moveto(1)
                self.root.update()
                _, y, _, row_height = tree.bbox(tree.get_children()[-1])
                self.assertEqual(row_height, int(self.ui.style.lookup("Treeview", "rowheight")))
                gap = tree.winfo_height() - (y + row_height)
                self.assertGreaterEqual(gap, 0)
                self.assertLess(gap, row_height)
                if query:
                    self.assertEqual(gap, 0)

    def test_scrollbar_alignment_and_visibility_on_resize(self):
        self.root.deiconify()
        tree = self.ui.tree
        self.assert_scrollbar_visible(tree, False)
        card = tree.master.master
        self.assertEqual(right_edge(tree), right_edge(card) - 1)
        right_margin = right_edge(self.root) - right_edge(tree)
        extra = [tree.insert("", "end") for _ in range(80)]
        table_bar = self.assert_scrollbar_visible(tree, True)
        self.assertEqual(right_edge(table_bar), right_edge(card))
        tree.delete(*extra)
        self.assert_scrollbar_visible(tree, False)
        self.assertEqual(right_edge(tree), right_edge(card) - 1)

        editor = self.edit_selected("Item info")
        editor.set_app_info("alpha", "\n".join(["line"] * 12))
        editor.geometry("720x300")
        detail_bar = self.assert_scrollbar_visible(editor.detail, True)
        self.assertEqual(right_edge(editor) - right_edge(detail_bar), right_margin)
        editor.detail.yview_moveto(1)
        self.assert_scrollbar_visible(editor.detail, True)
        editor.geometry("840x700")
        self.assert_scrollbar_visible(editor.detail, False)

    def test_scrollbars_follow_edits_to_multiline_fields(self):
        self.root.deiconify()
        for tab_name in ("Download options", "Recipe JSON"):
            with self.subTest(tab=tab_name):
                if tab_name == "Recipe JSON":
                    Path(self.keys[0]).write_text("{")
                    self.ui.reload()
                    self.ui.select_view("attention")
                editor = self.edit_selected()
                tabs = next(w for w in descendants(editor) if isinstance(w, ttk.Notebook))
                tabs.select(next(tab for tab in tabs.tabs() if tabs.tab(tab, "text") == tab_name))
                field = editor.text_area
                self.assert_scrollbar_visible(field, False)
                field.insert("end", "W" * 300 + "\nfilename" * 80)
                self.assert_scrollbar_visible(field, True)
                if tab_name == "Download options":
                    self.assert_scrollbar_visible(field, True, "horizontal")
                field.delete("1.0", "end")
                self.assert_scrollbar_visible(field, False)
                if tab_name == "Download options":
                    self.assert_scrollbar_visible(field, False, "horizontal")
                editor.destroy()

    def test_selection_fetch_and_offline_batch_verification(self):
        editor = self.edit_selected()
        # Pending selection changes behind the dialog must not redirect its actions.
        self.ui.tree.selection_set(self.keys[1])
        self.root.update()
        with patch("fetch_sources.read_page", return_value="1") as page:
            reply = io.BytesIO(b"fixture")
            reply.headers = {"Content-Length": "7"}
            with patch("fetch_sources.open_url", return_value=reply):
                self.click(editor.buttons["fetch"])
            page.assert_called_once()
        live = self.dest / "alpha" / "current" / "alpha.bin"
        self.assertEqual(live.read_bytes(), b"fixture")
        live.write_bytes(b"damaged")
        with patch("fetch_sources.open_url") as network:
            self.click(editor.buttons["verify"])
            self.assertIn("SHA-256 mismatch", editor.detail.get("1.0", "end"))
            self.assertEqual(self.ui.results[self.keys[1]].status, "Unknown")
            editor.destroy()
            self.ui.more_menu.buttons["Verify all items"].invoke()
            self.wait_until_idle()
            network.assert_not_called()
        self.assertEqual(self.ui.results[self.keys[1]].status, "Repair needed")
        self.assertIn("2 of 2 processed", self.ui.status.get())

    def test_update_all_shares_three_retries_across_check_and_download(self):
        from fetch_sources import Recipe

        checks = {"alpha": 0, "beta": 0}
        downloads = {"alpha": 0, "beta": 0}
        retry_labels = {key: [] for key in self.keys}
        paint = self.ui.paint

        def record_row(key):
            paint(key)
            label = self.ui.tree.set(key, "Status")
            if label.startswith("Retry ") and label not in retry_labels[key][-1:]:
                retry_labels[key].append(label)

        resolve = Recipe.resolve

        def check(job):
            checks[job.id] += 1
            if job.id == "alpha" and checks[job.id] == 1:
                raise ValueError("Missing release version")
            return resolve(job)

        def download(url):
            name = Path(url).stem
            downloads[name] += 1
            if name == "beta" or downloads[name] < 3:
                raise OSError(f"Transfer failed on download {downloads[name]}")
            return download_fixture(url)

        with (patch("shelf_window.UPDATE_RETRY_DELAYS", (0, 0, 0)),
              patch.object(self.ui, "paint", side_effect=record_row),
              patch.object(Recipe, "resolve", check),
              patch("fetch_sources.read_page", return_value="1"),
              patch("fetch_sources.open_url", side_effect=download)):
            self.click(self.ui.all_buttons["fetch"])

        alpha, beta = (self.ui.results[key] for key in self.keys)
        self.assertEqual(checks, {"alpha": 4, "beta": 4})
        self.assertEqual(downloads, {"alpha": 3, "beta": 4})
        for key, result in zip(self.keys, (alpha, beta)):
            self.assertEqual(retry_labels[key], ["Retry 1/3", "Retry 2/3", "Retry 3/3"])
            self.assertEqual(self.ui.tree.set(key, "Status"), result.status)
        self.assertEqual(alpha.status, "Updated")
        self.assertEqual((self.dest / "alpha" / "current" / "alpha.bin").read_bytes(), b"fixture")
        self.assertEqual(beta.status, "Error")
        self.assertIn("Transfer failed on download 4", beta.detail)
        self.assertIn("Updated: 1", self.ui.status.get())
        self.assertIn("Error: 1", self.ui.status.get())

    def test_ready_download_does_not_wait_for_other_publishers(self):
        from fetch_sources import Recipe

        slow = GatedPage()
        response = GatedDownload()
        resolve = Recipe.resolve

        def check(job):
            if job.id == "beta":
                slow()
            return resolve(job)

        with (patch.object(Recipe, "resolve", check),
              patch("fetch_sources.read_page", return_value="1"),
              patch("fetch_sources.open_url", side_effect=lambda url:
                    response if url.endswith("/alpha.bin") else download_fixture(url))):
            self.ui.all_buttons["fetch"].invoke()
            try:
                self.wait_for(lambda: slow.entered.is_set() and self.keys[0] in self.ui.transfers)
                self.assertEqual(self.ui.active_items[self.keys[1]][0], "check")
                self.assertIn("·  #1", self.ui.status.get())
            finally:
                slow.resume.set()
                response.resume.set()
                self.wait_until_idle()
        self.assertEqual([self.ui.results[key].status for key in self.keys], ["Updated", "Updated"])

    def poll_catalog_now(self):
        self.root.after_cancel(self.ui.catalog_timer)
        self.ui.poll_catalog()

    def test_external_additions_reload_after_work_and_keep_the_current_view(self):
        ui = self.ui
        selected = self.keys[1]
        ui.search.set("beta")
        page = GatedPage()
        with patch("fetch_sources.read_page", page), patch("fetch_sources.open_url", side_effect=download_fixture):
            ui.all_buttons["fetch"].invoke()
            try:
                self.wait_for(page.entered.is_set)
                for name in ("beta-extra", "gamma"):
                    (ui.catalog / f"{name}.json").write_text(json.dumps({
                        "id": name, "category": "Hardware", "github": f"org/{name}", "asset_pattern": "*.zip",
                    }))
                self.poll_catalog_now()
                self.assertEqual(tuple(ui.jobs), self.keys)
            finally:
                page.resume.set()
                self.wait_until_idle()
        summary = ui.status.get()
        self.wait_for(lambda: ui.view_counts["all"].get() == "4")
        self.assertEqual(ui.category_list.set("category:Hardware", "count"), "2")
        self.assertEqual(ui.search.get(), "beta")
        self.assertCountEqual(ui.tree.get_children(), (selected, str(ui.catalog / "beta-extra.json")))
        self.assertEqual(ui.tree.selection(), (selected,))
        self.assertEqual(ui.results[selected].status, "Updated")
        self.assertEqual(ui.status.get(), summary)

    def test_first_external_recipe_is_detected_when_the_file_finishes_writing(self):
        ui = self.ui
        for key in self.keys:
            Path(key).unlink()
        ui.catalog.rmdir()
        ui.reload()
        self.assertEqual(ui.status.get(), "No items yet")
        ui.catalog.mkdir()
        path = ui.catalog / "tool.json"
        path.write_text("{")
        self.wait_for(lambda: str(path) in ui.jobs)
        path.write_text(json.dumps({"id": "tool", "github": "org/tool", "asset_pattern": "*.zip"}))
        self.wait_for(lambda: ui.tree.get_children() == (str(path),))
        self.assertEqual(ui.status.get(), "Ready")
        self.assertEqual(ui.view_counts["attention"].get(), "0")

    def test_automatic_reload_waits_for_the_editor_and_skips_unchanged_lists(self):
        ui = self.ui
        editor = self.edit_selected()
        editor.fields["name"].set("Unsaved")
        path = ui.catalog / "local.json"
        path.write_text(json.dumps({"id": "local", "local_path": "."}))
        with patch.object(ui, "reload", wraps=ui.reload) as reload_list:
            self.poll_catalog_now()
            reload_list.assert_not_called()
            self.assertEqual(editor.fields["name"].get(), "Unsaved")
            editor.destroy()
            self.poll_catalog_now()
            self.assertEqual(ui.view_counts["local"].get(), "1")
            self.poll_catalog_now()
            reload_list.assert_called_once()

    def test_external_recipe_edits_refresh_the_source_and_keep_unaffected_results(self):
        ui = self.ui
        first, second = self.keys
        ui.tree.selection_set(second)
        with (patch("fetch_sources.read_page", return_value="1"),
              patch("fetch_sources.open_url", side_effect=download_fixture)):
            self.click(ui.all_buttons["fetch"])
        self.poll_catalog_now()
        self.assertEqual(ui.results[first].status, "Updated")
        path = Path(first)
        data = json.loads(path.read_bytes())
        data.update(name="Alpha Tool", category="Hardware")
        path.write_text(json.dumps(data))
        self.poll_catalog_now()
        self.assertEqual(ui.tree.set(first, "Name"), "Alpha Tool")
        self.assertEqual(ui.category_list.set("category:Hardware", "count"), "1")
        self.assertEqual(ui.results[first].status, "Updated")

        path.write_text(json.dumps({"id": "alpha", "github": "org/tool", "asset_pattern": "*.zip"}))
        self.poll_catalog_now()
        self.assertEqual(ui.tree.set(first, "Source"), "github.com")
        self.assertEqual(ui.results[first].status, "Unknown")
        self.assertEqual(ui.tree.set(first, "Local version"), "1")
        self.assertEqual(ui.results[second].status, "Updated")
        self.assertEqual(ui.tree.selection(), (second,))
        path.unlink()
        self.poll_catalog_now()
        self.assertEqual(ui.tree.get_children(), (second,))

    def test_external_saved_versions_refresh_only_the_changed_row(self):
        ui = self.ui
        key, other = self.keys
        root = self.dest / "alpha"
        root.mkdir(parents=True)
        current, pending = root / "current.json", root / "pending.json"
        state = {"version": "1.5.3", "release": "a" * 32, "sha256": {}}
        ui.tree.selection_set(other)
        current.write_text(json.dumps(state))
        with patch("shelf_window.read_jobs") as read_jobs, patch.object(ui, "paint", wraps=ui.paint) as paint:
            self.wait_for(lambda: ui.tree.set(key, "Local version") == "1.5.3")
            self.poll_catalog_now()
            read_jobs.assert_not_called()
            paint.assert_called_once_with(key)
        self.assertEqual(ui.tree.selection(), (other,))
        pending.write_text(json.dumps({**state, "version": "1.5.4.2"}))
        self.poll_catalog_now()
        self.assertEqual(ui.tree.set(key, "Available version"), "1.5.4.2")
        self.assertEqual(ui.tree.set(key, "Status"), "Pending")
        self.assertEqual(ui.view_counts["updates"].get(), "1")
        pending.replace(current)
        self.poll_catalog_now()
        self.assertEqual(ui.tree.set(key, "Local version"), "1.5.4.2")
        self.assertEqual(ui.tree.set(key, "Available version"), "—")
        self.assertEqual(ui.view_counts["updates"].get(), "0")
        current.unlink()
        self.poll_catalog_now()
        self.assertEqual(ui.tree.set(key, "Local version"), "—")

    def test_automatic_refresh_keeps_latest_after_pruning_saved_history(self):
        ui = self.ui
        key = self.keys[0]
        current = self.dest / "alpha" / "current.json"
        with (patch("fetch_sources.read_page", return_value="1"),
              patch("fetch_sources.open_url", side_effect=download_fixture)):
            self.click(ui.all_buttons["fetch"])
            state = json.loads(current.read_bytes())
            state["history"] = [{"version": "0", "release": "b" * 32}]
            current.write_text(json.dumps(state))
            self.poll_catalog_now()
            ui.previous_versions = 0
            self.click(ui.all_buttons["fetch"])
        self.assertEqual(json.loads(current.read_bytes())["history"], [])
        self.poll_catalog_now()
        self.assertEqual(ui.results[key].status, "Latest")

    def test_external_version_saved_during_a_failed_update_is_still_detected(self):
        key = self.keys[0]

        def offline(*args, **kwargs):
            current = self.dest / "alpha" / "current.json"
            current.write_text(json.dumps({"version": "2", "release": "a" * 32, "sha256": {}}))
            raise OSError("Offline")

        with patch("fetch_sources.read_page", side_effect=offline):
            self.ui.start("fetch", key=key)
            self.wait_until_idle()
        self.poll_catalog_now()
        self.assertEqual(self.ui.tree.set(key, "Local version"), "2")

    def test_recipe_and_saved_version_changes_wait_for_the_editor(self):
        ui = self.ui
        key = self.keys[0]
        editor = self.edit_selected()
        path = Path(key)
        data = json.loads(path.read_bytes())
        path.write_text(json.dumps({**data, "name": "Renamed"}))
        root = self.dest / "alpha"
        root.mkdir(parents=True)
        (root / "current.json").write_text(json.dumps({"version": "2", "release": "b" * 32, "sha256": {}}))
        self.poll_catalog_now()
        self.assertEqual(ui.results[key].local, "-")
        editor.destroy()
        self.poll_catalog_now()
        self.assertEqual(ui.tree.set(key, "Name"), "Renamed")
        self.assertEqual(ui.tree.set(key, "Local version"), "2")

    def test_saving_one_recipe_repaints_only_its_row(self):
        path = Path(self.keys[1])
        data = json.loads(path.read_bytes())
        data["name"] = "New name"
        path.write_text(json.dumps(data), encoding="utf-8")
        with patch.object(self.ui, "paint", wraps=self.ui.paint) as paint:
            self.ui.recipe_saved(path)
        paint.assert_called_once_with(str(path))
        self.assertEqual(self.ui.tree.selection(), (str(path),))
        self.assertEqual(self.ui.tree.set(str(path), "Name"), "New name")

    def test_cancel_update_all_during_retry_wait(self):
        with (patch("shelf_window.UPDATE_RETRY_DELAYS", (60, 60, 60)),
              patch("fetch_sources.read_page", side_effect=OSError("Offline")) as read):
            self.ui.all_buttons["fetch"].invoke()
            self.wait_for(lambda: all(self.ui.tree.set(key, "Status") == "Retry 1/3" for key in self.keys))
            self.click(self.ui.all_buttons["fetch"])
            self.assertEqual(read.call_count, 2)
        self.assertIn("2 canceled", self.ui.status.get())
        self.assertTrue(all(self.ui.tree.set(key, "Status") == "Unknown" for key in self.keys))

    def test_downgrade_status_translates_in_the_app_list_and_summary(self):
        self.ui.change_language("uk")
        with patch("shelf_window.prepare_fetch", return_value=downgrade_result("2", "1", "1")):
            self.click(self.ui.all_buttons["fetch"])
        for key in self.keys:
            self.assertEqual(self.ui.tree.set(key, "Status"), "Зниження версії пропущено")
        self.assertIn("Зниження версії пропущено: 2", self.ui.status.get())
        self.assertIn("Версію 2 залишено, оскільки версія 1 старіша.",
                      self.edit_selected().detail.get("1.0", "end"))

    def test_github_rate_limit_wait_is_visible_and_cancelable(self):
        key = self.keys[0]
        Path(key).write_text(json.dumps({"id": "alpha", "github": "owner/tool", "asset_pattern": "tool.exe"}))
        self.ui.reload()
        self.ui.change_language("uk")
        self.root.deiconify()
        self.root.update()
        refresh = self.ui.relf_refresh_button
        normal_image = refresh.cget("image")
        normal_badge, disabled_badge = self.ui.relf_rate_limit_images
        badged_image = (str(normal_badge), "disabled", str(disabled_badge))

        with (patch("fetch_sources._github_reset", time() + 60),
              patch("urllib.request.OpenerDirector.open") as request):
            self.ui.start("fetch", key=key)
            try:
                self.wait_for(lambda: self.ui.status.get() == "Очікування")
                self.assertEqual(self.ui.tree.set(key, "Status"), "Очікування")
                self.wait_for(lambda: tuple(map(str, refresh.cget("image"))) == badged_image)
                self.assertTrue(refresh.instate(["disabled"]))
                x, y = refresh.winfo_width() // 2, refresh.winfo_height() // 2
                pointer = refresh.winfo_rootx() + x, refresh.winfo_rooty() + y
                tooltip = tr(str(RelfUpdateRateLimited()))
                with patch.object(refresh, "winfo_pointerxy", return_value=pointer):
                    refresh.event_generate("<Motion>", x=x, y=y)
                    self.wait_for(lambda: any(isinstance(widget, ttk.Label) and widget.winfo_ismapped()
                                              and widget.cget("text") == tooltip
                                              for widget in self.root.winfo_children()))
                    refresh.event_generate("<Leave>")
                self.assertEqual(self.ui.view_counts["progress"].get(), "1")
                self.ui.nav_buttons["progress"].invoke()
                self.assertEqual(self.ui.tree.get_children(), (key,))
            finally:
                self.ui.cancel(key)
                self.wait_until_idle()
            request.assert_not_called()
        self.wait_for(lambda: refresh.cget("image") == normal_image)
        self.assertEqual(self.ui.results[key].status, "Unknown")
        self.assertEqual(self.ui.view_counts["progress"].get(), "0")

    def test_update_all_counts_only_files_needing_download(self):
        def cached_file(url):
            response = io.BytesIO(b"cached")
            response.headers = {"Content-Length": "6"}
            return response

        with patch("fetch_sources.read_page", return_value="1"):
            with patch("fetch_sources.open_url", side_effect=cached_file):
                self.click(self.ui.all_buttons["fetch"])
            self.assertEqual([self.ui.results[key].status for key in self.keys], ["Updated", "Updated"])
            self.stage_pending_download_for(self.keys[1]).unlink()

            # Alpha is current and beta has a staged download. Insert four ISO recipes.
            names = ("amber", "delta", "epsilon", "gamma")
            for name in names:
                (self.ui.catalog / f"{name}.json").write_text(json.dumps({
                    "id": name, "page": "https://publisher.example", "version_pattern": "(1)",
                    "download": f"https://publisher.example/{name}.iso",
                }))
            self.ui.reload()
            responses = {name: GatedDownload() for name in names}
            def open_download(url):
                return responses[Path(url).stem]

            self.root.deiconify()
            with patch("fetch_sources.open_url", side_effect=open_download) as download:
                queued = str(self.ui.catalog / "gamma.json")
                self.ui.all_buttons["fetch"].invoke()
                try:
                    self.assertEqual(self.ui.tree.set(queued, "Status"), "Pending")
                    self.ui.nav_buttons["progress"].invoke()
                    self.wait_for(lambda: all(responses[name].waiting.is_set() for name in names[:3])
                                  and sum(bar.winfo_ismapped() for bar in self.ui.row_bars) == 3)
                    self.assertEqual(download.call_count, 3)
                    self.assertEqual(self.ui.tree.set(queued, "Status"), "Pending")
                    self.assertEqual(self.ui.view_counts["attention"].get(), "0")
                    self.assertEqual({Path(key).stem for key in self.ui.tree.get_children()}, set(names))
                    self.assertIn("·  #1", self.ui.status.get())
                    responses["delta"].resume.set()
                    self.wait_for(lambda: responses["gamma"].waiting.is_set() and
                                  {Path(key).stem for key in self.ui.transfers} == {"amber", "epsilon", "gamma"})
                    responses["amber"].resume.set()
                    responses["epsilon"].resume.set()
                    self.wait_for(lambda: "4 of 4 downloads" in self.ui.status.get())
                finally:
                    for response in responses.values():
                        response.resume.set()
                    self.wait_until_idle()
            self.assertCountEqual([call.args[0] for call in download.call_args_list],
                                  [f"https://publisher.example/{name}.iso" for name in names])
            self.assertEqual([self.ui.results[key].status for key in self.keys], ["Latest", "Cached"])
            for summary in ("Updated: 4", "Latest: 1", "Cached: 1"):
                self.assertIn(summary, self.ui.status.get())

    def test_update_all_shows_progress_for_four_concurrent_downloads(self):
        names = [f"transfer-{index}" for index in range(4)]
        recipe = Path(self.keys[0]).read_text()
        for name in ("early", *names):
            path = self.ui.catalog / f"{name}.json"
            path.write_text(recipe.replace("alpha", name))
        self.ui.reload()
        responses = {name: GatedDownload() for name in names}

        def download(url):
            return responses.get(Path(url).stem) or download_fixture(url)

        self.root.geometry("1100x760")
        self.root.deiconify()
        self.root.update()
        with (patch("fetch_sources.read_page", return_value="1"),
              patch("fetch_sources.open_url", side_effect=download)):
            self.ui.all_buttons["fetch"].invoke()
            self.ui.nav_buttons["progress"].invoke()
            try:
                self.wait_for(lambda: all(response.waiting.is_set() for response in responses.values())
                              and self.ui.view_counts["progress"].get() == "4"
                              and sum(bar.winfo_ismapped() for bar in self.ui.row_bars) == 4)
                self.assertCountEqual([Path(key).stem for key in self.ui.tree.get_children()], names)
            finally:
                for response in responses.values():
                    response.resume.set()
                self.wait_until_idle()
        self.assertEqual(self.ui.view_counts["progress"].get(), "0")

    def test_update_all_counts_uncached_windows_iso_as_a_download(self):
        image = GatedDownload()
        checksum = hashlib.sha256(image.getvalue()).hexdigest()
        release_page = f"version=25H2 sha256={checksum}"
        windows_key, _ = self.keys
        Path(windows_key).write_text(json.dumps({
            "id": "test-image", "page": "https://www.microsoft.com/en-us/software-download/windows11",
            "version_pattern": r"version=(\S+)", "sha256_pattern": r"sha256=(\S+)",
            "download_resolver": "windows-11-english-x64", "filename": "image-{version}.iso",
        }))
        self.ui.reload()

        response = GatedDownload()
        with (
            patch("fetch_sources.open_windows_iso", return_value=image) as microsoft_download,
            patch("fetch_sources.read_page",
                  side_effect=lambda url: "1" if url == "https://publisher.example" else release_page),
            patch("fetch_sources.open_url", return_value=response) as download,
        ):
            self.ui.all_buttons["fetch"].invoke()
            try:
                self.wait_for(lambda: set(self.ui.transfers) == set(self.keys))
                self.assertTrue(self.ui.status.get().endswith("of 2 downloads"), self.ui.status.get())
            finally:
                image.resume.set()
                response.resume.set()
                self.wait_until_idle()
            self.assertEqual([self.ui.results[key].status for key in self.keys], ["Updated", "Updated"])
            microsoft_download.assert_called_once_with("25H2", checksum, "")
            download.assert_called_once_with("https://publisher.example/beta.bin")
        installed = self.dest / "test-image" / "current" / "image-25H2.iso"
        self.assertEqual(installed.read_bytes(), b"download")

    def test_fetch_displays_percentage_and_cached_fetch_keeps_progress_hidden(self):
        self.root.deiconify()
        self.ui.change_language("uk")
        editor = self.edit_selected("Item info")
        self.root.update()
        gc.collect()
        progress_widgets = (self.ui.download_progress, editor.download_progress)
        row_bar, tree, key = self.ui.row_bars[0], self.ui.tree, self.keys[0]

        def bar_in_status_cell():
            cell = tree.bbox(key, "Status")
            if not cell or not row_bar.winfo_ismapped():
                return False
            x, y, width, height = cell
            left, top = row_bar.winfo_x(), row_bar.winfo_y()
            return (x <= left < left + row_bar.winfo_width() <= x + width
                    and y <= top < top + row_bar.winfo_height() <= y + height)

        response = GatedDownload()
        with (
            patch("fetch_sources.read_page", return_value="1"),
            patch("fetch_sources.open_url", return_value=response),
        ):
            editor.buttons["fetch"].invoke()
            try:
                self.wait_for(lambda: response.waiting.is_set() and all(
                    progress.winfo_manager() == "grid"
                    and float(progress.bar["value"]) == 50
                    for progress in progress_widgets
                ))
                self.assertEqual(self.ui.tree.set(self.keys[0], "Status"),
                                 tr("{action}…", action=tr("Downloading")))
                for progress in progress_widgets:
                    self.assertEqual(str(progress.bar["mode"]), "determinate")
                    self.assertEqual(float(progress.bar["maximum"]), 100)
                    self.assertEqual(progress.percent.cget("text"), "50%")

                self.wait_for(bar_in_status_cell)
                self.assertEqual(str(row_bar["mode"]), "determinate")
                self.assertAlmostEqual(float(row_bar["value"]) / float(row_bar["maximum"]), 0.5)
                self.ui.column_menu.buttons["Status"].invoke()
                self.wait_for(lambda: not row_bar.winfo_ismapped())
                self.ui.column_menu.buttons["Status"].invoke()
                self.wait_for(bar_in_status_cell)
                self.ui.search.set("beta")
                self.wait_for(lambda: not row_bar.winfo_ismapped())
                self.ui.search.set("")
                self.wait_for(bar_in_status_cell)

                self.root.geometry("760x430")
                self.root.update()
                self.wait_for(bar_in_status_cell)
                extra = [tree.insert("", "end") for _ in range(40)]
                tree.yview_moveto(1)
                self.wait_for(lambda: not row_bar.winfo_ismapped())
                tree.see(key)
                self.wait_for(bar_in_status_cell)
                tree.delete(*extra)
            finally:
                response.resume.set()
                self.wait_until_idle()

            target = self.dest / "alpha" / "current" / "alpha.bin"
            self.assertEqual(target.read_bytes(), b"download")
            self.assertEqual(self.ui.results[self.keys[0]].status, "Updated")
            self.assertTrue(all(not progress.winfo_manager() for progress in progress_widgets))
            self.assertFalse(row_bar.winfo_manager())

            # Repairing publication from the verified cache performs no transfer.
            self.stage_pending_download_for(key).unlink()
            shown = []
            for progress in (*progress_widgets, row_bar):
                progress.bind("<Map>", lambda event: shown.append(event.widget))
            with patch("fetch_sources.open_url") as network:
                self.click(editor.buttons["fetch"])
                self.root.update()
                network.assert_not_called()
            self.assertEqual(self.ui.results[self.keys[0]].status, "Cached")
            self.assertEqual(target.read_bytes(), b"download")
            self.assertEqual(shown, [])
            self.assertTrue(all(not progress.winfo_manager() for progress in progress_widgets))

    def test_unknown_download_length_animates_and_error_clears_progress(self):
        self.root.deiconify()
        editor = self.edit_selected("Item info")
        self.root.update()
        gc.collect()
        progress_widgets = (self.ui.download_progress, editor.download_progress)
        response = GatedDownload(content_length=False, fail=True)
        with (
            patch("fetch_sources.read_page", return_value="1"),
            patch("fetch_sources.open_url", return_value=response),
        ):
            editor.buttons["fetch"].invoke()
            try:
                self.wait_for(lambda: response.waiting.is_set() and all(
                    progress.winfo_manager() == "grid" for progress in progress_widgets
                ))
                self.assertTrue(self.ui.status.get().endswith("1 of 1 download"), self.ui.status.get())
                self.assertEqual(self.ui.tree.set(self.keys[0], "Status"),
                                 tr("{action}…", action=tr("Downloading")))
                for progress in progress_widgets:
                    self.assertEqual(str(progress.bar["mode"]), "indeterminate")
                    self.assertEqual(progress.percent.cget("text"), "")
                row_bar = self.ui.row_bars[0]
                self.wait_for(row_bar.winfo_ismapped)
                self.assertEqual(str(row_bar["mode"]), "indeterminate")
                bars = [*(progress.bar for progress in progress_widgets), row_bar]
                values = [float(bar["value"]) for bar in bars]
                self.wait_for(lambda: all(
                    float(bar["value"]) != value for bar, value in zip(bars, values)
                ))
            finally:
                response.resume.set()
                self.wait_until_idle()

        result = self.ui.results[self.keys[0]]
        self.assertEqual(result.status, "Error")
        self.assertIn("Interrupted download", result.detail)
        self.assertEqual(self.ui.tree.set(self.keys[0], "Status"), tr("Error"))
        self.assertTrue(all(not progress.winfo_manager() for progress in progress_widgets))
        self.assertFalse(row_bar.winfo_manager())
        self.assertFalse((self.dest / "alpha" / "current" / "alpha.bin").exists())
        self.assertFalse(editor.buttons["fetch"].instate(["disabled"]))

    def test_source_error_highlight_follows_theme_and_clears_after_retry(self):
        editor = self.edit_selected("Item info")
        row = self.keys[0]
        with patch("fetch_sources.read_page", return_value="missing version"):
            self.click(editor.buttons["fetch"])
        self.assertEqual(self.ui.results[row].status, "Source error")
        self.assertTrue(self.ui.tree.tag_has("error", row))
        start, end = editor.detail.tag_ranges("error")
        self.assertEqual(editor.detail.get(start, end).strip(), tr(self.ui.results[row].detail))

        for mode in ("Dark", "Light"):
            self.ui.mode.set(mode)
            self.ui.refresh_theme()
            color = self.ui.palette.error
            self.assertEqual(str(self.ui.tree.tag_configure("error", "foreground")), color)
            self.assertEqual(editor.detail.tag_cget("error", "foreground"), color)

        with patch("fetch_sources.read_page", return_value="1"), patch("fetch_sources.open_url", side_effect=download_fixture):
            self.click(editor.buttons["fetch"])
        self.assertFalse(self.ui.tree.tag_has("error", row))
        self.assertFalse(editor.detail.tag_ranges("error"))

    def test_editor_drafts_and_closing_during_an_update(self):
        editor = self.edit_selected()
        path = Path(self.keys[0])
        saved = path.read_bytes()
        with patch("fetch_sources.read_page", return_value="1") as page, patch("fetch_sources.open_url", side_effect=download_fixture):
            editor.fields["id"].set("draft")
            editor.buttons["fetch"].invoke()
            self.assertFalse(self.ui.busy)
            page.assert_not_called()
            self.assertIn("save", editor.error.get().lower())
            self.assertEqual(editor.fields["id"].get(), "draft")

            editor.fields["id"].set("alpha")
            editor.buttons["fetch"].invoke()
            self.assertTrue(self.ui.busy)
            self.assertTrue(all(b.instate(["disabled"]) for b in editor.buttons.values()))
            editor.save()
            self.assertTrue(editor.winfo_exists())
            self.assertEqual(path.read_bytes(), saved)
            editor.destroy()
            self.wait_until_idle()
            page.assert_called_once()
        self.assertEqual(self.ui.tree.set(self.keys[0], "Status"), "Updated")
        self.assertIn("Updated", self.edit_selected().detail.get("1.0", "end"))

    def test_update_all_without_a_selection(self):
        self.ui.tree.selection_remove(*self.ui.tree.selection())
        self.root.update()
        with patch("fetch_sources.read_page", return_value="1") as page, patch("fetch_sources.open_url", side_effect=download_fixture):
            self.ui.all_buttons["fetch"].invoke()
            self.assertTrue(self.ui.busy)
            self.assertEqual(self.ui.all_buttons["fetch"].cget("text"), "Cancel")
            self.assertTrue(self.ui.all_buttons["fetch"].instate(["!disabled"]))
            self.assertTrue(self.ui.edit_button.instate(["disabled"]))
            for label in ("Reload", "Verify all items"):
                self.assertTrue(self.ui.more_menu.buttons[label].instate(["disabled"]))
            self.wait_until_idle()
            self.assertEqual(page.call_count, 2)
        self.assertEqual([self.ui.results[k].status for k in self.keys],
                         ["Updated", "Updated"])
        self.assertEqual(self.ui.tree.selection(), ())

    def test_update_selected_targets_only_the_app_selected_at_click(self):
        ui, tree = self.ui, self.ui.tree
        first, second = self.keys
        button = ui.all_buttons["fetch_selected"]
        tree.selection_remove(*tree.selection())
        self.root.update()
        self.assertTrue(button.instate(["disabled"]))
        button.invoke()
        self.assertFalse(ui.busy)

        tree.selection_set(second)
        self.root.update()
        self.assertTrue(button.instate(["!disabled"]))
        publisher = GatedPage()
        with (patch("fetch_sources.read_page", side_effect=publisher) as check,
              patch("fetch_sources.open_url", side_effect=download_fixture) as download):
            button.invoke()
            try:
                self.wait_for(publisher.entered.is_set)
                tree.selection_set(first)
                self.root.update()
                self.assertEqual(button.cget("text"), "Cancel")
                self.assertTrue(button.instate(["!disabled"]))
                self.assertTrue(ui.all_buttons["fetch"].instate(["disabled"]))
            finally:
                publisher.resume.set()
                self.wait_until_idle()
            check.assert_called_once()
            download.assert_called_once_with("https://publisher.example/beta.bin")
        self.assertEqual(ui.results[first].status, "Unknown")
        self.assertEqual(ui.results[second].status, "Updated")
        self.assertIn("Update selected finished", ui.status.get())
        ui.change_language("uk")
        self.assertEqual(button.cget("text"), "Оновити вибрану програму")

    def test_cancel_bulk_work_stops_active_app_and_skips_rest(self):
        self.root.deiconify()
        self.root.update()
        previous = self.ui.results.copy()
        publisher = GatedPage()
        with (patch("fetch_sources.read_page", side_effect=publisher) as page,
              patch("fetch_sources.open_url") as download):
            button = self.ui.all_buttons["fetch"]
            original_size = button.winfo_width(), button.winfo_height()
            button.invoke()
            try:
                self.wait_for(lambda: page.call_count == 2)
                self.root.update_idletasks()
                self.assertEqual(button.cget("text"), "Cancel")
                self.assertEqual((button.winfo_width(), button.winfo_height()), original_size)
                self.assertTrue(button.instate(["!disabled"]))
                button.invoke()
                self.wait_until_idle()
            finally:
                publisher.resume.set()
                self.wait_until_idle()
            self.assertEqual(page.call_count, 2)
            download.assert_not_called()
        self.assertEqual(self.ui.results, previous)
        self.assertEqual(button.cget("text"), "Update all items")
        self.assertEqual((button.winfo_width(), button.winfo_height()), original_size)
        self.assertTrue(all(b.instate(["!disabled"]) for b in self.ui.all_buttons.values()
                            if b.winfo_ismapped()))
        self.assertIn("0 of 2 processed, 2 canceled", self.ui.status.get())
        self.assertEqual(self.ui.view_counts["progress"].get(), "0")

    def test_footer_refresh_tooltip_requires_the_pointer_over_the_button(self):
        self.root.deiconify()
        self.root.update()
        refresh = self.ui.relf_refresh_button
        x, y = refresh.winfo_width() // 2, refresh.winfo_height() // 2
        over_button = (refresh.winfo_rootx() + x, refresh.winfo_rooty() + y)
        off_button = (self.ui.tree.winfo_rootx() + 10, self.ui.tree.winfo_rooty() + 10)

        def tip_visible():
            return any(isinstance(widget, ttk.Label) and widget.winfo_ismapped()
                       and widget.cget("text") == tr("Check for Relf updates")
                       for widget in self.root.winfo_children())

        with patch.object(refresh, "winfo_pointerxy", return_value=off_button) as pointer:
            refresh.event_generate("<Motion>", x=x, y=y)
            self.root.after(600, self.root.quit)
            self.root.mainloop()
            self.assertFalse(tip_visible())

            pointer.return_value = over_button
            refresh.event_generate("<Motion>", x=x, y=y)
            self.wait_for(tip_visible)

            pointer.return_value = off_button
            self.wait_for(lambda: not tip_visible())

    def test_footer_refresh_shows_rate_limit_until_it_expires(self):
        self.root.deiconify()
        self.root.update()
        refresh = self.ui.relf_refresh_button
        resting_image = refresh.cget("image")
        x, y = refresh.winfo_width() // 2, refresh.winfo_height() // 2
        over_button = (refresh.winfo_rootx() + x, refresh.winfo_rooty() + y)
        rate_limit = RelfUpdateRateLimited(reset_known=True)
        deadline = monotonic() + 3

        def tip_visible(text):
            return any(isinstance(widget, ttk.Label) and widget.winfo_ismapped() and widget.cget("text") == text
                       for widget in self.root.winfo_children())

        with (patch("shelf_window.relf_executable", return_value=self.dest.parent / "Relf.exe"),
              patch("shelf_window.check_for_update", side_effect=rate_limit),
              patch("shelf_window.github_wait_seconds", side_effect=lambda: max(0, deadline - monotonic())),
              patch.object(refresh, "winfo_pointerxy", return_value=over_button)):
            self.ui.check_relf_updates(manual=False)
            self.wait_for(lambda: self.ui.relf_refresh_timer is None)
            self.assertNotEqual(refresh.cget("image"), resting_image)
            normal, disabled = self.ui.relf_rate_limit_images
            self.assertEqual(tuple(map(str, refresh.cget("image"))), (str(normal), "disabled", str(disabled)))
            self.assertEqual(normal.width(), self.ui.images[refresh][0].width())
            self.assertFalse(refresh.instate(["disabled"]))

            refresh.event_generate("<Motion>", x=x, y=y)
            self.wait_for(lambda: tip_visible(str(rate_limit)))
            self.wait_for(lambda: tip_visible("Check for Relf updates"))
            self.assertEqual(refresh.cget("image"), resting_image)

    def test_footer_refresh_checks_github_again_and_shows_the_latest_version(self):
        refresh = self.ui.relf_refresh_button
        notice = self.ui.relf_update_button
        self.root.deiconify()
        self.root.update()
        installed = next(label for label in refresh.master.winfo_children()
                         if isinstance(label, ttk.Label) and label.cget("text") == f"v{__version__}")
        self.assertTrue(refresh.winfo_ismapped())
        self.assertEqual(refresh.cget("text"), tr("Check for Relf updates"))
        self.assertEqual(str(refresh.cget("compound")), "image")
        self.assertEqual(self.ui.images[refresh][0].width(), self.ui.images[notice][0].width())
        for label in (self.ui.count, installed, self.ui.download_progress.percent):
            self.assertEqual(self.ui.style.lookup(label.cget("style"), "font"),
                             self.ui.style.lookup(notice.cget("style"), "font"))
        self.assertFalse(notice.winfo_ismapped())
        self.assertEqual(installed.winfo_x() - refresh.winfo_x() - refresh.winfo_width(), 2)

        with (patch("shelf_window.relf_executable", return_value=self.dest.parent / "Relf.exe"),
              patch("shelf_update.read_page") as page):
            for version in ("0.45.0", "0.45.1"):
                page.return_value = json.dumps({"tag_name": f"v{version}"})
                point = {"x": refresh.winfo_width() // 2, "y": refresh.winfo_height() // 2}
                refresh.event_generate("<Enter>", **point)
                refresh.event_generate("<ButtonPress-1>", **point)
                refresh.event_generate("<ButtonRelease-1>", **point)
                self.assertTrue(refresh.instate(["disabled"]))
                self.wait_for(lambda: self.ui.relf_dialog is not None)
                dialog = self.ui.relf_dialog
                self.assertTrue(refresh.instate(["disabled"]))
                self.assertEqual(dialog.heading.cget("text"), "Relf is up to date.")
                self.assertEqual(dialog.detail.cget("text"), f"Last checked release: v{version}")
                dialog.destroy()
                self.assertTrue(refresh.instate(["!disabled"]))
                page.assert_called_once_with(LATEST_RELEASE, headers={"Cache-Control": "no-cache"})
                page.reset_mock()

    def test_footer_refresh_finishes_a_full_turn_after_fast_checks(self):
        self.root.deiconify()
        self.root.update()
        refresh = self.ui.relf_refresh_button
        resting_image = refresh.cget("image")
        frames = self.ui.relf_refresh_frames
        expected_images = [(normal, "disabled", disabled) for normal, disabled in frames[1:] + frames[:1]]
        for start in (refresh.invoke, self.ui.check_relf_updates_periodically):
            with (self.subTest(start=start.__name__),
                  patch("shelf_window.relf_executable", return_value=self.dest.parent / "Relf.exe"),
                  patch.object(self.ui, "run_relf_update_task") as run,
                  patch.object(refresh, "configure", wraps=refresh.configure) as configure):
                start()
                self.assertTrue(refresh.instate(["disabled"]))
                self.assertNotEqual(refresh.cget("image"), resting_image)
                finish = run.call_args.args[1]
                finish((__version__, None), None)
                self.assertFalse(self.ui.relf_checking)
                self.assertNotEqual(refresh.cget("image"), resting_image)
                self.wait_for(lambda: self.ui.relf_refresh_timer is None)
                self.assertEqual(refresh.cget("image"), resting_image)
                self.assertEqual([call.kwargs["image"] for call in configure.call_args_list
                                  if "image" in call.kwargs], expected_images)
                if self.ui.relf_dialog is not None:
                    self.ui.relf_dialog.destroy()

    def test_footer_refresh_keeps_turning_until_an_automatic_check_finishes(self):
        refresh = self.ui.relf_refresh_button
        resting_image = refresh.cget("image")
        with (patch("shelf_window.relf_executable", return_value=self.dest.parent / "Relf.exe"),
              patch.object(self.ui, "run_relf_update_task") as run):
            self.ui.check_relf_updates_periodically()
            self.wait_for(lambda: refresh.cget("image") == resting_image)
            self.wait_for(lambda: refresh.cget("image") != resting_image)
            self.assertTrue(refresh.instate(["disabled"]))
            self.wait_for(lambda: refresh.cget("image") == resting_image)
            run.call_args.args[1]((__version__, None), None)
            self.assertIsNone(self.ui.relf_refresh_timer)
            self.assertEqual(refresh.cget("image"), resting_image)
            self.assertTrue(refresh.instate(["!disabled"]))

    def test_relf_update_result_waits_for_open_options(self):
        request = GatedPage()

        def check():
            request()
            return "0.45.0", None

        self.root.deiconify()
        with (patch("shelf_window.relf_executable", return_value=self.dest.parent / "Relf.exe"),
              patch("shelf_window.check_for_update", side_effect=check)):
            self.ui.check_relf_updates()
            try:
                self.wait_for(request.entered.is_set)
                self.ui.open_options()
                options = self.ui.options
            finally:
                request.resume.set()
            self.wait_for(lambda: self.ui.status.get() == "Relf is up to date.")
            self.wait_for(lambda: self.ui.relf_refresh_timer is None)
            self.assertIsNone(self.ui.relf_dialog)
            self.assertIs(self.root.grab_current(), options)
            options.close_button.invoke()
            self.wait_for(lambda: self.ui.relf_dialog is not None)
            dialog = self.ui.relf_dialog
            self.assertIs(self.root.grab_current(), dialog)
            self.assertFalse(self.ui.relf_checking)
            dialog.destroy()
            self.assertIsNone(self.root.grab_current())

    def test_relf_update_downloads_before_the_notice_and_installs_when_rate_limited(self):
        release = RelfUpdate("1.0.0", "- A new release", 8, hashlib.sha256(b"download").hexdigest())
        executable = self.dest.parent / "Relf.exe"
        notice = self.ui.relf_update_button
        progress = self.ui.download_progress
        response = GatedDownload()
        verification = GatedPage()
        helper = object()
        rate_limit = RelfUpdateRateLimited()

        def verify_version(_):
            verification()
            return release.version

        with (patch("shelf_window.relf_executable", return_value=executable),
              patch("shelf_window.check_for_update", side_effect=[(release.version, release), rate_limit]) as check,
              patch("shelf_update.open_url", return_value=response) as download,
              patch("shelf_update.windows_product_version", side_effect=verify_version),
              patch("shelf_update.start_update_helper", return_value=helper) as restart,
              patch.object(self.ui, "exit_window") as close):
            self.root.deiconify()
            self.ui.check_relf_updates_periodically()
            try:
                self.wait_for(lambda: response.waiting.is_set() and progress.percent["text"] == "50%")
                self.assertTrue(progress.winfo_ismapped())
                self.assertEqual(self.ui.status.get(), "Downloading Relf v1.0.0…")
                self.assertFalse(notice.winfo_ismapped())
                response.resume.set()
                self.wait_for(lambda: verification.entered.is_set() and self.ui.status.get() == "Verifying…")
                self.assertEqual(progress.percent["text"], "100%")
                self.assertTrue(progress.winfo_ismapped())
                self.assertFalse(notice.winfo_ismapped())
                restart.assert_not_called()
            finally:
                response.resume.set()
                verification.resume.set()

            self.wait_for(notice.winfo_ismapped)
            self.assertFalse(progress.winfo_ismapped())
            self.assertEqual(set(self.ui.jobs), set(self.keys))
            check.assert_called_once_with()
            download.assert_called_once()
            notice_font = self.ui.style.lookup(notice.cget("style"), "font")
            notice_center = notice.winfo_y() + notice.winfo_height() // 2
            for label in notice.master.winfo_children():
                if isinstance(label, ttk.Label):
                    self.assertEqual(self.ui.style.lookup(label.cget("style"), "font"), notice_font)
                    self.assertEqual(label.winfo_y() + label.winfo_height() // 2, notice_center)

            self.assertEqual(read_cached_release(self.ui.relf_release_file), (release.version, release))
            notice.invoke()
            dialog = self.ui.relf_dialog
            self.assertIsNotNone(dialog)
            self.assertEqual(dialog.heading.cget("text"), "Relf v1.0.0 is available")
            self.assertTrue(dialog.install.instate(["!disabled"]))
            check.assert_called_once_with()
            download.assert_called_once()
            dialog.destroy()

            self.ui.check_relf_updates(manual=False)
            self.assertTrue(notice.winfo_ismapped())
            self.assertTrue(notice.instate(["!disabled"]))
            notice.invoke()
            self.assertIsNone(self.ui.relf_dialog)
            self.wait_for(lambda: not self.ui.relf_checking)
            dialog = self.ui.relf_dialog
            self.assertIsNotNone(dialog)
            self.assertEqual(dialog.heading.cget("text"), "Last checked release: v1.0.0")
            self.assertIn(str(rate_limit), dialog.detail.cget("text"))
            self.assertTrue(dialog.detail.winfo_ismapped())
            self.assertTrue(dialog.notes.winfo_ismapped())
            self.assertEqual(dialog.notes.get("1.0", "end-1c"), release.notes)
            self.assertTrue(dialog.install.instate(["!disabled"]))
            restart.assert_not_called()
            dialog.install.invoke()
            self.wait_for(lambda: close.called)
            self.assertIsNone(self.ui.relf_dialog)
            self.assertEqual(check.call_count, 2)
            download.assert_called_once()
            restart.assert_called_once()
            self.assertEqual(restart.call_args.args[0], executable)
            self.assertEqual((restart.call_args.args[1] / "Relf.exe").read_bytes(), b"download")
            self.assertIs(self.ui.relf_update_helper, helper)

    def test_relf_update_download_failure_hides_notice_until_manual_retry(self):
        release = RelfUpdate("1.0.0", "", 8, "a" * 64)
        stage = self.dest.parent / ".relf-update-test"
        stage.mkdir()
        (stage / "Relf.exe").write_bytes(b"download")
        notice = self.ui.relf_update_button
        menu_action = self.ui.more_menu.buttons["Check for Relf updates"]
        with (patch("shelf_window.relf_executable", return_value=self.dest.parent / "Relf.exe"),
              patch("shelf_window.check_for_update", return_value=(release.version, release)),
              patch("shelf_window.stage_update", side_effect=[OSError("Interrupted download"), stage]) as download):
            self.ui.check_relf_updates(manual=False)
            self.wait_for(lambda: self.ui.status.get() == "Could not update Relf: Interrupted download")
            self.assertFalse(self.ui.download_progress.winfo_manager())
            self.assertFalse(notice.winfo_manager())
            self.assertIsNone(self.ui.relf_dialog)
            menu_action.invoke()
            self.wait_for(lambda: not self.ui.relf_checking)
            self.assertEqual(self.ui.relf_dialog.heading.cget("text"), "Relf v1.0.0 is available")
            self.assertTrue(self.ui.relf_dialog.install.instate(["!disabled"]))
            self.assertEqual(notice.winfo_manager(), "grid")
            self.assertTrue(notice.instate(["!disabled"]))
            self.ui.relf_dialog.destroy()
            self.ui.relf_refresh_button.invoke()
            self.assertEqual(notice.winfo_manager(), "grid")
            self.assertTrue(notice.instate(["disabled"]))
            self.wait_for(lambda: not self.ui.relf_checking)
            self.assertTrue(self.ui.relf_dialog.install.instate(["!disabled"]))
            self.assertEqual(download.call_count, 2)

    def test_relf_update_window_waits_for_a_newer_release_to_be_ready(self):
        previous = RelfUpdate("1.0.0", "Old notes", 8, "a" * 64)
        latest = RelfUpdate("1.1.0", "New notes", 8, "b" * 64)
        stages = [self.dest.parent / f".relf-update-test-{release.version}" for release in (previous, latest)]
        for stage in stages:
            stage.mkdir()
            (stage / "Relf.exe").write_bytes(b"download")
        request = GatedPage()
        download = GatedPage()

        def check_latest():
            request()
            return latest.version, latest

        def stage_latest(*args, **kwargs):
            download()
            return stages[1]

        def hover_notice(notice, version):
            def visible_tip():
                return next((widget for widget in self.root.winfo_children()
                             if isinstance(widget, ttk.Label) and widget.winfo_ismapped()
                             and widget.cget("text") == f"Relf v{version} is available"), None)

            x, y = notice.winfo_width() // 2, notice.winfo_height() // 2
            pointer = notice.winfo_rootx() + x, notice.winfo_rooty() + y
            with patch.object(notice, "winfo_pointerxy", return_value=pointer):
                notice.event_generate("<Motion>", x=x, y=y)
                self.wait_for(visible_tip)
                return visible_tip()

        with (patch("shelf_window.relf_executable", return_value=self.dest.parent / "Relf.exe"),
              patch("shelf_window.check_for_update", return_value=(previous.version, previous)) as check,
              patch("shelf_window.stage_update", return_value=stages[0]) as stage):
            self.root.deiconify()
            self.ui.check_relf_updates(manual=False)
            notice = self.ui.relf_update_button
            self.wait_for(notice.winfo_ismapped)
            self.assertEqual(self.ui.relf_refresh_button.winfo_rootx() - right_edge(notice), 8)
            previous_tip = hover_notice(notice, previous.version)
            check.side_effect = check_latest
            stage.side_effect = stage_latest
            self.ui.more_menu.buttons["Check for Relf updates"].invoke()
            try:
                self.wait_for(request.entered.is_set)
                self.assertIsNone(self.ui.relf_dialog)
                self.assertTrue(notice.winfo_ismapped())
                self.assertTrue(notice.instate(["disabled"]))
                request.resume.set()
                self.wait_for(download.entered.is_set)
                self.assertIsNone(self.ui.relf_dialog)
                self.assertTrue(notice.winfo_ismapped())
                self.assertTrue(notice.instate(["disabled"]))
                self.wait_for(lambda: not previous_tip.winfo_exists())
            finally:
                request.resume.set()
                download.resume.set()

            self.wait_for(lambda: self.ui.relf_dialog is not None)
            dialog = self.ui.relf_dialog
            self.assertEqual(dialog.heading.cget("text"), "Relf v1.1.0 is available")
            self.assertEqual(dialog.notes.get("1.0", "end-1c"), latest.notes)
            self.assertTrue(dialog.install.instate(["!disabled"]))
            self.assertEqual(self.ui.relf_pending, (latest, stages[1]))
            self.assertFalse(stages[0].exists())
            self.assertEqual(check.call_count, 2)
            dialog.destroy()
            self.wait_for(notice.winfo_ismapped)
            hover_notice(notice, latest.version)

    def test_relf_update_window_shows_the_saved_release_after_reopening(self):
        rate_limit = RelfUpdateRateLimited()
        with (patch("shelf_window.relf_executable", return_value=self.dest.parent / "Relf.exe"),
              patch("shelf_window.check_for_update", side_effect=[("0.45.0", None), rate_limit])):
            self.ui.check_relf_updates(manual=False)
            self.wait_for(lambda: not self.ui.relf_checking)
            second = tk.Toplevel(self.root)
            self.addCleanup(second.destroy)
            reopened = ShelfWindow(second, self.ui.catalog, self.dest, self.ui.targets,
                                   appearance_file=self.appearance)
            reopened.more_menu.buttons["Check for Relf updates"].invoke()
            self.wait_for(lambda: not reopened.relf_checking)
            dialog = reopened.relf_dialog
            self.assertEqual(dialog.heading.cget("text"), "Last checked release: v0.45.0")
            self.assertIn(str(rate_limit), dialog.detail.cget("text"))
            self.assertEqual([child.cget("text") for child in descendants(dialog) if isinstance(child, ttk.Button)],
                             ["Close"])

    def test_relf_update_window_offers_only_close_when_rate_limited_on_first_check(self):
        rate_limit = RelfUpdateRateLimited()
        with (patch("shelf_window.relf_executable", return_value=self.dest.parent / "Relf.exe"),
              patch("shelf_window.check_for_update", side_effect=rate_limit),
              patch("shelf_window.stage_update") as stage):
            self.ui.more_menu.buttons["Check for Relf updates"].invoke()
            self.wait_for(lambda: self.ui.relf_dialog is not None)
            dialog = self.ui.relf_dialog
            self.assertIn(str(rate_limit), dialog.heading.cget("text"))
            self.assertEqual([child.cget("text") for child in descendants(dialog) if isinstance(child, ttk.Button)],
                             ["Close"])
            stage.assert_not_called()

    def test_relf_automatically_downloads_the_saved_release_on_a_rate_limited_startup(self):
        payload = b"download"
        release = RelfUpdate("1.0.0", "Saved release notes", len(payload), hashlib.sha256(payload).hexdigest())
        executable = self.dest.parent / "Relf.exe"
        response = GatedDownload()
        rate_limit = RelfUpdateRateLimited()
        with patch("shelf_window.relf_executable", return_value=executable):
            with (patch("shelf_window.check_for_update", return_value=(release.version, release)),
                  patch("shelf_window.stage_update", side_effect=OSError("Interrupted download"))):
                self.ui.check_relf_updates(manual=False)
                self.wait_for(lambda: not self.ui.relf_checking)
                self.assertIsNone(self.ui.relf_pending)
            second = tk.Toplevel(self.root)
            self.addCleanup(second.destroy)
            reopened = ShelfWindow(second, self.ui.catalog, self.dest, self.ui.targets,
                                   appearance_file=self.appearance)
            with (patch("shelf_window.check_for_update", side_effect=rate_limit),
                  patch("shelf_update.open_url", return_value=response) as download,
                  patch("shelf_update.windows_product_version", return_value=release.version)):
                reopened.check_relf_updates(manual=False)
                try:
                    self.wait_for(response.waiting.is_set)
                    self.assertFalse(reopened.relf_update_button.winfo_manager())
                    self.assertIsNone(reopened.relf_dialog)
                    reopened.more_menu.buttons["Check for Relf updates"].invoke()
                    self.assertIsNone(reopened.relf_dialog)
                finally:
                    response.resume.set()
                self.wait_for(lambda: reopened.relf_dialog is not None)
                dialog = reopened.relf_dialog
                self.assertEqual(reopened.relf_update_button.winfo_manager(), "grid")
                self.assertEqual(dialog.heading.cget("text"), "Last checked release: v1.0.0")
                self.assertIn(str(rate_limit), dialog.detail.cget("text"))
                self.assertTrue(dialog.install.instate(["!disabled"]))
                metadata, stage = reopened.relf_pending
                self.assertEqual(metadata, release)
                self.assertEqual((stage / "Relf.exe").read_bytes(), payload)
                download.assert_called_once_with("https://github.com/notuxius/refl/releases/download/v1.0.0/Relf.exe")

    def test_closing_relf_keeps_a_resumable_self_update_outside_staging(self):
        release = RelfUpdate("1.0.0", "", 8, hashlib.sha256(b"download").hexdigest())
        executable = self.dest.parent / "Relf.exe"
        response = GatedDownload()
        with (patch("shelf_window.relf_executable", return_value=executable),
              patch("shelf_window.check_for_update", return_value=(release.version, release)),
              patch("shelf_update.open_url", return_value=response)):
            self.ui.check_relf_updates(manual=False)
            try:
                self.wait_for(lambda: self.ui.download_progress.percent["text"] == "50%")
                staging = self.ui.relf_staging
                close_event = tk.Event()
                close_event.widget = self.root
                self.ui.on_destroy(close_event)
                self.assertEqual(staging.result(timeout=5), (None, None))
                self.assertFalse(list(executable.parent.glob(".relf-update-*")))
                self.assertEqual((executable.parent / ".relf-download/.download.part").read_bytes(), b"down")
            finally:
                response.resume.set()

    def test_relf_push_defers_while_busy_and_ignores_already_staged_versions(self):
        executable = self.dest.parent / "Relf.exe"
        release = RelfUpdate("1.0.0", "", 8, "a" * 64)
        stage = executable.parent / "stage"
        stage.mkdir()
        (stage / "Relf.exe").write_bytes(b"download")
        listening = Event()
        feeds = []

        def listen(topic, _key, notify, stopped):
            feeds.append((topic, notify, stopped))
            listening.set()

        with (patch("shelf_window.relf_executable", return_value=executable),
              patch("shelf_window.relf_update_feed", return_value=("relf-test", object())),
              patch("shelf_window.listen_for_relf_releases", side_effect=listen),
              patch("shelf_window.check_for_update", side_effect=[
                  (__version__, None), (release.version, release), (release.version, release),
              ]) as check,
              patch("shelf_window.stage_update", return_value=stage) as download):
            self.ui.start_relf_update_checks()
            self.wait_for(lambda: listening.is_set() and check.call_count == 1 and not self.ui.relf_checking)
            topic, notify, stopped = feeds[0]
            self.assertEqual(topic, "relf-test")
            self.ui.busy = True
            notify(release.version)
            self.root.after_cancel(self.ui.relf_check_timer)
            self.ui.poll_relf_announcements()
            check.assert_called_once_with()
            self.assertFalse(self.ui.relf_announcements.empty())

            self.ui.busy = False
            notice = self.ui.relf_update_button
            self.wait_for(lambda: notice.winfo_manager() == "grid")
            notify(release.version)
            self.wait_for(self.ui.relf_announcements.empty)
            self.assertEqual(check.call_count, 2)

            notify(None)
            self.root.after_cancel(self.ui.relf_check_timer)
            self.ui.poll_relf_announcements()
            self.assertTrue(self.ui.relf_checking)
            self.assertEqual(notice.winfo_manager(), "grid")
            self.assertTrue(notice.instate(["!disabled"]))
            self.wait_for(lambda: check.call_count == 3 and not self.ui.relf_checking)
            self.assertEqual(notice.winfo_manager(), "grid")
            self.assertTrue(notice.instate(["!disabled"]))
            self.assertIsNone(self.ui.relf_dialog)
            download.assert_called_once()
            self.assertEqual(self.ui.relf_pending, (release, stage))
            close_event = tk.Event()
            close_event.widget = self.root
            self.ui.on_destroy(close_event)
            self.assertTrue(stopped.is_set())

    def test_relf_push_replaces_an_old_download_after_stale_and_rate_limited_checks(self):
        executable = self.dest.parent / "Relf.exe"
        previous = RelfUpdate("1.0.0", "", 8, "a" * 64)
        latest = RelfUpdate("1.1.0", "", 8, "b" * 64)
        stages = [executable.parent / release.version for release in (previous, latest)]
        for stage in stages:
            stage.mkdir()
            (stage / "Relf.exe").write_bytes(b"download")

        with (patch("shelf_window.relf_executable", return_value=executable),
              patch("shelf_window.relf_update_feed", return_value=("relf-test", object())),
              patch("shelf_window.listen_for_relf_releases"),
              patch("shelf_window.monotonic", return_value=0) as clock,
              patch("shelf_window.check_for_update", side_effect=[
                  (previous.version, previous), (previous.version, previous),
                  RelfUpdateRateLimited(), (latest.version, latest), (latest.version, latest),
              ]) as check,
              patch("shelf_window.stage_update", side_effect=stages) as download):
            self.root.deiconify()
            self.ui.start_relf_update_checks()
            notice = self.ui.relf_update_button
            self.wait_for(notice.winfo_ismapped)
            self.ui.relf_announcements.put(latest.version)
            self.wait_for(lambda: check.call_count == 2 and not self.ui.relf_checking)
            self.assertFalse(stages[0].exists())
            self.assertFalse(notice.winfo_ismapped())
            self.assertIsNone(self.ui.relf_pending)

            clock.return_value = 60
            self.wait_for(lambda: check.call_count == 3 and not self.ui.relf_checking)
            self.assertFalse(notice.winfo_ismapped())
            download.assert_called_once()

            clock.return_value = 120
            self.wait_for(notice.winfo_ismapped)
            self.assertEqual(self.ui.relf_pending, (latest, stages[1]))
            self.assertEqual(download.call_count, 2)

            clock.return_value += 24 * 60 * 60
            self.wait_for(lambda: check.call_count == 5 and not self.ui.relf_checking)
            self.assertEqual(download.call_count, 2)

    def test_relf_checks_again_after_one_day_and_defers_while_busy(self):
        executable = self.dest.parent / "Relf.exe"
        with (patch("shelf_window.relf_executable", return_value=executable),
              patch("shelf_window.relf_update_feed", return_value=None),
              patch("shelf_window.check_for_update", return_value=("0.45.0", None)) as check,
              patch.object(self.root, "after", wraps=self.root.after) as schedule):
            self.ui.start_relf_update_checks()
            scheduled = schedule.call_args.args
            self.wait_for(lambda: not self.ui.relf_checking)
            check.assert_called_once_with()
            self.assertEqual(scheduled, (24 * 60 * 60 * 1000, self.ui.check_relf_updates_periodically))

            self.root.after_cancel(self.ui.relf_check_timer)
            self.ui.busy = True
            scheduled[1]()
            check.assert_called_once_with()
            self.assertEqual(schedule.call_args.args, (60 * 1000, self.ui.check_relf_updates_periodically))

            self.root.after_cancel(self.ui.relf_check_timer)
            self.ui.busy = False
            schedule.call_args.args[1]()
            self.wait_for(lambda: not self.ui.relf_checking)
            self.assertEqual(check.call_count, 2)

    def test_more_menu_cancels_bulk_verification_and_keeps_its_size(self):
        from shelf_cancel import check_canceled

        self.root.deiconify()
        self.ui.change_language("fr")
        self.root.update()
        trigger, menu = self.ui.more_button, self.ui.more_menu
        verify, reload_apps = menu.buttons["Verify all items"], menu.buttons["Reload"]
        trigger.invoke()
        self.root.update()
        self.assertTrue(menu.winfo_viewable())
        self.assertEqual(verify.cget("text"), tr("Verify all items"))
        menu_size = menu.winfo_width(), menu.winfo_height()
        button_size = verify.winfo_width(), verify.winfo_height()
        previous = self.ui.results.copy()
        resume = Event()

        def gated_verify(root, recipe, target):
            if not resume.wait(10):
                raise TimeoutError("The test did not release verification")
            check_canceled()
            return Result("Verified")

        with patch("releaseshelf.verify", side_effect=gated_verify) as worker:
            verify.invoke()
            try:
                self.wait_for(lambda: self.keys[0] in self.ui.active_items and worker.called)
                self.assertFalse(menu.winfo_viewable())
                self.assertTrue(trigger.instate(["!disabled"]))
                trigger.invoke()
                self.root.update()
                self.assertTrue(menu.winfo_viewable())
                self.assertEqual(verify.cget("text"), tr("Cancel"))
                self.assertTrue(verify.instate(["!disabled"]))
                self.assertTrue(reload_apps.instate(["disabled"]))
                self.assertEqual((verify.winfo_width(), verify.winfo_height()), button_size)
                self.assertEqual((menu.winfo_width(), menu.winfo_height()), menu_size)
                verify.invoke()
            finally:
                resume.set()
                self.wait_until_idle()
            worker.assert_called_once()

        self.assertEqual(self.ui.results, previous)
        self.assertEqual(self.ui.status.get(), tr("{label}  ·  {finished} of {total} processed, {canceled} canceled",
                                                 label=tr("Verify all items"), finished=0, total=2, canceled=2))
        trigger.invoke()
        self.root.update()
        self.assertTrue(menu.winfo_viewable())
        self.assertEqual(verify.cget("text"), tr("Verify all items"))
        self.assertTrue(verify.instate(["!disabled"]))
        self.assertTrue(reload_apps.instate(["!disabled"]))
        self.assertEqual((verify.winfo_width(), verify.winfo_height()), button_size)
        self.assertEqual((menu.winfo_width(), menu.winfo_height()), menu_size)
        menu.dismiss()

    def test_right_click_cancel_interrupts_one_download_and_continues_batch(self):
        alpha, beta = self.keys
        with patch("fetch_sources.read_page", return_value="1"):
            previous = self.ui.results[alpha]
            blocked = GatedDownload()
            second = io.BytesIO(b"second")
            second.headers = {}
            with patch("fetch_sources.open_url", side_effect=lambda url: blocked if url.endswith("alpha.bin") else second):
                self.ui.all_buttons["fetch"].invoke()
                try:
                    self.wait_for(lambda: blocked.waiting.is_set() and self.ui.transfers)
                    self.ui.tree.selection_set(beta)
                    menu = self.right_click_app(alpha, cancel_for="Get updates")
                    button = menu.buttons["Get updates"]
                    self.assertTrue(button.instate(["!disabled"]))
                    button.invoke()
                    self.wait_until_idle()
                finally:
                    blocked.resume.set()
                    self.wait_until_idle()
        self.assertEqual(self.ui.results[alpha], previous)
        self.assertEqual(self.ui.results[beta].status, "Updated")
        self.assertFalse((self.dest / "alpha" / "current.json").exists())
        self.assertFalse((self.dest / "alpha" / "current" / "alpha.bin").exists())
        self.assertFalse(list((self.dest / "alpha").glob(".stage-*")))
        self.assertEqual((self.dest / "beta" / "current" / "beta.bin").read_bytes(), b"second")
        self.assertEqual(self.ui.view_counts["progress"].get(), "0")
        self.assertFalse(self.ui.download_progress.winfo_manager())
        self.assertIn("1 of 2 processed, 1 canceled", self.ui.status.get())

    def test_right_click_cancels_queued_app_and_single_update(self):
        alpha = self.keys[0]
        for name in ("delta", "gamma"):
            (self.ui.catalog / f"{name}.json").write_text(Path(alpha).read_text().replace("alpha", name))
        self.ui.reload()
        queued = str(self.ui.catalog / "gamma.json")
        for bulk in (True, False):
            with self.subTest(bulk=bulk):
                publisher = GatedPage()
                previous = self.ui.results.copy()
                with patch("fetch_sources.read_page", side_effect=publisher) as page, patch("fetch_sources.open_url", side_effect=download_fixture):
                    if bulk:
                        self.ui.all_buttons["fetch"].invoke()
                    else:
                        self.right_click_app(queued).buttons["Get updates"].invoke()
                    try:
                        expected_calls = 3 if bulk else 1
                        self.wait_for(lambda: page.call_count == expected_calls
                                      and len(self.ui.active_items) == expected_calls)
                        if bulk:
                            self.assertNotIn(queued, self.ui.active_items)
                            self.assertEqual(self.ui.tree.set(queued, "Status"), "Pending")
                        if not bulk:
                            menu = self.right_click_app(alpha)
                            self.assertTrue(all(button.instate(["disabled"]) for button in menu.buttons.values()))
                            menu.dismiss()
                        menu = self.right_click_app(queued, cancel_for="Get updates")
                        button = menu.buttons["Get updates"]
                        self.assertTrue(button.instate(["!disabled"]))
                        button.invoke()
                    finally:
                        publisher.resume.set()
                        self.wait_until_idle()
                    self.assertEqual(page.call_count, expected_calls)
                if bulk:
                    self.assertEqual(self.ui.results[alpha].status, "Updated")
                else:
                    self.assertEqual(self.ui.results[alpha], previous[alpha])
                self.assertEqual(self.ui.results[queued], previous[queued])
                self.assertEqual(self.ui.tree.set(queued, "Status"), "Unknown")
                expected = "3 of 4 processed" if bulk else "0 of 1 processed"
                self.assertIn(f"{expected}, 1 canceled", self.ui.status.get())

    def test_right_click_cancel_replaces_the_requested_action_and_restores_its_slot(self):
        key = self.keys[0]
        self.ui.change_language("fr")
        for label, worker in (("Get updates", "shelf_window.prepare_fetch"),
                              ("Verify files", "shelf_window.execute")):
            with self.subTest(action=label):
                entered, resume = Event(), Event()

                def run(*args, cancel_event, **kwargs):
                    entered.set()
                    if not resume.wait(10):
                        raise TimeoutError("The test did not release the worker")
                    return Result("Canceled" if cancel_event.is_set() else "Verified")

                menu = self.right_click_app(key)
                button = menu.buttons[label]
                original_geometry = button.winfo_geometry()
                original_icon = menu.icon_names[button]
                previous = self.ui.results[key]
                with patch(worker, side_effect=run) as operation:
                    button.invoke()
                    try:
                        self.wait_for(lambda: entered.is_set() and key in self.ui.active_items)
                        # An update begins by checking the publisher, but Get updates owns its cancel action.
                        if label == "Get updates":
                            self.assertEqual(self.ui.active_items[key][0], "check")
                        menu = self.right_click_app(key, cancel_for=label)
                        self.assertEqual(menu.icon_names[button], "cancel")
                        self.assertEqual(button.winfo_geometry(), original_geometry)
                        self.assertTrue(button.instate(["!disabled"]))
                        button.invoke()
                    finally:
                        resume.set()
                        self.wait_until_idle()
                    operation.assert_called_once()
                self.assertEqual(self.ui.results[key], previous)
                summary = tr("{label}  ·  {finished} of {total} processed, {canceled} canceled",
                             label=tr(label), finished=0, total=1, canceled=1)
                self.assertEqual(self.ui.status.get(), summary)
                menu = self.right_click_app(key)
                self.assertEqual(menu.icon_names[button], original_icon)
                self.assertEqual(button.winfo_geometry(), original_geometry)
                self.assertTrue(button.instate(["!disabled"]))
                menu.dismiss()

    def test_release_channel_dropdown_follows_light_and_dark_palettes(self):
        self.root.deiconify()
        editor = self.edit_selected("Source")
        select_source(editor, "GitHub release")
        field = editor.channel_picker
        popup = f"{field}.popdown"
        listing = f"{popup}.f.l"
        call = field.tk.call
        for mode in ("Light", "Dark"):
            with self.subTest(mode=mode):
                self.ui.mode.set(mode)
                self.ui.refresh_theme()
                field.focus_force()
                self.root.update()
                field.selection_range(0, "end")
                field.event_generate("<Down>")
                self.root.update()
                palette = self.ui.palette
                self.assertTrue(call("winfo", "viewable", popup))
                self.assertFalse(field.selection_present())
                self.assertEqual(call(popup, "cget", "-background"), palette.line)
                self.assertEqual(call(listing, "cget", "-background"), palette.surface)
                self.assertEqual(call(listing, "cget", "-foreground"), palette.text)
                hover = self.ui.style.lookup("LanguageItem.TButton", "background", ("focus",))
                self.assertEqual(call(listing, "cget", "-selectbackground"), hover)
                self.assertEqual(int(call(listing, "cget", "-selectborderwidth")), 0)
                labels = tuple(f"\u2003{value}" for value in field["values"])
                self.assertEqual(call(listing, "get", 0, "end"), labels)
                self.assertEqual(call(listing, "cget", "-selectforeground"), palette.text)
                current = field.current()
                call("event", "generate", listing, "<Down>")
                call("event", "generate", listing, "<Return>")
                self.root.update()
                self.assertEqual(field.current(), current + 1)
                self.assertFalse(field.selection_present())

    def test_release_results_fit_the_source_tab_with_or_without_a_scrollbar(self):
        self.root.deiconify()
        editor = self.edit_selected("Source")
        select_source(editor, "GitHub release")
        results, tree = editor.release_results, editor.release_tree
        results.grid()
        tree.insert("", "end", values=("v1.0.0", "Stable", "tool.bin"))
        self.assert_scrollbar_visible(tree, False)
        source_tab = editor.nametowidget(editor.tabs.select())
        self.assertEqual(right_edge(results), right_edge(source_tab))
        self.assertEqual(right_edge(tree), right_edge(results))
        self.assertEqual(tree.winfo_rootx(), editor.tabs.winfo_rootx() + 1)
        self.assertEqual(tree.winfo_y(), 1)
        self.assertEqual(tree.winfo_rooty() + tree.winfo_height(),
                         editor.tabs.winfo_rooty() + editor.tabs.winfo_height() - 1)
        for number in range(20):
            last = tree.insert("", "end", values=(f"v1.0.{number + 1}", "Stable", "tool.bin"))
        bar = self.assert_scrollbar_visible(tree, True)
        self.assertEqual(right_edge(tree), bar.winfo_rootx())
        self.assertEqual(right_edge(bar), right_edge(source_tab))
        self.assertEqual(right_edge(bar), right_edge(editor.tabs) - 1)
        self.assertEqual(bar.winfo_rooty() + bar.winfo_height(),
                         editor.tabs.winfo_rooty() + editor.tabs.winfo_height() - 1)
        point = {"x": bar.winfo_width() // 2, "y": bar.winfo_height() - 2}
        bar.event_generate("<ButtonPress-1>", **point)
        bar.event_generate("<ButtonRelease-1>", **point)
        self.root.update()
        self.assertGreater(tree.yview()[0], 0)
        tree.see(last)
        self.root.update()
        self.assertTrue(tree.bbox(last))

    def test_release_results_sort_by_version_and_type(self):
        self.root.deiconify()
        Path(self.keys[0]).write_text(json.dumps({"id": "alpha", "github": "owner/tool", "asset_pattern": "*.bin"}))
        editor = self.edit_selected("Source")
        self.assertEqual(editor.selected_release_channel(), "stable")
        old, beta_2, beta_10, stable = ("v2.9.0", "v2.10.0-beta.2", "v2.10.0-beta.10", "v2.10.0")
        asset = {"name": "tool.bin", "browser_download_url": "https://publisher.example/tool.bin"}
        releases = [{"tag_name": tag, "assets": [asset]} for tag in (beta_10, old, stable, beta_2)]
        tree = editor.release_tree

        def tags():
            return tuple(tree.set(row, "version") for row in tree.get_children())

        def read_releases(url):
            latest = {"tag_name": old, "assets": [asset]}
            return json.dumps(latest if url.endswith("/releases/latest") else releases)

        with patch("fetch_sources.read_page", side_effect=read_releases):
            editor.find_releases_button.invoke()
            self.wait_for(lambda: tree.winfo_viewable())
            self.assertEqual(tags(), (stable, old))
            self.assertEqual(tree.tk.splitlist(tree.heading("version", "image")), ("RelfSortDown",))
            self.assertIn(old, editor.release_search_status.full_text)

            editor.channel_picker.set(tr("Include all prereleases"))
            editor.find_releases_button.invoke()
            self.wait_for(lambda: tree.winfo_viewable())
            self.assertEqual(tags(), (stable, beta_10, beta_2, old))
            selected = tree.get_children()[1]
            tree.selection_set(selected)
            self.click_header("version", tree=tree)
            self.assertEqual(tags(), (old, beta_2, beta_10, stable))
            self.assertEqual(tree.tk.splitlist(tree.heading("version", "image")), ("RelfSortUp",))
            self.click_header("version", tree=tree)
            self.assertEqual(tags(), (stable, beta_10, beta_2, old))
            self.click_header("type", tree=tree)
            self.assertEqual(tags(), (beta_10, beta_2, stable, old))
            self.assertEqual(tree.tk.splitlist(tree.heading("version", "image")), ())
            self.click_header("type", tree=tree)
            self.assertEqual(tags(), (stable, old, beta_10, beta_2))
            self.assertEqual(tree.tk.splitlist(tree.heading("type", "image")), ("RelfSortDown",))
            self.assertEqual(tree.selection(), (selected,))
            editor.find_releases_button.invoke()
            self.wait_for(lambda: tree.winfo_viewable())
            self.assertEqual(tags(), (stable, old, beta_10, beta_2))
            self.assertIn(stable, editor.release_search_status.full_text)

    def test_find_github_releases_saves_channel_and_app_list_searches_versions(self):
        first, _ = self.keys
        editor = self.edit_selected("Source")
        select_source(editor, "GitHub release")
        editor.fields["github"].set("owner/tool")
        editor.fields["asset_pattern"].set("*.bin")
        self.assertEqual(editor.selected_release_channel(), "all")
        editor.channel_picker.set(tr("Stable and beta"))
        asset = {"name": "tool.bin", "browser_download_url": "https://publisher.example/tool.bin"}
        tags = ["v2.1.0-beta.5", "v2.1.0-alpha.1", "v2.0.5"]
        releases = [{"tag_name": tag, "assets": [asset]} for tag in tags]
        with patch("fetch_sources.read_page", return_value=json.dumps(releases)) as lookup:
            editor.find_releases_button.invoke()
            self.wait_for(lambda: bool(editor.release_tree.get_children()))
            rows = [editor.release_tree.item(row, "values") for row in editor.release_tree.get_children()]
            self.assertEqual(rows, [(tags[0], "Beta", "tool.bin"), (tags[2], "Stable", "tool.bin")])
            self.assertIn(tags[0], editor.release_search_status.full_text)
            lookup.assert_called_once()
        self.assertNotIn("release_channel", json.loads(Path(first).read_text()))
        editor.save()
        self.assertEqual(json.loads(Path(first).read_text())["release_channel"], "beta")
        self.assertEqual(self.edit_selected("Source").selected_release_channel(), "beta")
        self.ui.editor.destroy()
        editor = self.edit_selected("Item info")
        with (patch("fetch_sources.read_page", return_value=json.dumps(releases)),
              patch("fetch_sources.open_url", side_effect=download_fixture)):
            self.click(editor.buttons["fetch"])
        self.assertEqual(self.ui.results[first].status, "Updated", self.ui.results[first].detail)
        editor.destroy()
        self.assertEqual(self.ui.results[first].available, tags[0])
        self.ui.search.set("2.1.0-beta")
        self.assertEqual(self.ui.tree.get_children(), (first,))

    def test_search_by_display_name_and_id_keeps_catalog_wide_update(self):
        editor = self.edit_selected()
        editor.fields["name"].set("Desk Utility")
        editor.save()

        entry, tree = self.ui.search_entry, self.ui.tree
        for query in ("uTiLiTy", "ALPHA"):
            entry.delete(0, "end")
            entry.insert(0, query)
            self.root.update()
            self.assertEqual(tree.get_children(), (self.keys[0],))
            self.assertEqual(tree.set(self.keys[0], "Source"), "publisher.example")

        entry.insert("end", " missing")
        self.root.update()
        self.assertEqual(tree.get_children(), ())
        self.assertEqual(tree.selection(), ())
        self.assertTrue(self.ui.edit_button.instate(["disabled"]))
        with patch("fetch_sources.read_page", return_value="1") as page, patch("fetch_sources.open_url", side_effect=download_fixture):
            self.click(self.ui.all_buttons["fetch"])
            self.assertEqual(page.call_count, 2)
        self.assertEqual(tree.get_children(), ())
        self.assertEqual(self.ui.results[self.keys[1]].status, "Updated")

    def test_updates_view_tracks_results_and_attention_includes_recipe_errors(self):
        valid, invalid = self.keys
        nav = self.ui.nav_buttons
        self.assertEqual([view for view, button in nav.items() if button.winfo_manager()], ["all"])
        Path(invalid).write_text("{")
        root = self.ui.jobs[valid].cache_root(self.dest)
        root.mkdir(parents=True)
        (root / "pending.json").write_text(json.dumps({"version": "1", "release": "a" * 32, "sha256": {}}))
        self.ui.more_menu.buttons["Reload"].invoke()
        self.assertEqual(nav["attention"].winfo_manager(), "grid")
        tree = self.ui.tree
        with patch("fetch_sources.read_page", return_value="1"):
            self.assertEqual(nav["updates"].winfo_manager(), "grid")
            nav["updates"].invoke()
            self.assertEqual(tree.get_children(), (valid,))
            (root / "pending.json").unlink()
            reply = io.BytesIO(b"fixture")
            reply.headers = {}
            with patch("fetch_sources.open_url", return_value=reply):
                self.click(self.ui.all_buttons["fetch"])
        self.assertEqual(tree.get_children(), ())
        self.assertFalse(nav["updates"].winfo_manager())
        self.assertEqual(self.ui.view_counts["updates"].get(), "0")
        self.ui.nav_buttons["attention"].invoke()
        self.root.update()
        self.assertEqual(tree.get_children(), (invalid,))
        self.assertEqual(tree.set(invalid, "Status"), "Error")
        self.ui.nav_buttons["all"].invoke()
        self.root.update()
        self.assertEqual(tree.get_children(), (valid,))

    def test_reset_search_reveals_counted_item_in_needs_attention(self):
        ui = self.ui
        invalid = self.keys[1]
        Path(invalid).write_text("{")
        ui.reload()
        ui.search.set("alpha")
        ui.nav_buttons["attention"].invoke()
        self.root.deiconify()
        self.root.update()
        self.assertEqual(ui.view_counts["attention"].get(), "1")
        self.assertEqual(ui.tree.get_children(), ())
        self.assertEqual(ui.empty_title.get(), "No matching items")
        self.assertTrue(ui.reset_search_button.winfo_viewable())

        ui.reset_search_button.invoke()
        self.root.update()
        self.assertEqual(ui.search.get(), "")
        self.assertEqual(ui.view.get(), "attention")
        self.assertEqual(ui.tree.get_children(), (invalid,))
        self.assertFalse(ui.reset_search_button.winfo_viewable())

        ui.nav_buttons["progress"].invoke()
        self.root.update()
        self.assertTrue(ui.empty_panel.winfo_viewable())
        self.assertFalse(ui.reset_search_button.winfo_viewable())

    def test_pending_publication_appears_in_progress_and_actionable_views(self):
        root = self.dest / "alpha"
        root.mkdir(parents=True)
        (root / "pending.json").write_text(json.dumps({
            "version": "2", "release": "1" * 32, "sha256": {},
        }))
        self.ui.more_menu.buttons["Reload"].invoke()
        for view in ("updates", "attention", "progress"):
            self.ui.nav_buttons[view].invoke()
            self.root.update()
            self.assertEqual(self.ui.tree.get_children(), (self.keys[0],))
            self.assertEqual(self.ui.tree.set(self.keys[0], "Status"), "Pending")

        self.assertEqual(self.ui.view_counts["progress"].get(), "1")

    def test_update_requests_close_only_after_download_and_relaunches_after_reopening(self):
        key = self.keys[0]
        live = self.dest.parent / "Portable.exe"
        live.write_bytes(b"old")
        self.dest.mkdir()
        self.ui.targets.write_text(json.dumps({"alpha": str(live)}))
        response = GatedDownload()
        running = Event()
        running.set()

        def is_running(path):
            return path == live and running.is_set()

        def request_close(path):
            self.assertEqual(path, live)
            self.assertEqual(live.read_bytes(), b"old")
            self.assertEqual([p.read_bytes() for p in (self.dest / "alpha" / "releases").glob("*/alpha.bin")],
                             [b"download"])
            return True

        with (patch("fetch_sources.read_page", return_value="1") as publisher,
              patch("fetch_sources.open_url", return_value=response) as download,
              patch("fetch_store.request_app_close", side_effect=request_close) as close,
              patch("fetch_store.app_is_running", side_effect=is_running),
              patch("shelf_window.app_is_running", side_effect=is_running),
              patch("shelf_window.os.startfile", create=True) as launch):
            self.right_click_app(key, close_available=True).buttons["Get updates"].invoke()
            try:
                self.wait_for(response.waiting.is_set)
                close.assert_not_called()
                self.assertEqual(live.read_bytes(), b"old")
            finally:
                response.resume.set()
                self.wait_until_idle()

            self.assertEqual(self.ui.displayed_status(key), "Waiting for the app to close")
            close.assert_called_once_with(live)
            launch.assert_not_called()

            self.root.after_cancel(self.ui.publication_timer)
            self.ui.publication_timer = None
            window = tk.Toplevel(self.root)
            self.addCleanup(window.destroy)
            reopened = ShelfWindow(window, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
            self.assertEqual(reopened.displayed_status(key), "Waiting for the app to close")
            launch.side_effect = lambda *args, **kwargs: self.assertEqual(live.read_bytes(), b"download")
            running.clear()
            self.wait_for(lambda: reopened.displayed_status(key) == "Cached" and not reopened.busy)
            launch.assert_called_once_with(live, cwd=live.parent)
            close.assert_called_once()
            publisher.assert_called_once()
            download.assert_called_once()
        self.assertFalse((self.dest / "alpha" / "pending.json").exists())

    def test_separate_installers_update_while_the_app_is_running(self):
        key = self.keys[0]
        app = self.dest.parent / "Installed app.exe"
        app.touch()
        recipe = Path(key)
        data = json.loads(recipe.read_text())

        def is_running(path):
            return path == app

        for suffix in (".exe", ".msi"):
            with self.subTest(suffix=suffix):
                package = self.dest / "alpha" / "current" / f"setup{suffix}"
                package.parent.mkdir(parents=True, exist_ok=True)
                package.write_bytes(b"old installer")
                data.update(download=f"https://publisher.example/{package.name}", running_exe=str(app))
                recipe.write_text(json.dumps(data))
                self.ui.reload()
                response = GatedDownload()
                with (patch("fetch_sources.read_page", return_value="1"),
                      patch("fetch_sources.open_url", return_value=response) as download,
                      patch("fetch_store.request_app_close") as close,
                      patch("fetch_store.app_is_running", side_effect=is_running),
                      patch("shelf_window.app_is_running", side_effect=is_running),
                      patch("shelf_window.install_and_restore") as install,
                      patch("shelf_window.os.startfile", create=True) as launch):
                    self.right_click_app(key, close_available=True).buttons["Get updates"].invoke()
                    try:
                        self.wait_for(lambda: response.waiting.is_set() and key in self.ui.transfers)
                        self.assertEqual(self.ui.displayed_status(key), "Downloading…")
                        self.assertEqual(package.read_bytes(), b"old installer")
                    finally:
                        response.resume.set()
                        self.wait_until_idle()
                    self.assertEqual(self.ui.displayed_status(key), "Updated")
                    self.assertEqual(package.read_bytes(), b"download")
                    self.assertFalse((package.parent.parent / "pending.json").exists())
                    download.assert_called_once()
                    close.assert_not_called()
                    install.assert_not_called()
                    launch.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows executable sharing semantics")
    def test_running_installer_is_replaced_after_it_exits_without_relaunching(self):
        key = self.keys[0]
        package = self.dest.parent / "setup.exe"
        shutil.copyfile(Path(os.environ["SystemRoot"]) / "System32/ping.exe", package)
        self.dest.mkdir()
        self.ui.targets.write_text(json.dumps({"alpha": str(package)}))
        recipe = Path(key)
        data = json.loads(recipe.read_text())
        data.update(download="https://publisher.example/setup.exe", running_exe=str(package.with_name("App.exe")))
        recipe.write_text(json.dumps(data))
        self.ui.reload()
        with (patch("fetch_sources.read_page", return_value="1") as publisher,
              patch("fetch_sources.open_url", side_effect=download_fixture) as download,
              patch("fetch_store.request_app_close") as close,
              patch("shelf_window.os.startfile", create=True) as launch,
              subprocess.Popen([str(package), "127.0.0.1", "-n", "30"], creationflags=subprocess.CREATE_NO_WINDOW,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as installer):
            try:
                self.click(self.right_click_app(key).buttons["Get updates"])
                self.assertIsNone(installer.poll())
                self.assertEqual(self.ui.displayed_status(key), "Waiting for the app to close")
                self.assertEqual(self.ui.results[key].locked_path, package)
                self.assertTrue(package.read_bytes().startswith(b"MZ"))
            finally:
                installer.terminate()
                installer.wait(timeout=5)
            self.wait_for(lambda: self.ui.displayed_status(key) == "Cached" and not self.ui.busy)
            self.assertEqual(package.read_bytes(), b"fixture")
            publisher.assert_called_once()
            download.assert_called_once()
            close.assert_not_called()
            launch.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows sharing semantics")
    def test_staged_installer_from_an_older_version_resumes_while_the_app_runs(self):
        key = self.keys[0]
        app = self.dest.parent / "App.exe"
        package = self.dest.parent / "setup.msi"
        app.touch()
        package.write_bytes(b"old installer")
        self.dest.mkdir()
        self.ui.targets.write_text(json.dumps({"alpha": str(package)}))
        recipe = Path(key)
        data = json.loads(recipe.read_text())
        data.update(download="https://publisher.example/setup.msi", running_exe=str(app))
        recipe.write_text(json.dumps(data))
        self.ui.reload()
        with (patch("fetch_sources.read_page", return_value="1") as publisher,
              patch("fetch_sources.open_url", side_effect=download_fixture) as download,
              patch("fetch_store.app_is_running", side_effect=lambda path: path == app),
              patch("shelf_window.os.startfile", create=True) as launch):
            with package.open("rb"):
                self.click(self.right_click_app(key).buttons["Get updates"])
                self.assertEqual(self.ui.displayed_status(key), "Files in use")
                pending_path = self.dest / "alpha" / "pending.json"
                pending = json.loads(pending_path.read_text())
                pending.pop("publication_lock")
                pending["app_update"] = {"app": str(app), "package": str(package)}
                pending_path.write_text(json.dumps(pending))
            self.ui.reload(keep_results=False)
            self.assertEqual(self.ui.displayed_status(key), "Pending")
            self.wait_for(lambda: self.ui.displayed_status(key) == "Cached" and not self.ui.busy)
            self.assertEqual(package.read_bytes(), b"fixture")
            self.assertFalse(pending_path.exists())
            publisher.assert_called_once()
            download.assert_called_once()
            launch.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows sharing semantics")
    def test_locked_update_resumes_offline_after_reopening(self):
        first, second = self.keys
        live = self.dest.parent / "installed.exe"
        live.write_bytes(b"old")
        self.dest.mkdir()
        self.ui.targets.write_text(json.dumps({"alpha": str(live)}))
        waiting = "Files in use"
        with live.open("rb"):
            with (patch("fetch_sources.read_page", return_value="1"),
                  patch("fetch_sources.open_url", side_effect=download_fixture) as download):
                self.click(self.ui.bulk_buttons["fetch"])
            self.assertEqual(download.call_count, 2)
            self.assertEqual(self.ui.displayed_status(first), waiting)
            self.assertEqual(self.ui.displayed_status(second), "Updated")
            self.assertEqual(live.read_bytes(), b"old")
            for view in ("updates", "attention", "progress"):
                self.ui.select_view(view)
                self.assertEqual(self.ui.tree.get_children(), (first,))
            self.root.after_cancel(self.ui.publication_timer)
            self.ui.publication_timer = None

            window = tk.Toplevel(self.root)
            self.addCleanup(window.destroy)
            reopened = ShelfWindow(window, self.ui.catalog, self.dest, self.ui.targets, appearance_file=self.appearance)
            self.assertEqual(reopened.displayed_status(first), waiting)
            self.assertEqual(reopened.results[first].available, "1")
            reopened.select_view("progress")
            self.assertEqual(reopened.tree.get_children(), (first,))

        with (patch("fetch_sources.read_page") as publisher,
              patch("fetch_sources.open_url") as download):
            self.wait_for(lambda: reopened.displayed_status(first) == "Cached" and not reopened.busy)
            self.assertEqual(reopened.tree.get_children(), ())
            publisher.assert_not_called()
            download.assert_not_called()
        self.assertEqual(live.read_bytes(), b"fixture")
        self.assertFalse((self.dest / "alpha" / "pending.json").exists())

    def test_progress_view_tracks_active_batch_item_and_clears_on_completion(self):
        resume = {name: Event() for name in ("alpha", "beta")}

        def execute(action, job, dest, targets, **kwargs):
            if not resume[job.id].wait(5):
                raise TimeoutError("The progress view test did not release the worker")
            return Result("Verified")

        progress = self.ui.nav_buttons["progress"]
        self.assertFalse(progress.winfo_manager())
        self.assertEqual(self.ui.view_counts["progress"].get(), "0")
        with patch("shelf_window.execute", side_effect=execute):
            self.ui.more_menu.buttons["Verify all items"].invoke()
            try:
                self.wait_for(lambda: self.keys[0] in self.ui.active_items
                              and self.ui.view_counts["progress"].get() == "1")
                self.assertEqual(progress.winfo_manager(), "grid")
                progress.invoke()
                self.assertEqual(self.ui.tree.get_children(), (self.keys[0],))
                self.assertEqual(self.ui.tree.set(self.keys[0], "Status"), "Verifying…")
                resume["alpha"].set()
                self.wait_for(lambda: self.keys[1] in self.ui.active_items)
                self.assertEqual(self.ui.tree.get_children(), (self.keys[1],))
                self.assertEqual(self.ui.view_counts["progress"].get(), "1")
                self.assertEqual(self.ui.tree.set(self.keys[1], "Status"), "Verifying…")
                self.assertEqual(self.ui.results[self.keys[0]].status, "Verified")
            finally:
                for event in resume.values():
                    event.set()
                self.wait_until_idle()
        self.assertEqual(self.ui.view.get(), "progress")
        self.assertFalse(progress.winfo_manager())
        self.assertEqual(self.ui.tree.get_children(), ())
        self.assertEqual(self.ui.view_counts["progress"].get(), "0")
        self.assertEqual(self.ui.empty_title.get(), "No operations in progress")

    def test_progress_view_preserves_search_and_counts_filtered_active_app(self):
        resume = Event()

        def execute(*args, **kwargs):
            if not resume.wait(5):
                raise TimeoutError("The progress view test did not release the worker")
            return Result("Update available")

        self.ui.nav_buttons["progress"].invoke()
        self.ui.search.set("beta")
        with patch("shelf_window.prepare_fetch", side_effect=execute):
            self.ui.start("fetch", key=self.keys[0])
            try:
                self.wait_for(lambda: self.keys[0] in self.ui.active_items
                              and self.ui.view_counts["progress"].get() == "1")
                self.assertEqual(self.ui.search.get(), "beta")
                self.assertEqual(self.ui.tree.get_children(), ())
                self.assertEqual(self.ui.empty_title.get(), "No matching items")
                self.ui.search.set("alpha")
                self.assertEqual(self.ui.tree.get_children(), (self.keys[0],))
                self.assertEqual(self.ui.view_counts["progress"].get(), "1")
                self.ui.search.set("beta")
            finally:
                resume.set()
                self.wait_until_idle()
        self.assertEqual(self.ui.search.get(), "beta")
        self.assertEqual(self.ui.tree.get_children(), ())
        self.assertEqual(self.ui.view_counts["progress"].get(), "0")
        self.assertEqual(self.ui.empty_title.get(), "No operations in progress")

    def test_progress_view_clears_active_item_after_worker_failure(self):
        resume = Event()

        def execute(*args, **kwargs):
            if not resume.wait(5):
                raise TimeoutError("The progress view test did not release the worker")
            raise RuntimeError("Worker failed")

        self.ui.nav_buttons["progress"].invoke()
        with patch("shelf_window.prepare_fetch", side_effect=execute):
            self.ui.all_buttons["fetch"].invoke()
            try:
                self.wait_for(lambda: self.ui.view_counts["progress"].get() == "2")
                self.assertCountEqual(self.ui.tree.get_children(), self.keys)
            finally:
                resume.set()
                self.wait_until_idle()
        self.assertEqual(self.ui.tree.get_children(), ())
        self.assertEqual(self.ui.view_counts["progress"].get(), "0")
        self.assertEqual(self.ui.empty_title.get(), "No operations in progress")
        self.assertIn("Worker failed", self.ui.status.get())
        self.assertTrue(self.ui.all_buttons["fetch"].instate(["!disabled"]))

    def test_search_keeps_its_width_and_filter_when_clicking_the_title_or_heading_gap(self):
        self.root.deiconify()
        tree, entry = self.ui.tree, self.ui.search_entry
        border, title = self.ui.search_border, self.ui.title_label
        heading = title.master
        tree.focus_force()
        self.root.update()
        search_width = border.winfo_width()
        self.assertGreater(entry.winfo_width(), self.ui.search_hint.winfo_reqwidth())

        for target in (title, heading):
            for query in ("", "beta"):
                with self.subTest(target=target, query=query):
                    border.event_generate("<Button-1>")
                    self.root.update()
                    self.assertEqual(border.winfo_width(), search_width)
                    entry.delete(0, "end")
                    entry.insert(0, query)
                    self.root.update()
                    self.assertEqual(border.winfo_width(), search_width)

                    # The gap between the title and the search field belongs to the heading frame.
                    x = 5 if target is title else border.winfo_rootx() - heading.winfo_rootx() - 3
                    target.event_generate("<Button-1>", x=x, y=target.winfo_height() // 2)
                    self.root.update()
                    self.assertEqual(border.winfo_width(), search_width)
                    self.assertEqual(entry.get(), query)
                    self.assertEqual(tree.get_children(), (self.keys[1],) if query else self.keys)

                    border.event_generate("<Button-1>")
                    self.root.update()
                    self.assertEqual(self.root.focus_get(), entry)
                    self.assertEqual(border.winfo_width(), search_width)
                    self.assertEqual(entry.get(), query)

    def test_clear_button_and_escape_restore_the_list_and_keep_the_search_width(self):
        self.root.deiconify()
        tree, entry = self.ui.tree, self.ui.search_entry
        border, clear = self.ui.search_border, self.ui.search_clear
        self.root.update()
        search_width = border.winfo_width()

        for action, query in (("click", "beta"), ("escape", "beta"), ("escape", "")):
            with self.subTest(action=action, query=query):
                tree.focus_force()
                self.root.update()
                border.event_generate("<Button-1>")
                self.root.update()
                entry.insert(0, query)
                self.root.update()
                self.assertEqual(border.winfo_width(), search_width)
                self.assertEqual(tree.get_children(), (self.keys[1],) if query else self.keys)
                self.assertEqual(clear.winfo_ismapped(), bool(query))
                if action == "click":
                    clear.event_generate("<ButtonPress-1>", x=3, y=3)
                    clear.event_generate("<ButtonRelease-1>", x=3, y=3)
                else:
                    entry.event_generate("<Escape>")
                self.root.update()
                self.assertEqual(entry.get(), "")
                self.assertEqual(tree.get_children(), self.keys)
                self.assertEqual(border.winfo_width(), search_width)
                self.assertFalse(clear.winfo_ismapped())

    def test_keyboard_search_clear_and_open_catalog_tab(self):
        self.root.deiconify()
        self.root.update()
        tree = self.ui.tree
        tree.focus_force()
        self.wait_for(lambda: self.root.focus_get() is tree)
        tree.event_generate("<Control-f>")
        entry = self.ui.search_entry
        self.wait_for(lambda: self.root.focus_get() is entry)
        entry.insert(0, "beta")
        self.root.update()
        search_parts = (self.ui.search_field, self.ui.search_lens, entry, self.ui.search_clear)
        for widget in search_parts:
            self.assertEqual(self.ui.style.lookup(widget["style"], "background", widget.state()),
                             self.ui.palette.selection)
        self.assertEqual(self.ui.search_border["style"], "Line.TFrame")
        self.assertEqual(tree.get_children(), (self.keys[1],))
        entry.event_generate("<Escape>")
        self.root.update()
        self.assertEqual(entry.get(), "")
        self.assertEqual(tree.get_children(), self.keys)
        tree.selection_set(self.keys[1])
        tree.focus_force()
        tree.event_generate("<Return>")
        self.root.update()
        editor = self.ui.editor
        self.assertEqual(editor.path, Path(self.keys[1]))
        self.assertEqual(editor.tabs.tab(editor.tabs.select(), "text"), "General")

    def test_get_all_without_a_prior_check_and_skip_current_downloads(self):
        self.ui.tree.selection_set(self.keys[1])

        def download(url):
            response = io.BytesIO(url.rsplit("/", 1)[-1].encode())
            response.headers = {}
            return response

        with (
            patch("fetch_sources.read_page", return_value="1"),
            patch("fetch_sources.open_url", side_effect=download) as archive,
        ):
            self.click(self.ui.all_buttons["fetch"])
            self.assertEqual(archive.call_count, 2)
            for name in ("alpha", "beta"):
                target = self.dest / name / "current" / f"{name}.bin"
                self.assertEqual(target.read_bytes(), target.name.encode())
            archive.reset_mock()
            self.click(self.ui.all_buttons["fetch"])
            archive.assert_not_called()
        self.assertEqual([self.ui.results[k].status for k in self.keys], ["Latest", "Latest"])
        self.assertEqual(self.ui.tree.selection(), (self.keys[1],))
        self.assertIn("2 of 2 processed", self.ui.status.get())

    def test_invalid_targets_leave_controls_available_for_retry(self):
        self.dest.mkdir()
        self.ui.targets.write_text("{")
        editor = self.edit_selected()
        self.click(editor.buttons["fetch"])
        self.assertIn("Could not finish", self.ui.status.get())
        self.assertEqual(editor.error.get(), self.ui.status.get())
        self.ui.targets.unlink()
        self.click(editor.buttons["verify"])
        self.assertEqual(editor.error.get(), "")
        self.assertEqual(self.ui.results[self.keys[0]].status, "Repair needed")

    def test_add_github_then_edit_source_and_keep_download_settings(self):
        self.ui.add_button.invoke()
        editor = self.ui.editor
        select_source(editor, "GitHub release")
        self.assertEqual(editor.channel_picker.get(), tr("Include all prereleases"))
        editor.fields["id"].set("new-tool")
        editor.fields["github"].set("owner/tool")
        editor.fields["asset_pattern"].set("*-win.zip")
        editor.fields["publish_exe"].set("tool.exe")
        editor.text_area.insert("1.0", "notes.txt\ntool.exe")
        editor.save()
        path = self.ui.catalog / "new-tool.json"
        self.assertEqual(self.ui.tree.selection(), (str(path),))
        data = json.loads(path.read_text())
        self.assertEqual(data["release_channel"], "all")
        data["description"] = "Extra catalog metadata"
        path.write_text(json.dumps(data))
        self.ui.edit_button.invoke()
        editor = self.ui.editor
        self.assertEqual(editor.selected_release_channel(), "all")
        select_source(editor, "Publisher page")
        for key, value in {"page": "https://example.org", "version_pattern": "v([0-9.]+)",
                           "download": "https://example.org/files.zip"}.items():
            editor.fields[key].set(value)
        editor.save()
        changed = json.loads(path.read_text())
        self.assertNotIn("github", changed)
        self.assertNotIn("asset_pattern", changed)
        self.assertNotIn("release_channel", changed)
        for key in ("publish_exe", "extract", "description"):
            self.assertEqual(changed[key], data[key])
        with patch("fetch_sources.read_page", return_value="v4.2"):
            release = self.ui.jobs[str(path)].resolve()
        self.assertEqual(release.version, "4.2")

    def test_catalog_app_name_round_trip_and_fallback(self):
        key = self.keys[0]
        tree = self.ui.tree
        self.assertEqual(tree.heading("#1", "text"), "Name")
        self.assertEqual(tree.set(key, "Name"), "alpha")

        editor = self.edit_selected()
        self.assertEqual(editor.title(), "Edit item — alpha")
        self.assertEqual(editor.fields["name"].get(), "")
        editor.fields["name"].set("Alpha Utility")
        self.assertEqual(editor.title(), "Edit item — alpha")
        editor.save()
        saved = json.loads(Path(key).read_text(encoding="utf-8"))
        self.assertEqual(saved["id"], "alpha")
        self.assertEqual(saved["name"], "Alpha Utility")
        self.assertNotIn("description", saved)
        self.assertEqual(tree.set(key, "Name"), "Alpha Utility")

        editor = self.edit_selected()
        self.assertEqual(editor.title(), "Edit item — Alpha Utility")
        self.assertEqual(editor.fields["name"].get(), "Alpha Utility")
        editor.fields["name"].set("  ")
        editor.save()
        self.assertEqual(tree.set(key, "Name"), "alpha")

    def test_app_versions_hide_numeric_tag_prefix_in_list_and_info(self):
        key = self.keys[0]
        editor = self.edit_selected()
        for local, available, shown_local, shown_available in (
            ("v1.2", "V2.0-rc1", "1.2", "2.0-rc1"),
            ("vendor", "2.0", "vendor", "2.0"),
        ):
            with self.subTest(local=local, available=available):
                self.ui.results[key] = Result("Update available", local, available)
                self.ui.paint(key)
                self.assertEqual(self.ui.tree.set(key, "Local version"), shown_local)
                self.assertEqual(self.ui.tree.set(key, "Available version"), shown_available)
                detail = editor.detail.get("1.0", "end-1c")
                self.assertIn(f"Local version: {shown_local}", detail)
                self.assertIn(f"Available version: {shown_available}", detail)

    def test_renaming_to_a_winget_id_keeps_cached_version_and_verification(self):
        key = self.keys[0]
        editor = self.edit_selected()
        archive = io.BytesIO(b"alpha release")
        archive.headers = {}
        with (patch("fetch_sources.read_page", return_value="1"),
              patch("fetch_sources.open_url", return_value=archive)):
            self.click(editor.buttons["fetch"])
        editor.fields["id"].set("Vendor.Alpha")
        editor.save()

        self.ui.reload()
        self.assertEqual(self.ui.tree.set(key, "Local version"), "1")
        editor = self.edit_selected()
        detail = editor.detail.get("1.0", "end-1c")
        self.assertIn("Item ID: Vendor.Alpha", detail)
        self.assertIn(f"Cache: {self.dest / 'alpha'}", detail)
        self.assertEqual(json.loads(Path(key).read_text())["previous_ids"], ["alpha"])
        self.click(editor.buttons["verify"])
        self.assertEqual(self.ui.results[key].status, "Verified")

        editor.fields["id"].set("alpha")
        editor.save()
        saved = json.loads(Path(key).read_text())
        self.assertEqual(saved["id"], "alpha")
        self.assertEqual(saved["previous_ids"], ["Vendor.Alpha"])
        self.click(self.edit_selected().buttons["verify"])
        self.assertEqual(self.ui.results[key].status, "Verified")

    def test_editor_rejects_id_claimed_by_another_apps_previous_id(self):
        first, second = self.keys
        editor = self.edit_selected()
        editor.fields["id"].set("Vendor.Alpha")
        editor.save()
        self.assertEqual(self.ui.jobs[first].id, "Vendor.Alpha")

        self.ui.tree.selection_set(second)
        editor = self.edit_selected()
        original = Path(second).read_bytes()
        editor.fields["id"].set("ALPHA")
        editor.save()
        self.assertIn("already used", editor.error.get())
        self.assertEqual(Path(second).read_bytes(), original)

    def test_repairing_a_duplicate_id_preserves_only_unclaimed_history(self):
        first, second = self.keys
        path = Path(first)
        data = json.loads(path.read_text())
        data.update(id="BETA", previous_ids=["alpha"])
        path.write_text(json.dumps(data))
        self.ui.reload()
        self.assertEqual(self.ui.results[first].status, "Error")
        self.ui.select_view("attention")
        self.ui.tree.selection_set(first)

        editor = self.edit_selected()
        editor.fields["id"].set("Vendor.Alpha")
        editor.save()
        self.assertEqual(json.loads(path.read_text())["previous_ids"], ["alpha"])
        self.assertEqual(self.ui.jobs[first].id, "Vendor.Alpha")
        self.assertEqual(self.ui.jobs[second].id, "beta")

    def test_editing_category_preserves_the_description_shown_in_app_info(self):
        key, other = self.keys
        path = Path(key)
        data = json.loads(path.read_text(encoding="utf-8"))
        description = "  Shows the battery's charge.\nIncludes capacity history.  "
        path.write_text(json.dumps(dict(data, description=description)), encoding="utf-8")
        self.ui.reload()
        tree = self.ui.tree
        self.assertEqual(tree.set(key, "Category"), "Uncategorized")
        with patch("fetch_sources.read_page", return_value="1"), patch("fetch_sources.open_url", side_effect=download_fixture):
            self.click(self.ui.all_buttons["fetch"])
        editor = self.edit_selected()
        catalog = next(tab for tab in editor.tabs.tabs() if editor.tabs.tab(tab, "text") == tr("General"))
        catalog_widgets = list(descendants(editor.nametowidget(catalog)))
        labels = [w.cget("text") for w in catalog_widgets if isinstance(w, ttk.Label)]
        self.assertNotIn(tr("Description"), labels)
        for widget in catalog_widgets:
            if isinstance(widget, tk.Text):
                self.assertNotIn(description.strip(), widget.get("1.0", "end"))
        editor.fields["category"].set("System tools")
        editor.save()

        self.assertEqual(tree.set(key, "Category"), "System tools")
        self.assertEqual(tree.set(key, "Status"), "Updated")
        self.assertNotIn(description.strip(), tree.item(key, "values"))
        self.assertEqual(tree.set(other, "Category"), "Uncategorized")
        self.ui.search_entry.insert(0, "SYSTEM TOOLS")
        self.root.update()
        self.assertEqual(tree.get_children(), (key,))
        editor = self.edit_selected()
        detail = editor.detail.get("1.0", "end-1c")
        self.assertIn("Category: System tools", detail)
        self.assertIn(description.strip(), detail)
        self.assertIn("Updated", detail)
        editor.fields["category"].set("")
        editor.save()
        self.assertEqual(tree.get_children(), ())
        self.ui.search_entry.delete(0, "end")
        self.root.update()
        self.assertEqual(tree.set(key, "Category"), "Uncategorized")
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("category", saved)
        self.assertEqual(saved["description"], description)

    def test_edit_rejects_invalid_duplicate_and_stale_changes(self):
        self.ui.edit_button.invoke()
        editor = self.ui.editor
        path = Path(self.keys[0])
        original = path.read_bytes()
        editor.fields["version_pattern"].set("no group")
        editor.save()
        self.assertIn("capture group", editor.error.get())
        editor.fields["version_pattern"].set("(1)")
        editor.fields["id"].set("BETA")
        editor.save()
        self.assertIn("already used", editor.error.get())
        self.assertEqual(path.read_bytes(), original)
        editor.fields["id"].set("alpha")
        path.write_bytes(original + b"\n")
        with patch("fetch_sources.read_page") as page:
            editor.buttons["fetch"].invoke()
            self.assertIn("changed on disk", editor.error.get())
            self.assertFalse(self.ui.busy)
            page.assert_not_called()
        editor.save()
        self.assertIn("changed on disk", editor.error.get())
        editor.destroy()
        self.assertEqual(path.read_bytes(), original + b"\n")

    def test_repair_malformed_json_and_add_to_empty_catalog(self):
        for key in self.keys:
            Path(key).unlink()
        self.ui.reload()
        self.assertTrue(self.ui.edit_button.instate(["disabled"]))
        self.assertTrue(all(button.instate(["disabled"]) for button in self.ui.all_buttons.values()))
        self.ui.add_button.invoke()
        self.assertTrue(self.ui.editor.winfo_exists())
        self.assertEqual(self.ui.editor.title(), "Add item")
        self.assertFalse(self.ui.editor.buttons)
        self.assertIsNone(self.ui.editor.detail)
        self.ui.editor.destroy()
        path = Path(self.keys[0])
        path.write_text("{")
        self.ui.reload()
        self.ui.select_view("attention")
        self.ui.edit_button.invoke()
        editor = self.ui.editor
        self.assertEqual(editor.title(), f"Edit item — {path.name}")
        self.assertTrue(all(button.instate(["disabled"]) for button in editor.buttons.values()))
        self.assertEqual(editor.tabs.tab(editor.tabs.select(), "text"), "Recipe JSON")
        self.assertEqual(editor.tabs.tab(editor.tabs.tabs()[-1], "text"), "Item info")
        self.assertEqual(editor.text_area.get("1.0", "end-1c"), "{")
        editor.text_area.insert("end-1c", '"id":"fixed","github":"org/tool","asset_pattern":"*.zip"}')
        editor.save()
        self.assertEqual(self.ui.jobs[str(path)].id, "fixed")

    def test_iso_source_settings_round_trip_and_switch_to_direct_download(self):
        path = Path(self.keys[0])
        editor = self.edit_selected()
        self.assertFalse(editor.windows_iso_button.winfo_manager())
        editor.fields["page"].set("https://www.microsoft.com/en-us/software-download/windows11")
        self.assertEqual(editor.windows_iso_button.winfo_manager(), "grid")
        editor.fields["version_pattern"].set(r"Version (\d{2}H[12])")
        pattern = r"English x64 ([0-9A-Fa-f]{64})"
        editor.fields["sha256_pattern"].set(pattern)
        editor.fields["filename"].set("Windows 11 {version}.iso")
        editor.windows_iso_button.invoke()
        self.assertTrue(editor.download_entry.instate(["disabled"]))
        editor.save()
        saved = json.loads(path.read_text())
        self.assertNotIn("download", saved)
        self.assertEqual(saved["download_resolver"], "windows-11-english-x64")
        saved["iso_mirror"] = {"url": "https://mirror.example/image.iso", "sha256": "a" * 64}
        path.write_text(json.dumps(saved))
        self.ui.reload()

        editor = self.edit_selected()
        self.assertFalse(editor.raw_editor)
        self.assertTrue(editor.download_entry.instate(["disabled"]))
        self.assertEqual(editor.form_data(), saved)
        editor.windows_iso_button.invoke()
        self.assertTrue(editor.download_entry.instate(["!disabled"]))
        editor.windows_iso_button.invoke()
        editor.fields["page"].set("https://example.org/releases")
        self.assertFalse(editor.windows_iso_button.winfo_manager())
        self.assertTrue(editor.download_entry.instate(["!disabled"]))
        download = "https://example.org/system-{version}.iso"
        editor.fields["download"].set(download)
        editor.save()
        saved = json.loads(path.read_text())
        self.assertNotIn("download_resolver", saved)
        self.assertNotIn("iso_mirror", saved)
        self.assertEqual(saved["download"], download)
        self.assertEqual(saved["filename"], "Windows 11 {version}.iso")
        self.assertEqual(saved["sha256_pattern"], pattern)

        editor = self.edit_selected()
        editor.fields["sha256_pattern"].set("")
        editor.save()
        self.assertNotIn("sha256_pattern", json.loads(path.read_text()))

    def test_switching_to_github_removes_page_hash_pattern_and_resolver(self):
        path = Path(self.keys[0])
        data = json.loads(path.read_text())
        del data["download"]
        data.update(page="https://www.microsoft.com/en-us/software-download/windows11",
                    download_resolver="windows-11-english-x64", sha256_pattern=r"English x64 (\w{64})",
                    iso_mirror={"url": "https://mirror.example/image.iso", "sha256": "b" * 64},
                    filename="image.iso")
        path.write_text(json.dumps(data))
        self.ui.reload()
        editor = self.edit_selected()
        select_source(editor, "GitHub release")
        editor.fields["github"].set("example/live-image")
        editor.fields["asset_pattern"].set("live-*.iso")
        editor.save()
        self.assertEqual(json.loads(path.read_text()),
                         {"id": "alpha", "github": "example/live-image", "asset_pattern": "live-*.iso",
                          "filename": "image.iso", "release_channel": "all"})
