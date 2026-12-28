"""Relf desktop app."""

import argparse
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
import ctypes
from dataclasses import asdict
import json
from math import ceil
import os
from pathlib import Path
from queue import Empty, Queue
import re
import sys
from threading import Event, Lock, Thread
from time import monotonic
import tkinter as tk
from tkinter import font as tkfont, ttk
from urllib.parse import urlsplit

from checklist_window import ChecklistWindow
from companion_buttons import install_and_restore
from fetch_sources import PORTABLE_ARCHIVES, Recipe, github_wait_seconds
from fetch_store import (DOWNGRADE_SKIPPED, FILES_IN_USE, WAITING_FOR_CLOSE, Result, apply_published_settings,
                         defer_app_install, file_in_use, is_folder_target, pending_outside_channel, pending_result, read_state,
                         stamp, target_for_version, working_files_for)
from recipe_editor import ACTIONS, ACTION_ICONS, RecipeEditor, save_recipe
from releaseshelf import (DEFAULT_PREVIOUS_VERSIONS, ERRORS, GITHUB_PAUSED, MAX_PARALLEL_ITEMS,
                          UPDATE_RETRY_DELAYS, ChecklistLoadError,
                          add_recipes_argument, app_folder_preference_path, batch_map, batch_targets, default_catalog,
                          default_destination, destination_preference_path, execute, load_targets, local_result,
                          prepare_fetch, previous_versions_preference_path, read_destination, read_jobs,
                          read_previous_versions, target_for_job, updates_disabled, validate_app_folder)
from shelf_app_icons import ICON_SIZE, cache_store_logo, fetch_store_logo, run_icon_loader, store_product_id
from shelf_cancel import JobCanceled
from shelf_categories import MOVE, RENAME, CategoryDialog, change_category
from shelf_checklist import Checklist, ChecklistHistory, LocalItem, catalog_item, run_checklist_step
from shelf_checkboxes import checkbox_image, header_image
from shelf_delete import DELETE, FOLDER, delete_item, deletion_plan
from shelf_focus import make_modal
from shelf_icons import category_icon, make_icon, reload_spin_frames, set_button_icon
from shelf_i18n import set_language, tr
from shelf_menu import AppMenu, DropdownMenu
from shelf_message import error_detail, message
from shelf_options import OptionsWindow, read_language
from shelf_paint import keep_view_visible, map_staged_window, show_window, stage_window
from shelf_portable_install import install_portable_item, installed_launcher, portable_folder
from shelf_working_files import INSTALLER_SUFFIXES, is_installer
from shelf_progress import DownloadProgress
from shelf_running_app import app_is_running, close_running_app
from shelf_scroll import grid_horizontal_scrollbar, grid_scrollable
from shelf_text import CELL_TEXT_INSETS, TK_CELL_INSETS, FittedLabel, FittedTreeview, FullTextTooltip, fit_text
from shelf_theme import (ARROW_DOWN, ARROW_UP, BUTTON_GAP, NAV_ICON_INSET, PALETTES, SORT_CHEVRON_DOWN,
                         SORT_CHEVRON_UP, WINDOW_SIDE_PADDING, bind_button_badge, combobox,
                        initial_geometry, preference_path, read_appearance, style_titlebar, style_widgets, system_mode,
                        work_area, write_appearance, write_preference)
from shelf_update import (EXE_NAME, RELF_UPDATE_RATE_LIMIT_NOTICE, RelfUpdateRateLimited, check_for_update,
                          discard_update, finish_relaunch,
                          install_update, is_newer_version, listen_for_relf_releases, read_cached_release,
                          relf_executable, relf_update_feed, stage_update)
from shelf_version import __version__


APPLY_ACTIONS = {"apply_selected": "Apply selected", "apply_all": "Apply all items"}
ALL_ACTIONS = {"fetch": "Update all items", "fetch_selected": "Update selected",
               "verify": "Verify all items", **APPLY_ACTIONS}
BULK_ICONS = {**ACTION_ICONS, "fetch_selected": ACTION_ICONS["fetch"],
              "apply_selected": "list_checks", "apply_all": "list_checks"}
VIEWS = {"checklist": "Checklist", "all": "Tracked", "local": "Local only", "updates": "Available updates",
         "progress": "In progress", "attention": "Needs attention", "disabled": "Disabled"}
WORKING = {"check": "Checking", "fetch": "Updating", "resume": "Updating", "verify": "Verifying", "apply": "Applying"}
RESULT_STATUSES = ("Unknown", "Pending", "Error", "Latest", "Updated", "Cached",
                   "Repair needed", "Update available", "Source error", "Verified", "Disabled", "Local only",
                   WAITING_FOR_CLOSE, FILES_IN_USE, DOWNGRADE_SKIPPED)
SUMMARY_STATUSES = ("Updated", "Cached", "Latest", "Verified", "Applied",
                    "Partially applied", "Update available", "Pending", WAITING_FOR_CLOSE, FILES_IN_USE,
                    DOWNGRADE_SKIPPED, "Repair needed", "Error")
PUBLICATION_RETRY_MS = 2000
CATALOG_POLL_MS = 1000
STATUS_NOTICE_MS = 5000
COLUMN_WIDTHS = {"Name": 126, "Category": 100, "Local version": 94,
                 "Available version": 115, "Status": 108, "Source": 110}
MIN_COLUMN_WIDTH = 80
SORTABLE_COLUMNS = ("Name", "Category", "Status")
SEARCH_CHAR_LIMIT = 64
INSTALLABLE_SUFFIXES = PORTABLE_ARCHIVES | INSTALLER_SUFFIXES | {".exe", ".cmd"}
ASSETS = Path(__file__).resolve().parent / "assets"
CHECK_RELF_UPDATES = "Check for Relf updates"
CLOSE_RUNNING_APPS = "Close running apps"
RELF_UPDATE_CHECK_MS = 24 * 60 * 60 * 1000
RELF_UPDATE_RETRY_MS = 60 * 1000


DELETE_ICONS = {DELETE: "close", FOLDER: "folder_x"}


def confirm_force_close(parent, palette, name):
    detail = tr("{name} is still running. Force it to close? Unsaved changes may be lost.", name=name)
    return confirmation_dialog(parent, palette, detail)


def confirmation_dialog(parent, palette, detail, *, title="Close", names=(), buttons=("No", "Yes"), on_ready=None,
                        accept_icon="check"):
    dialog = tk.Toplevel(parent, background=palette.canvas)
    stage_window(dialog)
    dialog.transient(parent)
    dialog.title(tr(title))
    dialog.resizable(False, False)
    body = ttk.Frame(dialog, padding=16)
    body.pack(fill="both", expand=True)
    ttk.Label(body, text=detail, wraplength=420, justify="left").pack(anchor="w")
    if names:
        panel = ttk.Frame(body, style="Surface.TFrame", padding=1)
        panel.pack(fill="x", pady=(8, 0))
        listing = tk.Text(panel, width=50, height=min(8, len(names)), wrap="word", takefocus=True,
                          padx=8, pady=6, relief="flat", borderwidth=0, font=("Segoe UI", 10),
                          background=palette.surface, foreground=palette.text)
        listing.insert("1.0", "\n".join(names))
        listing.configure(state="disabled")
        grid_scrollable(listing)
    actions = ttk.Frame(body)
    actions.pack(anchor="e", pady=(12, 0))
    confirmed = False

    def resolve(answer=False):
        nonlocal confirmed
        confirmed = answer
        dialog.destroy()

    width = 8 if buttons == ("No", "Yes") else 0
    no = ttk.Button(actions, text=tr(buttons[0]), compound="left", width=width, command=resolve)
    no.pack(side="left")
    yes = ttk.Button(actions, text=tr(buttons[1]), compound="left", width=width, style="Primary.TButton",
                     command=lambda: resolve(True))
    yes.pack(side="left", padx=(BUTTON_GAP, 0))
    dialog.action_images = (set_button_icon(no, "cancel", palette.text, palette.muted),
                            set_button_icon(yes, accept_icon, palette.on_accent, palette.muted))
    no.bind("<Return>", lambda _: no.invoke())
    yes.bind("<Return>", lambda _: yes.invoke())
    dialog.bind("<Escape>", lambda _: resolve())
    initial_geometry(dialog, 0, 0, parent=parent)
    map_staged_window(dialog)
    style_titlebar(dialog, palette.is_dark, palette=palette)
    make_modal(dialog)
    no.focus_set()
    show_window(dialog)
    if on_ready is not None:
        on_ready(resolve)
    parent.wait_window(dialog)
    return confirmed


def deletion_dialog(parent, palette, mode, name, detail, paths=(), *, blocked=False):
    dialog = tk.Toplevel(parent)
    stage_window(dialog)
    dialog.transient(parent)
    dialog.title(tr("Delete entire app folder" if mode == FOLDER else mode))
    body = ttk.Frame(dialog, padding=16)
    body.pack(fill="both", expand=True)
    body.columnconfigure(0, weight=1)
    question = ttk.Label(body, text=name if blocked else tr("Delete “{name}”?", name=name), wraplength=460,
                         font=("Segoe UI Semibold", 13))
    question.grid(sticky="w")
    ttk.Label(body, text=detail, wraplength=460, justify="left").grid(row=1, sticky="w", pady=(8, 6))
    if paths:
        body.rowconfigure(2, weight=1)
        panel = ttk.Frame(body, style="Surface.TFrame", padding=1)
        panel.grid(row=2, sticky="nsew")
        listing = tk.Text(panel, width=58, height=min(10, len(paths) + 2), wrap="word", takefocus=True,
                          font=("Segoe UI", 10), padx=8, pady=6, relief="flat", borderwidth=0,
                          background=palette.surface, foreground=palette.text,
                          highlightbackground=palette.surface, highlightcolor=palette.tab_indicator or palette.accent,
                          selectbackground=palette.selection, selectforeground=palette.text)
        listing.insert("1.0", "\n".join(map(str, paths)))
        listing.configure(state="disabled")
        grid_scrollable(listing)
    actions = ttk.Frame(body)
    actions.grid(row=3, sticky="e", pady=(10, 0))
    confirmed = False

    def accept():
        nonlocal confirmed
        confirmed = True
        dialog.destroy()

    cancel_icon = make_icon(dialog, "cancel", palette.text)
    cancel = ttk.Button(actions, text=tr("Close" if blocked else "Cancel"), image=cancel_icon,
                        compound="left", command=dialog.destroy)
    cancel.pack(side="left")
    cancel.bind("<Return>", lambda _: cancel.invoke())
    if not blocked:
        delete_icon = make_icon(dialog, DELETE_ICONS[mode], palette.on_accent)
        delete = ttk.Button(actions, text=tr(mode), image=delete_icon, compound="left",
                            style="Primary.TButton", command=accept)
        delete.pack(side="left", padx=(BUTTON_GAP, 0))
        delete.bind("<Return>", lambda _: delete.invoke())
    dialog.bind("<Escape>", lambda _: dialog.destroy())
    initial_geometry(dialog, 0, 0, parent=parent)
    map_staged_window(dialog)
    style_titlebar(dialog, palette.is_dark)
    make_modal(dialog)
    cancel.focus_set()
    show_window(dialog)
    parent.wait_window(dialog)
    return confirmed


class RelfUpdateDialog(tk.Toplevel):
    def __init__(self, parent, palette, install_update, heading, *, detail="", warning="", notes="", ready=False):
        super().__init__(parent)
        stage_window(self)
        self.transient(parent)
        self.title(tr(CHECK_RELF_UPDATES))
        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1, minsize=460)
        body.rowconfigure(3, weight=1)
        self.heading = ttk.Label(body, text=tr(heading),
                                 font=("Segoe UI Semibold", 13), wraplength=460)
        self.heading.grid(row=0, sticky="w")
        ttk.Label(body, text=tr("Installed version: v{version}", version=__version__)).grid(
            row=1, sticky="w", pady=(4, 0))
        self.detail = ttk.Label(body, wraplength=460, justify="left")
        self.detail.grid(row=2, sticky="w", pady=(8, 0))
        self.show_detail(detail, warning=warning)
        if notes.strip():
            panel = ttk.Frame(body, style="Surface.TFrame", padding=1)
            panel.grid(row=3, sticky="nsew", pady=(10, 0))
            self.notes = tk.Text(panel, width=1, height=12, wrap="word", font=("Segoe UI", 10), takefocus=True,
                                 padx=8, pady=6, relief="flat", borderwidth=0, background=palette.surface,
                                 foreground=palette.text, selectbackground=palette.selection,
                                 selectforeground=palette.text, highlightbackground=palette.surface,
                                 highlightcolor=palette.tab_indicator or palette.accent)
            self.notes.insert("1.0", notes)
            self.notes.configure(state="disabled")
            grid_scrollable(self.notes)
        actions = ttk.Frame(body)
        actions.grid(row=4, sticky="e", pady=(10, 0))
        close = ttk.Button(actions, text=tr("Close"), compound="left", command=self.destroy)
        close.pack(side="left")
        self.close_images = set_button_icon(close, "cancel", palette.text, palette.muted)
        self.install = None
        if ready:
            self.install = ttk.Button(actions, text=tr("Update and restart"), style="Primary.TButton",
                                      compound="left", command=install_update)
            self.install_images = set_button_icon(self.install, "refresh_cw", palette.on_accent, palette.muted)
            self.install.pack(side="left", padx=(BUTTON_GAP, 0))
            self.install.bind("<Return>", lambda _: self.install.invoke())
        close.bind("<Return>", lambda _: close.invoke())
        self.bind("<Escape>", lambda _: self.destroy())
        initial_geometry(self, 0, 0, parent=parent)
        map_staged_window(self)
        style_titlebar(self, palette.is_dark)
        make_modal(self)
        close.focus_set()
        show_window(self)

    def show_detail(self, detail, *, warning=""):
        text = "\n".join(tr(line) for line in (warning, detail) if line)
        self.detail.configure(text=text)
        if text:
            self.detail.grid()
        else:
            self.detail.grid_remove()


def eligible_for_action(action, job):
    return (not isinstance(job, (Checklist, ChecklistLoadError, LocalItem))
            and (action == "verify" or not updates_disabled(job)))


def display_app_version(version):
    return re.sub(r"^[vV](?=[0-9])", "", str(version))


def file_stamp(path):
    with suppress(OSError):
        return stamp(path)


def version_stamp(job, dest):
    with suppress(OSError, ValueError):
        root = job.cache_root(dest)
        return root, file_stamp(root / "current.json"), file_stamp(root / "pending.json")


def initial_result(job, dest, checklist_history):
    if isinstance(job, Result):
        return job
    if isinstance(job, Checklist):
        return Result(checklist_history.summary(job))
    if isinstance(job, LocalItem):
        return local_result(job)
    try:
        root = job.cache_root(dest)
        current = read_state(root, "current.json")
        pending = read_state(root, "pending.json")
    except ERRORS as exc:
        return Result("Error", detail=error_detail(exc))
    local = current["version"] if current else "-"
    if pending and not pending_outside_channel(job, pending):
        return pending_result(pending, current, "Run Get updates to retry publication.")
    return Result("Unknown", local)


def update_app_path(job, package, previous):
    suffix = package.suffix.lower()
    if suffix in PORTABLE_ARCHIVES:
        if job.working_files:
            return None  # Publication updates the shortcut copy in place.
        if job.running_exe:
            return job.running_exe
        with suppress(*ERRORS):
            return installed_launcher(job.name or job.id, job.id_keys())
    if suffix == ".exe":
        if job.running_exe:
            if job.running_exe == package or (job.running_exe == previous and previous.parent == package.parent):
                return job.running_exe
            return None
        if previous.is_absolute() and previous.parent == package.parent and previous.suffix.lower() == ".exe":
            return previous
        return package
    return None


def install_downloaded_update(job, dest, update, choose_launcher):
    app, package = update.app, update.package
    if app_is_running(app):
        raise ValueError(message("{name} is still running. Exit it and try Install again.", name=job.name or job.id))
    if package != app:
        app = install_portable_item(job, package, dest, choose_launcher)
        if app is None:
            return False
    if not app_is_running(app):
        os.startfile(app, cwd=app.parent)
    return True


def run_batch(events, action, items, dest, targets_path, *, retry_delays=(), app_folder=None, previous_versions=0,
              install=False):
    storage = {"app_folder": app_folder, "targets_path": targets_path, "previous_versions": previous_versions}
    install_lock = Lock()

    def choose_launcher(choices):
        response = Queue()
        events.put(("choose_launcher", choices, response))
        return response.get()

    def process(item):
        index, (key, job, cancel_event) = item
        if cancel_event.is_set():
            result = Result("Canceled")
            events.put(("result", key, result))
            return result
        events.put(("started", key, "check" if action == "fetch" else action, index))
        if action != "fetch":
            result = execute(action, job, dest, targets, cancel_event=cancel_event,
                             update_app_path=update_app_path if action == "resume" else None, install=install, **storage)
        else:
            def retry():
                events.put(("retry", key))

            def progress(received, total):
                events.put(("progress", key, received, total))

            update_path = None if install else update_app_path
            result = prepare_fetch(job, dest, targets, cancel_event=cancel_event, retry_delays=retry_delays,
                                   on_retry=retry, update_app_path=update_path, **storage)
            if not isinstance(result, Result):
                events.put(("prepared", key))
                result = result.run(on_progress=progress, cancel_event=cancel_event, on_retry=retry,
                                    update_app_path=update_path)
        if result.app_update and result.status in ("Updated", "Cached"):
            try:
                with install_lock:
                    if cancel_event.is_set() or not install_downloaded_update(job, dest, result.app_update, choose_launcher):
                        result = Result("Cached", result.local, result.available, message("Canceled"))
            except ERRORS as exc:
                result = Result("Error", result.local, result.available, error_detail(exc))
        events.put(("result", key, result))
        return result

    def github_paused(item):
        _, (key, _, _) = item
        events.put(("github_paused", key))

    def is_canceled(item):
        _, (_, _, cancel_event) = item
        return cancel_event.is_set()

    try:
        targets = batch_targets(targets_path, dest, app_folder, (job for _, job, _ in items))
        if action == "fetch":
            dest.mkdir(parents=True, exist_ok=True)
        for _ in batch_map(action, process, enumerate(items, 1), on_github_pause=github_paused,
                           is_canceled=is_canceled):
            pass
    except Exception as exc:
        events.put(("failed", error_detail(exc)))
    finally:
        events.put(("done",))


def run_checklists(events, items, history):
    try:
        for index, (key, item, token) in enumerate(items, 1):
            if not token.is_set():
                events.put(("started", key, "apply", index))
            for step in item.steps:
                if token.is_set():
                    events.put(("result", key, Result("Canceled")))
                    break
                status, output, history_error = run_checklist_step(
                    item, step, item.software_folder, Path(key).parent, history)
                if history_error or status == "Error":
                    events.put(("failed", message("{name} · {step}: {error}", name=item.name or item.id,
                                                     step=step.label, error=history_error or output)))
            else:
                events.put(("result", key, Result(history.summary(item))))
    except Exception as exc:
        events.put(("failed", error_detail(exc)))
    finally:
        events.put(("done",))


class ShelfWindow:
    def __init__(self, root, catalog, dest, targets, *, appearance_file=None, app_folder=None,
                 previous_versions=DEFAULT_PREVIOUS_VERSIONS):
        self.root, self.catalog, self.dest, self.targets = root, catalog, dest, targets
        self.app_root, self.previous_versions = app_folder, previous_versions
        self.jobs, self.results = {}, {}
        self.catalog_timer = None
        self.recipe_stamps = {}
        self.version_stamps = {}
        self.checked_items = set()
        self.busy = False
        self.exit_confirmation = None
        self.exit_confirmation_issue = None
        self.exiting = False
        self.requested_action = self.bulk_action = None
        self.install_key = None
        self.installing = set()
        self.cancel_events = {}
        self.active_items = {}
        self.github_paused = set()
        self.retry_counts = {}
        self.transfers = {}
        self.editor = None
        self.options = None
        self.events = Queue()
        self.publication_timer = None
        self.relf_update_timer = self.relf_check_timer = None
        self.relf_checking = self.relf_check_manual = False
        self.relf_refresh_timer = None
        self.relf_refresh_active = False
        self.relf_refresh_frame = 0
        self.relf_rate_limited = self.relf_rate_limit_without_reset = False
        self.relf_rate_limit_timer = None
        self.relf_dialog = None
        self.relf_check_warning = ""
        self.relf_pending = self.relf_staging = None
        self.relf_update_cancel = Event()
        self.relf_announcements = Queue()
        self.relf_announced_version = None
        self.relf_next_check_at = 0
        self.relf_feed_stopped = Event()
        root.title("Relf")
        if sys.platform == "win32":
            root.iconbitmap(default=str(ASSETS / "relf.ico"))
        else:
            root.iconphoto(True, tk.PhotoImage(master=root, file=ASSETS / "relf-32.png"))
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        self.style = ttk.Style(root)
        self.style.theme_use("clam")
        self.appearance_file = appearance_file or preference_path()
        self.relf_release_file = self.appearance_file.with_name("latest-relf-release.json")
        self.relf_latest_version, self.relf_latest_update = read_cached_release(self.relf_release_file)
        if self.relf_latest_version is None:
            with suppress(OSError, UnicodeError):
                previous_version = self.appearance_file.with_name("latest-relf-version.txt")
                self.relf_latest_version = previous_version.read_text(encoding="utf-8").strip() or None
        self.checklist_history = ChecklistHistory(self.appearance_file.with_name("checklist-results"), catalog)
        self.app_icons_file = self.appearance_file.with_name("app-icons.txt")
        try:
            show_icons = self.app_icons_file.read_text(encoding="utf-8").strip() == "show"
        except (OSError, UnicodeError):
            show_icons = False
        self.show_app_icons = tk.BooleanVar(root, value=show_icons)
        self.app_images = {}
        self.icon_requests = {}
        self.icon_tasks = Queue()
        self.icon_results = Queue()
        self.icon_stopped = Event()
        self.icon_thread = None
        self.icon_timer = None
        self.store_icon_queue = {}
        self.language_file = self.appearance_file.with_name("language.txt")
        self.language = read_language(self.language_file)
        set_language(self.language)
        mode, palette_name = read_appearance(self.appearance_file)
        self.mode = tk.StringVar(root, value=mode)
        self.palette_name = tk.StringVar(root, value=palette_name)
        self.palette = None
        self.applied_titlebar = None
        self.theme_timer = None

        self.view = tk.StringVar(root, value="all")
        self.sort_column = "Category"
        self.sort_descending = False
        self.search, self.page_title = tk.StringVar(root), tk.StringVar(root)
        self.empty_title, self.empty_detail = tk.StringVar(root), tk.StringVar(root)
        self.view_counts = {name: tk.StringVar(root) for name in VIEWS}
        self.category_groups = {}
        self.category_images = {}
        self.icon_widgets = {}
        self.images = {}
        self.panes = tk.PanedWindow(root, orient="horizontal", borderwidth=0, sashwidth=1,
                                    sashrelief="flat", opaqueresize=True)
        self.panes.grid(row=0, column=0, sticky="nsew")
        self.build_sidebar()

        body = ttk.Frame(self.panes, padding=(WINDOW_SIDE_PADDING, 18, WINDOW_SIDE_PADDING, 16))
        self.panes.add(body, minsize=440, stretch="always")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)
        heading = ttk.Frame(body)
        heading.grid(row=0, column=0, sticky="ew", pady=(0, 16))
        heading.columnconfigure(1, weight=1)
        self.title_icon = ttk.Label(heading, style="Title.TLabel")
        self.title_icon.grid(row=0, column=0, padx=(0, 8), pady=("4p", 0))
        self.title_label = FittedLabel(heading, style="Title.TLabel", anchor="w")
        self.title_label.grid(row=0, column=1, sticky="nsew")
        self.page_title.trace_add("write", lambda *_: self.title_label.set_text(self.page_title.get()))
        self.build_search(heading)
        self.table_area = ttk.Frame(body)
        self.table_area.grid(row=1, column=0, sticky="nsew")
        card = ttk.Frame(self.table_area, style="Line.TFrame", padding=(1, 1, 0, 1))
        card.pack(fill="x")
        card.columnconfigure(0, weight=1)
        card.rowconfigure(2, weight=1)
        self.build_commands(card)
        self.build_table(card)
        self.table_area.bind("<Configure>", self.fit_table_rows)
        self.tree.bind("<Configure>", self.fit_table_rows, add="+")
        self.build_footer()
        self.captions = {widget: str(widget.cget("text")) for widget in (
            self.search_clear, self.reset_search_button,
            self.add_button, self.edit_button, self.more_button, self.relf_refresh_button)}
        self.search.trace_add("write", self.search_changed)
        self.view.trace_add("write", self.view_changed)
        root.bind("<Control-f>", self.focus_search)
        root.bind("<ButtonPress>", self.blur_search_on_outside_click, add="+")
        root.bind("<Map>", self.on_map, add="+")
        root.bind("<Destroy>", self.on_destroy, add="+")
        self.refresh_theme()
        self.refresh_labels()
        self.highlight_view()
        self.reload()
        self.catalog_timer = root.after(CATALOG_POLL_MS, self.poll_catalog)
        self.update_search_hint()
        self.restore_sidebar()
        width, height = initial_geometry(root, 1120, 680)
        root.minsize(min(760, width), min(430, height))
        self.window_file = self.appearance_file.with_name("window-placement.txt")
        self.normal_window_bounds = None
        self.window_maximized = False
        self.restore_window()
        root.bind("<Configure>", self.track_window, add="+")
        self.poll_relf_rate_limit()

    def restore_window(self):
        try:
            mode, *values = self.window_file.read_text(encoding="utf-8").split()
            x, y, width, height = map(int, values)
        except (OSError, ValueError):
            return
        if mode not in ("normal", "zoomed") or not (0 < width <= 65535 and 0 < height <= 65535):
            return
        left, top, right, bottom = work_area(self.root, bounds=(x, y, width, height))
        # Keep a reachable title bar when the old monitor has been disconnected.
        if x + width < left + 64 or x > right - 64 or not top - 12 <= y <= bottom - 32:
            width, height = min(width, right - left), min(height, bottom - top)
            x, y = max(left, min(x, right - width)), max(top, min(y, bottom - height))
        self.normal_window_bounds = (x, y, width, height)
        self.root.geometry(f"{width}x{height}+{x}+{y}")
        if mode == "zoomed" and sys.platform == "win32":
            self.window_maximized = True
            if self.root.state() != "withdrawn":
                self.root.update_idletasks()
                self.root.state("zoomed")

    def track_window(self, event=None):
        if event is not None and event.widget is not self.root:
            return
        state = self.root.state()
        if state == "normal":
            self.normal_window_bounds = (self.root.winfo_x(), self.root.winfo_y(),
                                         self.root.winfo_width(), self.root.winfo_height())
            self.window_maximized = False
        elif state == "zoomed":
            self.window_maximized = True

    def build_sidebar(self):
        self.sidebar = rail = ttk.Frame(self.panes, style="Sidebar.TFrame", padding=(10, 19, 10, 2))
        self.panes.add(rail, minsize=150, stretch="never")
        rail.columnconfigure(0, weight=1)
        rail.rowconfigure(len(VIEWS) + 1, weight=1)
        self.sidebar_compact = False
        self.sidebar_file = self.appearance_file.with_name("sidebar.txt")
        # Extend the one-pixel sash into the sidebar's unused right padding.
        self.sidebar_grip = ttk.Frame(rail, style="Sidebar.TFrame", cursor="sb_h_double_arrow")
        self.sidebar_grip.bind("<ButtonPress-1>", self.start_sidebar_drag)
        self.sidebar_grip.bind("<B1-Motion>", self.drag_sidebar)
        for handle in (self.sidebar_grip, self.panes):
            handle.bind("<ButtonRelease-1>", self.finish_sidebar_drag)

        self.nav_buttons, self.nav_counts = {}, {}
        nav_icons = {"checklist": "list_checks", "all": "eye", "updates": "updates",
                     "progress": "hourglass", "attention": "problems", "local": "folder", "disabled": "pause_circle"}
        for row, (name, title) in enumerate(VIEWS.items()):
            button = ttk.Button(rail, text=title, command=lambda n=name: self.select_view(n), style="Nav.TButton",
                                compound="left")
            button.grid(row=row, column=0, sticky="ew", pady=2)
            self.nav_buttons[name] = button
            self.icon_widgets[button] = (nav_icons[name], "text", 20)
            count = ttk.Label(button, textvariable=self.view_counts[name], style="Count.Nav.TLabel")
            bind_button_badge(button, count, lambda n=name: self.sync_nav_count(n))
            self.nav_counts[name] = count

        self.categories_file = self.appearance_file.with_name("categories-expanded.txt")
        try:
            self.categories_expanded = self.categories_file.read_text(encoding="utf-8").strip() != "collapsed"
        except (OSError, UnicodeError):
            self.categories_expanded = True
        self.categories_button = ttk.Button(rail, style="Nav.TButton", compound="left",
                                            command=self.toggle_categories)
        self.icon_widgets[self.categories_button] = ("tags", "text", 20)
        self.categories_button.grid(row=len(VIEWS), column=0, sticky="ew", pady=2)
        self.categories_arrow = tk.Label(self.categories_button, highlightthickness=0, borderwidth=0,
                                         padx=0, pady=0, takefocus=0)
        icon = "list_chevron_up" if self.categories_expanded else "list_chevron_down"
        self.icon_widgets[self.categories_arrow] = (icon, "text", 20)
        bind_button_badge(self.categories_button, self.categories_arrow, self.sync_categories_button)
        self.sidebar_body = ttk.Frame(rail, style="Sidebar.TFrame")
        self.sidebar_body.grid(row=len(VIEWS) + 1, column=0, sticky="nsew")
        self.sidebar_body.columnconfigure(0, weight=1)
        self.sidebar_body.rowconfigure(0, weight=1)
        self.category_panel = ttk.Frame(self.sidebar_body, style="Sidebar.TFrame")
        self.category_panel.grid(row=0, column=0, sticky="new")
        self.category_list = FittedTreeview(self.category_panel, columns=("name", "count", "gutter"), show="tree",
                                            height=1, selectmode="browse", style="Categories.Treeview",
                                            cell_insets=TK_CELL_INSETS)
        self.category_list.column("#0", width=36, minwidth=36, stretch=False)
        self.category_list.column("name", width=80, minwidth=1)
        self.category_list.column("count", stretch=False, anchor="e")
        self.category_list.column("gutter", width=0, minwidth=0, stretch=False)
        self.category_scrollbar = grid_scrollable(self.category_list, reserve_space=False)
        self.category_list.grid_configure(row=1, columnspan=2)
        self.category_scrollbar.grid_configure(row=1)
        self.category_panel.rowconfigure(0, weight=0)
        self.category_panel.rowconfigure(1, weight=1)
        self.category_scroll_arrows = []
        for row, glyph, icon, step in ((0, ARROW_UP, "triangle_up", -1), (2, ARROW_DOWN, "triangle_down", 1)):
            button = ttk.Button(self.category_panel, text=glyph, compound="image", style="Compact.Nav.TButton",
                                padding=(0, 1), command=lambda step=step: self.category_list.yview_scroll(step, "units"))
            button.grid(row=row, column=0, columnspan=2, sticky="ew")
            button.grid_remove()
            self.category_scroll_arrows.append(button)
            self.icon_widgets[button] = (icon, "text", 17)
        self.category_list.configure(yscrollcommand=self.sync_category_scroll)
        self.category_list.bind("<<TreeviewSelect>>", self.category_selected)
        self.category_menu = AppMenu(self.category_list)
        self.category_menu.add_action(RENAME, lambda: self.edit_category(rename=True), icon="edit")
        self.category_menu_key = None
        self.bind_context_menu(self.category_list)

        self.sidebar_footer = footer = ttk.Frame(self.sidebar_body, style="Sidebar.TFrame")
        footer.grid(row=1, column=0, sticky="sew")
        footer.columnconfigure(0, weight=1)
        self.options_button = ttk.Button(footer, text="Settings", command=self.open_options,
                                         style="Nav.TButton", compound="left")
        self.icon_widgets[self.options_button] = ("settings", "text", 20)

        self.sidebar_toggle = ttk.Button(footer, text="Collapse sidebar", compound="image",
                                         style="Compact.Nav.TButton", command=self.toggle_sidebar)
        self.position_sidebar_toggle()
        self.icon_widgets[self.sidebar_toggle] = ("collapse", "text", 20)
        self.sidebar_body.bind("<Configure>", self.fit_category_rows)

        self.sidebar_hint = ttk.Label(self.root, style="SidebarHint.TLabel")
        self.sidebar_hint_timer = None
        self.sidebar_labels = {button: (VIEWS[name], self.nav_counts[name]) for name, button in self.nav_buttons.items()}
        self.sidebar_labels[self.categories_button] = ("Categories", self.categories_arrow)
        self.sidebar_labels[self.options_button] = ("Settings", None)
        for button, (_, badge) in self.sidebar_labels.items():
            button.bind("<Configure>", lambda _, b=button: self.fit_sidebar_button(b))
            if badge is not None:
                badge.bind("<Configure>", lambda _, b=button: self.fit_sidebar_button(b))
        for button in (self.sidebar_toggle, *self.sidebar_labels):
            for event in ("<Enter>", "<FocusIn>"):
                button.bind(event, self.show_sidebar_hint, add="+")
            for event in ("<Leave>", "<FocusOut>", "<Unmap>"):
                button.bind(event, self.hide_sidebar_hint, add="+")

    def sync_categories_button(self):
        selected = self.categories_expanded if self.sidebar_compact else self.view.get() in self.category_groups
        self.categories_button.state(["selected" if selected else "!selected"])
        state = self.categories_button.state()
        self.categories_arrow.configure(background=self.style.lookup("Nav.TButton", "background", state))

    def position_sidebar_toggle(self):
        padding = 2 if self.sidebar_compact else (4, 2)
        self.options_button.grid(row=1, column=0, sticky="ew", pady=padding)
        if self.sidebar_compact:
            self.sidebar_grip.place_forget()
            self.sidebar_toggle.grid(row=0, column=0, sticky="ew", padx=0, pady=2)
        else:
            self.sidebar_grip.place(relx=1, anchor="ne", width=5, relheight=1, bordermode="outside")
            self.sidebar_toggle.grid(row=1, column=1, sticky="e", padx=(BUTTON_GAP, 0), pady=padding)

    def fit_sidebar_button(self, button):
        label, badge = self.sidebar_labels[button]
        caption = tr(label)
        if self.sidebar_compact:
            if badge is not None:
                badge.place_forget()
            button.configure(text=caption, padding="")
            return
        # Leave the icon at the same inset on every row. Only the caption shrinks.
        right = NAV_ICON_INSET if badge is None else badge.winfo_reqwidth() + 14
        padding = (NAV_ICON_INSET, 9, right, 9)
        if tuple(map(int, button["padding"])) != padding:
            button.configure(padding=padding)
        available = button.winfo_width()
        if available > 1 and button in self.images:
            font = self.style.lookup("Nav.TButton", "font")
            gap = int(self.style.lookup("Nav.TButton", "space"))
            width = available - padding[0] - right - self.images[button][0].width() - gap
            # Expansion changes the button style before it has room for the badge.
            if badge is not None:
                if width < 0:
                    badge.place_forget()
                elif not badge.winfo_manager():
                    badge.place(relx=1, rely=0.5, x=-10, anchor="e")
            caption = fit_text(button, font, caption, width)
        if caption != button["text"]:
            button.configure(text=caption)

    def show_sidebar_hint(self, event):
        self.hide_sidebar_hint()
        button = event.widget
        full = button["text"] if button is self.sidebar_toggle else tr(self.sidebar_labels[button][0])
        if button is self.sidebar_toggle or self.sidebar_compact or button["text"] != full:
            if event.type == tk.EventType.Enter and not self.track_sidebar_hint_hover(button):
                return
            self.sidebar_hint.configure(text=full)
            self.sidebar_hint.place(in_=button, relx=1, x=8, rely=0.5, anchor="w")
            self.sidebar_hint.lift()

    def track_sidebar_hint_hover(self, button):
        self.sidebar_hint_timer = None
        target = button.winfo_containing(*button.winfo_pointerxy())
        if target is not button and getattr(target, "master", None) is not button:
            self.hide_sidebar_hint()
            return False
        self.sidebar_hint_timer = self.root.after(250, self.track_sidebar_hint_hover, button)
        return True

    def hide_sidebar_hint(self, _event=None):
        if self.sidebar_hint_timer is not None:
            self.root.after_cancel(self.sidebar_hint_timer)
            self.sidebar_hint_timer = None
        self.sidebar_hint.place_forget()

    def start_sidebar_drag(self, event):
        self.sidebar_drag_offset = self.panes.sash_coord(0)[0] - event.x_root

    def drag_sidebar(self, event):
        self.panes.sash_place(0, event.x_root + self.sidebar_drag_offset, 0)

    def finish_sidebar_drag(self, event):
        if not self.sidebar_compact:
            self.root.update_idletasks()
            self.expanded_sidebar_width = self.panes.sash_coord(0)[0]
            self.save_sidebar()

    def save_sidebar(self):
        mode = "collapsed" if self.sidebar_compact else "expanded"
        try:
            write_preference(self.sidebar_file, f"{mode}\n{self.expanded_sidebar_width}\n")
        except OSError as exc:
            self.set_status("Could not save preference: {error}", error=exc)

    def restore_sidebar(self):
        try:
            mode, width = self.sidebar_file.read_text(encoding="utf-8").split()
            width = int(width)
        except (OSError, ValueError):
            return
        if mode not in ("expanded", "collapsed") or width < 150:
            return
        self.expanded_sidebar_width = min(width, self.root.winfo_screenwidth())
        self.sidebar_compact = mode == "collapsed"
        self.apply_sidebar_layout()

    def toggle_sidebar(self):
        if not self.sidebar_compact:
            self.expanded_sidebar_width = self.sidebar.winfo_width()
        with keep_view_visible(self.root):
            self.sidebar_compact = not self.sidebar_compact
            self.apply_sidebar_layout()
        self.save_sidebar()

    def apply_sidebar_layout(self):
        compact = self.sidebar_compact
        self.position_sidebar_toggle()
        self.hide_sidebar_hint()
        for button in self.sidebar_labels:
            button.configure(compound="image" if compact else "left",
                             style="Compact.Nav.TButton" if compact else "Nav.TButton")
            self.fit_sidebar_button(button)
        self.refresh_icon(self.categories_button)
        self.category_list.configure(displaycolumns=() if compact else "#all",
                                     style="Compact.Categories.Treeview" if compact else "Categories.Treeview")
        icon_width = self.categories_button.winfo_reqwidth() if compact else 36
        self.category_list.column("#0", width=icon_width, minwidth=icon_width)
        self.sync_category_scroll(*self.category_list.yview())
        self.position_categories()
        self.sidebar_toggle.configure(text=tr("Expand sidebar" if compact else "Collapse sidebar"))
        self.icon_widgets[self.sidebar_toggle] = ("expand" if compact else "collapse", "text", 20)
        self.refresh_icon(self.sidebar_toggle)
        if compact:
            self.root.update_idletasks()
        width = self.sidebar.winfo_reqwidth() if compact else self.expanded_sidebar_width
        self.panes.paneconfigure(self.sidebar, width=width, minsize=0 if compact else 150)
        self.panes.configure(sashwidth=0 if compact else 1)

    def position_categories(self):
        if self.category_groups:
            self.categories_button.grid()
            self.sync_categories_button()
        else:
            self.categories_button.grid_remove()
        if self.category_groups and self.categories_expanded:
            self.category_panel.grid()
            self.fit_category_rows()
        else:
            self.category_panel.grid_remove()

    def sync_category_scroll(self, first, last):
        if self.sidebar_compact:
            self.category_scrollbar.grid_remove()
            up, down = self.category_scroll_arrows
            up.state(["disabled" if float(first) <= 0 else "!disabled"])
            down.state(["disabled" if float(last) >= 1 else "!disabled"])
        else:
            self.category_scrollbar.set(first, last)

    def fit_category_rows(self, event=None):
        if not self.category_groups:
            return
        available = self.sidebar_body.winfo_height() - self.sidebar_footer.winfo_reqheight()
        row_height = int(self.style.lookup("Categories.Treeview", "rowheight"))
        overflow = available < len(self.category_groups) * row_height
        for button in self.category_scroll_arrows:
            if self.sidebar_compact and overflow:
                button.grid()
                available -= button.winfo_reqheight()
            else:
                button.grid_remove()
        rows = min(len(self.category_groups), max(0, (available + row_height - 1) // row_height))
        # The count cell supplies four more pixels, for a 12-pixel right margin.
        gutter = 8
        if overflow and not self.sidebar_compact:
            gutter += self.category_scrollbar.winfo_reqwidth()
        if self.category_list.column("gutter", "width") != gutter:
            self.category_list.column("gutter", width=gutter)
        if int(self.category_list.cget("height")) != rows:
            self.category_list.configure(height=rows)

    def toggle_categories(self):
        self.categories_expanded = not self.categories_expanded
        icon = "list_chevron_up" if self.categories_expanded else "list_chevron_down"
        self.icon_widgets[self.categories_arrow] = (icon, "text", 20)
        self.refresh_icon(self.categories_arrow)
        if self.sidebar_compact:
            self.refresh_icon(self.categories_button)
        self.position_categories()
        try:
            write_preference(self.categories_file, "expanded\n" if self.categories_expanded else "collapsed\n")
        except OSError as exc:
            self.set_status("Could not save preference: {error}", error=exc)

    def category_selected(self, event):
        selected = self.category_list.selection()
        if selected and selected[0] != self.view.get():
            self.select_view(selected[0])

    def refresh_categories(self, *, force=True):
        groups = {}
        for key, job in self.jobs.items():
            if isinstance(job, (Recipe, LocalItem)):
                groups.setdefault("category:" + job.category, []).append(key)
        if not force and groups == self.category_groups:
            return
        self.category_groups = groups
        listing = self.category_list
        font = tkfont.Font(root=self.root, font=self.style.lookup(listing.cget("style"), "font"))
        text_width = max((font.measure(str(len(keys))) for keys in groups.values()), default=0)
        count_width = text_width + listing.cell_insets
        listing.column("count", width=count_width, minwidth=count_width)
        listing.delete(*listing.get_children())
        for view in sorted(groups, key=lambda v: self.view_title(v).casefold()):
            name = category_icon(view.removeprefix("category:"))
            if name not in self.category_images:
                self.set_category_icon(name)
            listing.insert("", "end", iid=view, text=self.view_title(view), tags=(name,))
            listing.set_values(view, (self.view_title(view), len(groups[view]), ""))
        self.position_categories()
        if self.view.get() not in VIEWS and self.view.get() not in groups:
            self.view.set("all")
        else:
            self.highlight_view()

    def view_title(self, view):
        if view in VIEWS:
            return tr(VIEWS[view])
        return view.removeprefix("category:") or tr("Uncategorized")

    def build_search(self, heading):
        self.search_border = ttk.Frame(heading, style="Line.TFrame", padding=1)
        self.search_border.grid(row=0, column=2, sticky="e", padx=(10, 0))
        self.search_field = field = ttk.Frame(self.search_border, style="Search.Surface.TFrame", padding=(8, 2))
        field.pack()
        self.search_lens = lens = ttk.Label(field, style="Search.Small.TLabel")
        lens.grid(row=0, column=0)
        self.icon_widgets[lens] = ("search", "muted", 16)
        self.search_entry = ttk.Entry(field, textvariable=self.search, width=26, style="Search.TEntry",
                                      validate="key", validatecommand=(
                                          field.register(self.limit_search_input), "%P", "%i", "%S"))
        self.search_entry.grid(row=0, column=1, sticky="ew")
        self.search_hint = FittedLabel(self.search_entry, anchor="w", style="Small.TLabel", cursor="xterm")
        for widget in (self.search_border, field, lens, self.search_hint):
            widget.bind("<Button-1>", self.focus_search)
        self.search_clear = ttk.Button(self.search_entry, text="Clear", compound="image",
                                       style="Search.Command.TButton",
                                       padding=(3, 2), cursor="arrow", command=self.clear_search)
        self.icon_widgets[self.search_clear] = ("close", "muted", 16)
        for widget in (self.search_entry, self.search_clear):
            for event in ("<FocusIn>", "<FocusOut>"):
                widget.bind(event, lambda _: self.root.after_idle(self.update_search_hint))
            widget.bind("<Escape>", self.clear_search)

    def limit_search_input(self, proposed, index, inserted):
        if len(proposed) <= SEARCH_CHAR_LIMIT:
            return True
        # For an oversized paste, keep what fits between the existing prefix and suffix.
        remaining = SEARCH_CHAR_LIMIT - len(self.search.get())
        if remaining > 0:
            self.search_entry.insert(index, inserted[:remaining])
        return False

    def focus_search(self, event=None):
        self.search_entry.focus_set()
        self.search_entry.selection_range(0, "end")
        return "break"

    def clear_search(self, event=None):
        self.tree.focus_set()
        self.search.set("")
        return "break"

    def blur_search_on_outside_click(self, event):
        if self.root.focus_get() not in (self.search_entry, self.search_clear):
            return
        widget = event.widget
        while widget is not None:
            if widget is self.search_border:
                return
            widget = widget.master
        # Labels and empty frames do not take focus when clicked.
        self.root.focus_set()

    def update_search_hint(self):
        self.search_hint.set_text(tr("Search"))
        focused = self.root.focus_get() in (self.search_entry, self.search_clear)
        has_query = bool(self.search.get())
        for widget in (self.search_field, self.search_lens, self.search_entry, self.search_clear):
            widget.state(["alternate" if focused else "!alternate"])
        if focused or has_query:
            self.search_hint.place_forget()
        else:
            self.search_hint.place(x=4, rely=0.5, relwidth=1, width=-8, anchor="w")
        if has_query:
            self.search_clear.place(relx=1, rely=0.5, anchor="e")
        else:
            self.search_clear.place_forget()

    def search_changed(self, *_):
        self.update_search_hint()
        self.refresh_view()

    def select_view(self, name):
        if self.view.get() == name:
            self.view.set(name)
            return
        with keep_view_visible(self.root):
            self.view.set(name)

    def view_changed(self, *_):
        self.update_search_hint()
        self.show_batch_buttons()
        self.apply_columns()
        self.refresh_headings()
        self.highlight_view()
        self.refresh_view()

    def sync_nav_count(self, name):
        states = self.nav_buttons[name].state()
        self.nav_counts[name].state([s if s in states else f"!{s}" for s in ("active", "pressed", "selected", "focus")])

    def highlight_view(self):
        view = self.view.get()
        self.refresh_title_icon()
        for name, button in self.nav_buttons.items():
            state = ["selected" if name == view else "!selected"]
            button.state(state)
            self.sync_nav_count(name)
        self.sync_categories_button()
        listing = self.category_list
        if view in self.category_groups:
            listing.selection_set(view)
            listing.focus(view)
            listing.see(view)
        elif listing.selection():
            listing.selection_remove(*listing.selection())

    def refresh_title_icon(self):
        view = self.view.get()
        if view in self.nav_buttons:
            name, color, _ = self.icon_widgets[self.nav_buttons[view]]
        else:
            name, color = category_icon(view.removeprefix("category:")), "text"
        icon = (name, color, 28)
        if self.icon_widgets.get(self.title_icon) != icon:
            self.icon_widgets[self.title_icon] = icon
            self.refresh_icon(self.title_icon)

    def build_commands(self, card):
        side_padding = 9
        bar = ttk.Frame(card, style="Surface.TFrame", padding=(side_padding, 8))
        bar.grid(row=0, column=0, sticky="ew", padx=(0, 1))
        bar.columnconfigure(0, weight=1)
        batch = ttk.Frame(bar, style="Surface.TFrame")
        batch.grid(row=0, column=0, sticky="w")
        self.all_buttons = {}
        for action in ("fetch", "fetch_selected", *APPLY_ACTIONS):
            primary = action in ("fetch", "apply_selected")
            button = ttk.Button(batch, text=ALL_ACTIONS[action], command=lambda a=action: self.bulk_command(a),
                                style="Primary.TButton" if primary else "Command.TButton", width=-1, compound="left")
            button.grid(row=0, column=0 if primary else 1, padx=0 if primary else (BUTTON_GAP, 0))
            self.all_buttons[action] = button
            self.icon_widgets[button] = (BULK_ICONS[action], "on_accent" if primary else "text", 16)
        manage = ttk.Frame(bar, style="Surface.TFrame")
        manage.grid(row=0, column=1, sticky="e")
        self.add_button = ttk.Button(manage, text="Add item", command=self.open_editor, width=-1,
                                     style="Command.TButton", compound="left")
        self.edit_button = ttk.Button(manage, text="Edit item", command=self.edit_selected, width=-1,
                                      style="Command.TButton", compound="left")
        for button, icon in ((self.add_button, "add"), (self.edit_button, "edit")):
            button.pack(side="left", padx=(0, BUTTON_GAP))
            self.icon_widgets[button] = (icon, "text", 16)
        self.more_button = ttk.Button(manage, text="More", style="More.TMenubutton", width=-1,
                                      compound="left")
        self.icon_widgets[self.more_button] = ("more", "text", 16)
        self.more_menu = DropdownMenu(self.more_button)
        self.more_menu.add_action("Reload", self.reload, icon="reload")
        self.more_menu.add_action(ALL_ACTIONS["verify"], lambda: self.bulk_command("verify"), icon="verify")
        self.more_menu.add_action(CLOSE_RUNNING_APPS, self.close_apps, icon="close")
        self.more_menu.add_action(CHECK_RELF_UPDATES, self.check_relf_updates, icon="download")
        self.bulk_buttons = {**self.all_buttons, "verify": self.more_menu.buttons[ALL_ACTIONS["verify"]]}
        self.more_button.pack(side="left")

        def fit_commands(event=None):
            one_row_width = batch.winfo_reqwidth() + manage.winfo_reqwidth() + 2 * side_padding + BUTTON_GAP
            if bar.winfo_width() < one_row_width:
                manage.grid(row=1, column=0, sticky="w", pady=(4, 0))
            else:
                manage.grid(row=0, column=1, sticky="e", pady=0)
        bar.bind("<Configure>", fit_commands)
        batch.bind("<Configure>", fit_commands)
        manage.bind("<Configure>", fit_commands)
        self.show_batch_buttons()
        ttk.Frame(card, height=1, style="Line.TFrame").grid(row=1, column=0, sticky="ew")

    def show_batch_buttons(self):
        for action, button in self.all_buttons.items():
            if (action in APPLY_ACTIONS) == (self.view.get() == "checklist"):
                button.grid()
            else:
                button.grid_remove()

    def build_table(self, card):
        table = ttk.Frame(card, style="Line.TFrame")
        # The scrollbar supplies the right edge when visible. Leave one pixel when hidden.
        table.columnconfigure(1, minsize=1)
        table.grid(row=2, column=0, sticky="nsew")
        self.column_widths = COLUMN_WIDTHS.copy()
        self.widths_file = self.appearance_file.with_name("column-widths.json")
        try:
            saved = json.loads(self.widths_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        self.saved_widths = {"tracked": {}, "checklist": {}}
        for layout, widths in self.saved_widths.items():
            stored = saved.get(layout) if isinstance(saved, dict) else None
            if isinstance(stored, dict):
                for name in ("#0", *COLUMN_WIDTHS):
                    value = stored.get(name)
                    if type(value) is int and 1 <= value <= 32767:
                        widths[name] = value
        self.divider_pressed = False
        cols = tuple(self.column_widths)
        show = ("tree", "headings") if self.show_app_icons.get() else "headings"
        self.tree = FittedTreeview(table, columns=cols, show=show, selectmode="browse", height=4)
        self.tree.column("#0", width=36, minwidth=36, stretch=False)
        self.tree.heading("#0", command=self.toggle_visible_checkboxes)
        self.tree.tk.call(self.tree, "heading", "#0", "state", "alternate")
        for name in cols:
            self.tree.heading(name, anchor="center")
            if name in SORTABLE_COLUMNS:
                self.tree.heading(name, command=lambda column=name: self.sort_by(column))
            self.tree.column(name, minwidth=MIN_COLUMN_WIDTH, anchor="center")
        grid_scrollable(self.tree, reserve_space=False)
        self.table_horizontal_scrollbar = grid_horizontal_scrollbar(self.tree)
        for sequence in ("<Map>", "<Unmap>"):
            self.table_horizontal_scrollbar.bind(sequence, self.fit_table_rows)
        self.row_bars = []
        for _ in range(MAX_PARALLEL_ITEMS):
            bar = ttk.Progressbar(self.tree, style="Download.Horizontal.TProgressbar", takefocus=False)
            for sequence in ("<ButtonPress>", "<ButtonRelease>", "<B1-Motion>", "<MouseWheel>"):
                bar.bind(sequence, self.forward_row_pointer)
            self.row_bars.append(bar)
        # Initialize stretch widths once the table has space. Restore keeps its current widths.
        def fit_on_first_map(_event):
            self.tree.unbind("<Map>", first_map)
            self.fit_columns()

        first_map = self.tree.bind("<Map>", fit_on_first_map, add="+")
        self.tree.bind("<<TreeviewSelect>>", self.controls)
        self.tree.bind("<Button-1>", self.click_checkbox)
        self.tree.bind("<space>", self.toggle_focused_checkbox)
        self.tree.bind("<Double-Button-1>", self.open_row, add="+")
        self.tree.bind("<ButtonRelease-1>", self.finish_column_drag, add="+")
        self.tree.bind("<<DividerFitted>>", self.remember_column_widths)
        self.tree.bind("<Return>", self.open_row)
        self.build_column_menu()
        self.app_menu = AppMenu(self.tree)
        self.app_menu_key = None
        self.app_menu_close_path = None
        for action, label in ACTIONS.items():
            self.app_menu.add_action(label, lambda a=action: self.item_command(a), icon=ACTION_ICONS[action])
        self.app_menu.add_action("Disable updates", self.toggle_updates, icon="pause_circle")
        self.app_menu.add_separator()
        self.app_menu.add_action("Close", self.close_item, icon="close")
        self.app_menu.add_action("Install", self.install_item, icon="download")
        self.app_menu.add_action("Open app folder", self.open_app_folder, icon="folder_open")
        self.app_menu.add_action(MOVE, self.edit_category, icon="tag")
        self.app_menu.add_action("Edit item", lambda: self.open_editor(Path(self.app_menu_key)), icon="edit")
        self.app_menu.add_separator()
        for mode, icon in DELETE_ICONS.items():
            self.app_menu.add_action(mode, lambda m=mode: self.delete_selected_item(m), icon=icon)
        self.bind_context_menu(self.tree)
        self.empty_panel = ttk.Frame(self.tree, style="Surface.TFrame")
        title = FittedLabel(self.empty_panel, style="Empty.TLabel", anchor="center")
        title.pack(fill="x")
        self.empty_title.trace_add("write", lambda *_: title.set_text(self.empty_title.get()))
        ttk.Label(self.empty_panel, textvariable=self.empty_detail, style="Small.TLabel",
                  wraplength=300, justify="center").pack(pady=(4, 0))
        self.reset_search_button = ttk.Button(self.empty_panel, text="Reset search", compound="left",
                                              command=self.clear_search)
        self.icon_widgets[self.reset_search_button] = ("reload", "text", 16)

    def fit_table_rows(self, _event=None):
        tree = self.tree
        if not tree.winfo_ismapped():
            return
        # Leave the card's one-pixel bottom border below the table.
        available = self.table_area.winfo_rooty() + self.table_area.winfo_height() - tree.winfo_rooty() - 1
        scrollbar = self.table_horizontal_scrollbar
        horizontal_scroll = scrollbar.winfo_manager() == "grid"
        if horizontal_scroll:
            available -= scrollbar.winfo_reqheight()
        row_height = int(self.style.lookup("Treeview", "rowheight"))
        current = int(tree["height"])
        heading = tree.winfo_reqheight() - current * row_height
        body = available - heading
        count = len(tree.get_children())
        if count and not horizontal_scroll:
            # The card can clip a partial row when there's no scrollbar below it.
            body += row_height - 1
        rows = max(1, body // row_height)
        if count:
            rows = min(count, rows)
        if rows != current:
            tree.configure(height=rows)

    def forward_row_pointer(self, event):
        # Let the tree handle selection, context menus and scrolling over the bar.
        options = {"x": event.widget.winfo_x() + event.x, "y": event.widget.winfo_y() + event.y,
                   "state": event.state, "time": event.time}
        if event.type == tk.EventType.MouseWheel:
            options["delta"] = event.delta
        elif event.type in (tk.EventType.ButtonPress, tk.EventType.ButtonRelease):
            options["button"] = event.num
        self.tree.event_generate(f"<{event.type.name}>", **options)
        return "break"

    def position_row_progress(self):
        transfers = iter(self.transfers.items())
        for bar in self.row_bars:
            key, progress = next(transfers, (None, None))
            bounds = self.tree.bbox(key, "Status") if key and "Status" in self.tree["displaycolumns"] else ()
            if bounds:
                x, y, width, height = bounds
                bar_width = min(160, width - 12)
                bar_y = y + height - 12
                if bar_width > 0 and self.tree.identify_row(bar_y) == key:
                    received, total = progress
                    if total:
                        bar.configure(mode="determinate", value=min(100, received * 100 / total))
                    else:
                        bar.configure(mode="indeterminate")
                        bar.step()
                    bar.place(x=x + (width - bar_width) // 2, y=bar_y, width=bar_width, height=10)
                    continue
            bar.place_forget()

    def build_column_menu(self):
        self.column_menu = AppMenu(self.tree)
        # Tk exposes the icon column (#0) separately from the named data columns.
        self.column_menu.add_checkbutton("Item icon", self.show_app_icons, self.change_app_icons)
        columns = self.tree["columns"]
        self.columns_file = self.appearance_file.with_name("hidden-columns.txt")
        try:
            hidden = set(self.columns_file.read_text(encoding="utf-8").splitlines())
        except (OSError, UnicodeError):
            hidden = set()
        if "App name" in hidden:  # Saved by versions before the column was renamed.
            hidden.add("Name")
        if hidden.issuperset(columns):
            hidden.clear()
        self.column_visibility = {}
        for name in columns:
            visible = tk.BooleanVar(self.tree, value=name not in hidden)
            self.column_visibility[name] = visible
            self.column_menu.add_checkbutton(name, visible, self.change_columns)
        self.apply_columns()

    def apply_columns(self):
        visible = tuple(name for name, flag in self.column_visibility.items() if flag.get())
        for name, button in self.column_menu.buttons.items():
            button.state(["disabled" if visible == (name,) else "!disabled"])
        checklist = self.view.get() == "checklist"
        if checklist:
            visible = ("Name", "Status")
        self.tree.configure(displaycolumns=visible,
                            show=("tree", "headings") if checklist or self.show_app_icons.get() else "headings")
        # Tk's heading state command preserves the native hover and pressed flags.
        for name in visible:
            state = "!alternate" if name == visible[-1] else "alternate"
            self.tree.tk.call(self.tree, "heading", name, "state", state)
        self.fit_columns()

    def fit_columns(self):
        # Changing displaycolumns alone leaves ttk's old stretch allocation in place.
        # Start from the preferred widths so repeated toggles produce a stable layout.
        checklist = self.view.get() == "checklist"
        saved = self.saved_widths["checklist" if checklist else "tracked"]
        self.tree.column("#0", width=saved.get("#0", 36))
        for name in self.tree["displaycolumns"]:
            width = self.column_widths[name]
            if checklist and name == "Status":
                width = max(width, self.checklist_status_width)
            self.tree.column(name, width=max(MIN_COLUMN_WIDTH, saved.get(name, width)))

    def finish_column_drag(self, event):
        if self.divider_pressed:
            self.divider_pressed = False
            self.remember_column_widths(event)

    def remember_column_widths(self, _event):
        saved = self.saved_widths["checklist" if self.view.get() == "checklist" else "tracked"]
        for name in ("#0", *self.tree["displaycolumns"]):
            saved[name] = self.tree.column(name, "width")
        try:
            write_preference(self.widths_file, json.dumps(self.saved_widths))
        except OSError as exc:
            self.set_status("Could not save preference: {error}", error=exc)

    def change_columns(self):
        self.apply_columns()
        hidden = (name for name, flag in self.column_visibility.items() if not flag.get())
        try:
            write_preference(self.columns_file, "".join(f"{name}\n" for name in hidden))
        except OSError as exc:
            self.set_status("Columns changed for this session. Could not save preference: {error}", error=exc)

    def click_checkbox(self, event):
        region = self.tree.identify_region(event.x, event.y)
        self.divider_pressed = region == "separator"
        if self.view.get() == "checklist" and region == "tree":
            if key := self.tree.identify_row(event.y):
                self.tree.selection_set(key)
                self.tree.focus(key)
                self.tree.focus_set()
                self.toggle_checked(key)
                return "break"

    def toggle_focused_checkbox(self, event):
        if self.view.get() == "checklist":
            self.toggle_checked(self.tree.focus())
            return "break"

    def toggle_checked(self, key):
        if not self.busy and isinstance(self.jobs.get(key), Checklist):
            self.checked_items.symmetric_difference_update((key,))
            self.refresh_row_tags(key)
            self.controls()

    def visible_checklists(self):
        return [key for key in self.tree.get_children() if isinstance(self.jobs[key], Checklist)]

    def toggle_visible_checkboxes(self):
        if self.view.get() != "checklist" or self.busy:
            return
        keys = self.visible_checklists()
        if self.checked_items.issuperset(keys):
            self.checked_items.difference_update(keys)
        else:
            self.checked_items.update(keys)
        for key in keys:
            self.refresh_row_tags(key)
        self.controls()

    def refresh_checkbox_column(self):
        checklist = self.view.get() == "checklist"
        fallback = self.app_column_icon if self.show_app_icons.get() else ""
        for checked, tag in ((False, "unchecked"), (True, "checked")):
            self.tree.tag_configure(tag, image=checkbox_image(checked, self.busy) if checklist else fallback)
        self.tree.tag_configure("invalid_checklist", image="" if checklist else fallback)
        heading = self.app_column_icon
        if checklist:
            keys = self.visible_checklists()
            heading = header_image(len(self.checked_items.intersection(keys)), len(keys), self.busy)
        self.tree.heading("#0", image=heading)

    def open_row(self, event):
        if event.type == tk.EventType.ButtonPress:
            if self.tree.identify_region(event.x, event.y) not in ("tree", "cell"):
                return  # Let Tk handle a second click on a heading or separator.
            key = self.tree.identify_row(event.y)
            if not key:
                return "break"
            if self.view.get() == "checklist" and self.tree.identify_column(event.x) == "#0":
                return self.click_checkbox(event)
            self.tree.selection_set(key)
        self.edit_selected()
        return "break"

    def build_footer(self):
        self.status = tk.StringVar(self.root)
        self.status_message = ""
        self.status_clear_timer = None
        ttk.Frame(self.root, height=1, style="Line.TFrame").grid(row=1, column=0, sticky="ew")
        footer = ttk.Frame(self.root, style="Surface.TFrame", padding=(18, 0, 0, 0))
        footer.grid(row=2, column=0, sticky="ew")
        footer.columnconfigure(2, weight=1)
        self.count = ttk.Label(footer, style="Footer.TLabel")
        self.count.grid(row=0, column=0, pady=6)
        ttk.Label(footer, text="·", style="Footer.TLabel").grid(row=0, column=1, padx=7)
        self.download_progress = DownloadProgress(footer, label_style="Footer.TLabel")
        self.download_progress.grid(row=0, column=3, padx=(12, 0))
        self.download_progress.grid_remove()
        self.relf_update_button = ttk.Button(footer, text=tr("Relf update available"),
                                            style="Footer.Command.TButton", compound="left",
                                            command=self.open_relf_install_dialog)
        self.icon_widgets[self.relf_update_button] = ("updates", "text", 16)
        self.relf_update_button.grid(row=0, column=4, padx=(12, 0))
        self.relf_update_button.grid_remove()

        def ready_update_text(_x, _y):
            if self.relf_pending is not None:
                update, _stage = self.relf_pending
                return tr("Relf v{version} is available", version=update.version)

        FullTextTooltip(self.relf_update_button, ready_update_text)
        refresh = self.relf_refresh_button = ttk.Button(
            footer, text=CHECK_RELF_UPDATES, style="Footer.Command.TButton", compound="image",
            command=self.check_relf_updates)
        self.icon_widgets[refresh] = ("reload", "text", 16)
        refresh.grid(row=0, column=5, padx=(BUTTON_GAP, 2))
        refresh.bind("<Return>", lambda _: refresh.invoke())
        FullTextTooltip(refresh, self.relf_refresh_tooltip)
        ttk.Label(footer, text=f"v{__version__}", style="Footer.TLabel").grid(row=0, column=6)
        ttk.Sizegrip(footer).grid(row=0, column=7, padx=(4, 0), sticky="se")
        status_label = FittedLabel(footer, anchor="w", style="Footer.TLabel")
        status_label.grid(row=0, column=2, sticky="ew")
        self.status.trace_add("write", lambda *_: status_label.set_text(self.status.get()))

    def set_status(self, template, *, transient=False, **values):
        if self.status_clear_timer is not None:
            self.root.after_cancel(self.status_clear_timer)
            self.status_clear_timer = None
        self.status_message = message(template, **values)
        self.status.set(tr(self.status_message))
        if transient:
            self.status_clear_timer = self.root.after(STATUS_NOTICE_MS, self.clear_status)

    def clear_status(self):
        self.status_clear_timer = None
        self.set_status("")

    def run_relf_update_task(self, task, finish, *, on_progress=None):
        events = Queue()
        result = Future()

        def report(received, total):
            events.put((received, total))

        def work():
            try:
                value = task(report) if on_progress is not None else task()
            except JobCanceled:
                result.set_result((None, None))
            except ERRORS as exc:
                result.set_result((None, exc))
            else:
                result.set_result((value, None))

        def poll():
            done = result.done()
            while True:
                try:
                    received, total = events.get_nowait()
                except Empty:
                    break
                on_progress(received, total)
            if done:
                self.relf_update_timer = None
                finish(*result.result())
            else:
                self.relf_update_timer = self.root.after(50, poll)

        # Keep staged downloads available for cleanup after the window closes.
        Thread(target=work, daemon=on_progress is None and not self.busy).start()
        self.relf_update_timer = self.root.after(50, poll)
        return result

    def start_relf_update_checks(self):
        if relf_executable() is None:
            return
        feed = relf_update_feed()
        if feed is None:
            self.check_relf_updates_periodically()
            return
        self.relf_announcements.put(None)
        Thread(target=listen_for_relf_releases, args=(*feed, self.relf_announcements.put, self.relf_feed_stopped),
               daemon=True).start()
        self.relf_check_timer = self.root.after(500, self.poll_relf_announcements)

    def poll_relf_announcements(self):
        if not (self.busy or self.relf_checking or self.relf_dialog is not None):
            pending_version = self.relf_pending[0].version if self.relf_pending is not None else __version__
            check = False
            while True:
                try:
                    version = self.relf_announcements.get_nowait()
                except Empty:
                    break
                if version is None:
                    check = True
                elif is_newer_version(version, self.relf_announced_version or pending_version):
                    self.relf_announced_version = version
                    self.clear_relf_update()
                    check = True
            if check or monotonic() >= self.relf_next_check_at:
                self.check_relf_updates(manual=False)
        self.relf_check_timer = self.root.after(500, self.poll_relf_announcements)

    def check_relf_updates_periodically(self):
        if relf_executable() is None:
            return
        self.check_relf_updates(manual=False)
        delay = RELF_UPDATE_RETRY_MS if self.busy or self.relf_dialog is not None else RELF_UPDATE_CHECK_MS
        self.relf_check_timer = self.root.after(delay, self.check_relf_updates_periodically)

    def check_relf_updates(self, *, manual=True):
        if self.exiting or self.busy or self.relf_dialog is not None:
            return
        executable = relf_executable()
        if executable is None:
            if manual:
                self.set_status("Self-updates are available in the Windows Relf executable.")
            return
        if manual:
            self.relf_check_manual = True
        if not self.relf_checking:
            if manual:
                self.set_status("Checking for Relf updates…")
            self.relf_check_warning = ""
            self.relf_checking = True
            self.relf_refresh_active = True
            if self.relf_refresh_timer is None:
                self.advance_relf_refresh_icon()
            self.run_relf_update_task(check_for_update,
                                      lambda latest, error: self.finish_relf_check(executable, latest, error))
        self.controls()

    def relf_refresh_tooltip(self, _x, _y):
        return tr(RELF_UPDATE_RATE_LIMIT_NOTICE if self.relf_rate_limited else CHECK_RELF_UPDATES)

    def poll_relf_rate_limit(self):
        self.sync_relf_rate_limit()
        self.relf_rate_limit_timer = self.root.after(250, self.poll_relf_rate_limit)

    def sync_relf_rate_limit(self):
        limited = bool(github_wait_seconds())
        if limited:
            self.relf_rate_limit_without_reset = False
        limited = limited or self.relf_rate_limit_without_reset
        if limited != self.relf_rate_limited:
            self.relf_rate_limited = limited
            if not (self.relf_refresh_active or self.relf_refresh_frame):
                self.show_relf_refresh_frame()

    def show_relf_refresh_frame(self):
        if self.relf_rate_limited and not (self.relf_refresh_active or self.relf_refresh_frame):
            normal, disabled = self.relf_rate_limit_images
        else:
            normal, disabled = self.relf_refresh_frames[self.relf_refresh_frame]
        self.relf_refresh_button.configure(image=(normal, "disabled", disabled))

    def advance_relf_refresh_icon(self):
        self.relf_refresh_frame = (self.relf_refresh_frame + 1) % len(self.relf_refresh_frames)
        self.show_relf_refresh_frame()
        self.relf_refresh_timer = None
        if self.relf_refresh_active or self.relf_refresh_frame:
            self.relf_refresh_timer = self.root.after(35, self.advance_relf_refresh_icon)

    def finish_relf_refresh(self):
        self.relf_refresh_active = False
        if not self.relf_refresh_frame:
            if self.relf_refresh_timer is not None:
                self.root.after_cancel(self.relf_refresh_timer)
                self.relf_refresh_timer = None
            if self.relf_rate_limited:
                self.show_relf_refresh_frame()

    def finish_relf_checking(self, *, issue=None):
        self.finish_relf_refresh()
        self.relf_checking = self.relf_check_manual = False
        delay = RELF_UPDATE_RETRY_MS if self.relf_announced_version is not None else RELF_UPDATE_CHECK_MS
        self.relf_next_check_at = monotonic() + delay / 1000
        if self.relf_pending is not None:
            self.relf_update_button.grid()
        else:
            self.relf_update_button.grid_remove()
        self.controls()
        self.finish_close_confirmation(issue=issue)

    def finish_relf_check_with_dialog(self, *, detail="", ready=False, issue=None):
        if self.exit_confirmation is not None and not self.operation_in_progress():
            self.finish_relf_checking(issue=issue)
            if issue is None:
                return
        if self.root.tk.call("grab", "current", self.root):
            self.finish_relf_refresh()
            self.relf_update_timer = self.root.after(
                100, lambda: self.finish_relf_check_with_dialog(detail=detail, ready=ready, issue=issue))
            return
        self.relf_update_timer = None
        if not self.exiting and not self.busy:
            self.show_relf_check_result(detail=detail, ready=ready)
        self.finish_relf_checking()

    def open_relf_install_dialog(self):
        if self.busy or self.relf_dialog is not None or self.relf_pending is None:
            return
        if self.relf_checking:
            # Join the background check in case it replaces the ready update.
            self.check_relf_updates()
            return
        self.show_relf_check_result(ready=True)

    def relf_dialog_closed(self, event):
        if event.widget is self.relf_dialog:
            self.relf_dialog = None
            if self.relf_refresh_button.winfo_exists() and not (self.busy or self.relf_checking):
                self.relf_refresh_button.configure(state="normal")

    def clear_relf_update(self, *, hide_button=True):
        if self.relf_pending is not None:
            discard_update(self.relf_pending[1])
            self.relf_pending = None
        if hide_button:
            self.relf_update_button.grid_remove()

    def finish_relf_check(self, executable, latest, error):
        if self.exiting:
            self.finish_relf_checking()
            return
        self.relf_rate_limit_without_reset = isinstance(error, RelfUpdateRateLimited) and not error.reset_known
        self.sync_relf_rate_limit()
        announced = self.relf_announced_version
        if error is not None:
            warning = message("Could not check for Relf updates: {error}", error=error_detail(error))
            self.relf_check_warning = warning
            cached_update = self.relf_latest_update
            if (isinstance(error, RelfUpdateRateLimited) and cached_update is not None
                    and (announced is None or not is_newer_version(announced, cached_update.version))):
                self.stage_relf_release(executable, cached_update)
                return
            issue = warning if self.relf_check_manual else None
            if issue is not None and not self.busy:
                self.set_status(warning.template, **warning.params)
                return self.finish_relf_check_with_dialog(ready=self.relf_pending is not None, issue=issue)
            self.finish_relf_checking(issue=issue)
            return
        version, update = latest
        # GitHub can briefly return the previous release after a signed announcement.
        if announced is not None and (update is None or is_newer_version(announced, update.version)):
            if not self.busy:
                self.set_status("Checking for Relf updates…", transient=True)
            self.finish_relf_checking()
            return
        version = version or self.relf_latest_version
        if (version, update) != (self.relf_latest_version, self.relf_latest_update):
            self.relf_latest_version, self.relf_latest_update = version, update
            cached = {**asdict(update), "immutable": True} if update is not None else {"version": version}
            with suppress(OSError):
                write_preference(self.relf_release_file, json.dumps(cached))
        if update is not None:
            self.stage_relf_release(executable, update)
            return
        self.clear_relf_update()
        if self.relf_check_manual and not self.busy:
            self.set_status("Relf is up to date.")
            return self.finish_relf_check_with_dialog()
        self.finish_relf_checking()

    def stage_relf_release(self, executable, update):
        if self.relf_pending is not None:
            previous, stage = self.relf_pending
            if (previous.version == update.version and previous.size == update.size
                    and previous.checksum == update.checksum and (stage / EXE_NAME).is_file()):
                self.finish_relf_download(update, stage, None)
                return
        self.clear_relf_update(hide_button=not self.relf_check_manual)
        self.relf_staging = self.run_relf_update_task(
            lambda report: stage_update(executable, update, on_progress=report, cancel=self.relf_update_cancel),
            lambda stage, error: self.finish_relf_download(update, stage, error),
            on_progress=lambda received, total: self.show_relf_update_progress(update, received, total),
        )

    def show_relf_check_result(self, *, detail="", ready=False):
        warning = self.relf_check_warning
        version = self.relf_latest_version
        update = self.relf_latest_update
        if warning and version is None:
            heading, warning = warning, ""
        elif warning:
            heading = message("Last checked release: v{version}", version=version)
        elif update is not None:
            heading = message("Relf v{version} is available", version=version)
        else:
            heading = "Relf is up to date."
            if version is not None:
                detail = message("Last checked release: v{version}", version=version)
        notes = update.notes if update is not None else ""
        self.relf_refresh_button.configure(state="disabled")
        self.relf_dialog = RelfUpdateDialog(self.root, self.palette, self.install_relf_update, heading,
                                            detail=detail, warning=warning, notes=notes, ready=ready)
        self.relf_dialog.bind("<Destroy>", self.relf_dialog_closed, add="+")

    def show_relf_update_progress(self, update, received, total):
        if self.busy:
            return
        if received is None:
            self.set_status("{action}…", action=message("Verifying"))
        else:
            status = message("Downloading Relf v{version}…", version=update.version)
            if self.status_message != status:
                self.set_status(status.template, **status.params)
            self.download_progress.update_progress(received, total)

    def finish_relf_download(self, update, stage, error):
        self.relf_staging = None
        if stage is not None:
            self.relf_pending = (update, stage)
            self.relf_announced_version = None
        review = self.relf_check_manual and not (self.exiting or self.busy)
        detail = message("Could not update Relf: {error}", error=error_detail(error)) if error is not None else ""
        if not self.busy:
            self.download_progress.update_progress(None, None)
            if detail:
                self.set_status(detail.template, **detail.params)
            elif review:
                self.set_status("Relf update available")
            else:
                self.set_status("")
        if review:
            return self.finish_relf_check_with_dialog(detail=detail, ready=stage is not None, issue=detail or None)
        self.finish_relf_checking(issue=detail or None)

    def install_relf_update(self):
        if self.busy or self.relf_checking or self.relf_pending is None or self.relf_dialog is None:
            return
        if self.installing or self.editor is not None:
            detail = "Close the item editor and let any installs finish before updating Relf."
            self.relf_dialog.show_detail(detail, warning=self.relf_check_warning)
            self.set_status(detail)
            return
        update, stage = self.relf_pending
        executable = relf_executable()
        self.busy = True
        self.relf_dialog.destroy()
        self.controls()
        self.set_status("{action}…", action=message("Verifying"))
        self.run_relf_update_task(lambda: install_update(executable, update, stage), self.finish_relf_install)

    def finish_relf_install(self, helper, error):
        self.relf_update_timer = None
        self.busy = False
        if error is None:
            self.relf_pending = None  # The Windows helper now owns the staged update.
            self.relf_update_helper = helper
            self.finish_close_confirmation()
            self.exit_window()
        else:
            self.set_status("Could not update Relf: {error}", error=error_detail(error))
            if not (self.relf_pending[1] / EXE_NAME).is_file():
                self.clear_relf_update()
            self.controls()
            self.finish_close_confirmation(issue=self.status_message)

    def on_map(self, event):
        if event.widget is self.root and self.palette is not None:
            self.apply_titlebar()

    def apply_titlebar(self):
        if sys.platform == "win32":
            appearance = self.root.frame(), self.palette.is_dark
            if appearance != self.applied_titlebar:
                style_titlebar(self.root, self.palette.is_dark)
                self.applied_titlebar = appearance

    def on_destroy(self, event):
        if event.widget is not self.root:
            return
        if self.status_clear_timer is not None:
            self.root.after_cancel(self.status_clear_timer)
            self.status_clear_timer = None
        if self.theme_timer is not None:
            self.root.after_cancel(self.theme_timer)
            self.theme_timer = None
        if self.sidebar_hint_timer is not None:
            self.root.after_cancel(self.sidebar_hint_timer)
            self.sidebar_hint_timer = None
        if self.icon_timer is not None:
            self.root.after_cancel(self.icon_timer)
            self.icon_timer = None
        if self.publication_timer is not None:
            self.root.after_cancel(self.publication_timer)
            self.publication_timer = None
        if self.catalog_timer is not None:
            self.root.after_cancel(self.catalog_timer)
            self.catalog_timer = None
        if self.relf_update_timer is not None:
            self.root.after_cancel(self.relf_update_timer)
            self.relf_update_timer = None
        if self.relf_check_timer is not None:
            self.root.after_cancel(self.relf_check_timer)
            self.relf_check_timer = None
        if self.relf_refresh_timer is not None:
            self.root.after_cancel(self.relf_refresh_timer)
            self.relf_refresh_timer = None
        if self.relf_rate_limit_timer is not None:
            self.root.after_cancel(self.relf_rate_limit_timer)
            self.relf_rate_limit_timer = None
        self.relf_feed_stopped.set()
        self.relf_update_cancel.set()
        if self.relf_staging is not None:
            def discard_staged_result(result):
                stage, _ = result.result()
                if stage is not None:
                    discard_update(stage)

            self.relf_staging.add_done_callback(discard_staged_result)
        if self.relf_pending is not None:
            discard_update(self.relf_pending[1])
        if self.icon_thread is not None:
            self.icon_stopped.set()
            self.icon_tasks.put(None)

    def open_options(self):
        if self.options is None:
            self.options = OptionsWindow(self.root, self.mode, self.palette_name, self.change_mode, self.palette,
                                         language=self.language, on_language_change=self.change_language,
                                         destination=self.dest, destination_file=destination_preference_path(),
                                         app_folder=self.app_root, previous_versions=self.previous_versions,
                                         on_previous_versions_change=self.change_previous_versions)
            self.options.bind("<Destroy>", self.options_closed, add="+")
            show_window(self.options)
        else:
            self.options.deiconify()
            self.options.lift()
            self.options.mode_buttons[self.mode.get()].focus_set()

    def options_closed(self, event):
        if event.widget is self.options:
            self.options = None

    def change_previous_versions(self, count):
        self.previous_versions = count

    def change_language(self, code):
        set_language(code)
        self.language = code
        self.refresh_labels()
        self.refresh_categories()
        for key in self.jobs:
            self.paint(key)
        self.refresh_view(select_first=False)
        self.status.set(tr(self.status_message))
        if self.options is not None:
            self.options.apply_language(code)
        try:
            write_preference(self.language_file, code + "\n")
        except OSError as exc:
            self.set_status("Language changed for this session. Could not save preference: {error}", error=exc)

    def refresh_labels(self):
        for button in self.sidebar_labels:
            self.fit_sidebar_button(button)
        self.relf_update_button.configure(text=tr("Relf update available"))
        for widget, label in self.captions.items():
            widget.configure(text=tr(label))
        self.update_search_hint()
        self.sidebar_toggle.configure(text=tr("Expand sidebar" if self.sidebar_compact else "Collapse sidebar"))
        self.hide_sidebar_hint()
        for menu in (self.app_menu, self.category_menu, self.column_menu, self.more_menu):
            menu.refresh_labels()
        # ttk measures button widths in units of the styled font's zero digit.
        cancel_buttons = [(button, ALL_ACTIONS[action]) for action, button in self.bulk_buttons.items()]
        cancel_buttons.extend((self.app_menu.buttons[label], label) for label in ACTIONS.values())
        for button, label in cancel_buttons:
            font = tkfont.Font(root=self.root, font=self.style.lookup(button.cget("style"), "font"))
            width = max(font.measure(tr(label)), font.measure(tr("Cancel")))
            button.configure(width=ceil(width / font.measure("0")))
        self.refresh_headings()
        heading_font = tkfont.Font(root=self.root, font=self.style.lookup("Treeview.Heading", "font"))
        row_font = tkfont.Font(root=self.root, font=self.style.lookup("Treeview", "font"))
        self.checklist_status_width = max(row_font.measure(tr(s)) for s in
                                          ("Applied", "Not applied", "Partially applied", "Error")) + 36
        statuses = [tr(status) for status in (*RESULT_STATUSES, "Canceling…")]
        total = len(UPDATE_RETRY_DELAYS)
        statuses.append(tr("Retry {attempt}/{total}", attempt=total, total=total))
        statuses.extend(tr("{action}…", action=tr(action)) for action in (*WORKING.values(), "Downloading"))
        sort_icon_width = self.tree.heading_image_width(SORT_CHEVRON_DOWN)
        for name, width in COLUMN_WIDTHS.items():
            label_width = heading_font.measure(tr(name)) + 22
            if name in SORTABLE_COLUMNS:
                label_width += sort_icon_width
            if name == "Status":
                width = max(width, max(row_font.measure(text) for text in statuses) + CELL_TEXT_INSETS)
            self.column_widths[name] = max(width, label_width)
        self.fit_columns()

    def refresh_headings(self):
        sorted_column = self.visible_sort_column()
        chevron = SORT_CHEVRON_DOWN if self.sort_descending else SORT_CHEVRON_UP
        for name in COLUMN_WIDTHS:
            self.tree.set_caption(name, tr(name), image=chevron if name == sorted_column else "")

    def sort_by(self, column):
        self.sort_descending = column == self.visible_sort_column() and not self.sort_descending
        self.sort_column = column
        self.refresh_headings()
        self.refresh_view(select_first=False)

    def visible_sort_column(self):
        if self.view.get() == "checklist" and self.sort_column == "Category":
            return "Name"
        return self.sort_column

    def row_sort_key(self, key):
        name = self.name(key).casefold()
        if self.visible_sort_column() == "Category":
            return self.category(key).casefold(), name
        if self.sort_column == "Status":
            return self.displayed_status(key).casefold(), name
        return (name,)

    def change_mode(self):
        self.refresh_theme()
        try:
            write_appearance(self.appearance_file, self.mode.get(), self.palette_name.get())
        except OSError as exc:
            self.set_status("Theme applied for this session. Could not save preference: {error}", error=exc)

    def change_app_icons(self):
        visible = self.show_app_icons.get()
        self.apply_columns()
        for key in self.jobs:
            if visible:
                self.set_app_icon(key)
            else:
                self.tree.item(key, image="")
        self.refresh_checkbox_column()
        try:
            write_preference(self.app_icons_file, "show\n" if visible else "hide\n")
        except OSError as exc:
            self.set_status("Could not save preference: {error}", error=exc)

    def set_app_icon(self, key):
        if isinstance(self.jobs[key], (Checklist, ChecklistLoadError)):
            self.tree.item(key, image="")
            return  # Their first-column images come from the checklist tags.
        if key not in self.app_images:
            job = self.jobs[key]
            product = store_product_id(job)
            icon = None
            if product:
                path = self.appearance_file.parent / "store-icons" / f"{product}.png"
                try:
                    icon = tk.PhotoImage(master=self.root, file=path, format="png")
                except tk.TclError:
                    if product not in self.store_icon_queue:
                        self.store_icon_queue[product] = path
                        if len(self.store_icon_queue) == 1:
                            self.start_store_icon()
            self.app_images[key] = icon
            if icon is None and isinstance(job, (Recipe, LocalItem)):
                artwork = self.catalog / "icons" / (Path(key).stem + ".png")
                token = self.icon_requests[key] = Event()
                self.icon_tasks.put((key, token, job, self.dest, artwork))
                if self.icon_thread is None:
                    self.icon_thread = Thread(target=run_icon_loader,
                                              args=(self.icon_tasks, self.icon_results, self.icon_stopped),
                                              daemon=True, name="App icon loader")
                    self.icon_thread.start()
                if self.icon_timer is None:
                    self.icon_timer = self.root.after(30, self.finish_app_icons)
        self.tree.item(key, image=self.app_images[key] or self.app_column_icon)

    def finish_app_icons(self):
        self.icon_timer = None
        for _ in range(32):
            try:
                key, token, data = self.icon_results.get_nowait()
            except Empty:
                break
            if self.icon_requests.get(key) is not token:
                continue
            del self.icon_requests[key]
            if data is not None:
                try:
                    icon = tk.PhotoImage(master=self.root, data=data, format="png")
                    if (icon.width(), icon.height()) == (ICON_SIZE, ICON_SIZE):
                        self.app_images[key] = icon
                        if self.show_app_icons.get():
                            self.tree.item(key, image=icon)
                except tk.TclError:
                    pass
        if self.icon_requests:
            self.icon_timer = self.root.after(30, self.finish_app_icons)

    def invalidate_app_icon(self, key):
        if token := self.icon_requests.pop(key, None):
            token.set()
        self.app_images.pop(key, None)

    def start_store_icon(self):
        product = next(iter(self.store_icon_queue))
        results = Queue()
        Thread(target=fetch_store_logo, args=(product, results), daemon=True).start()
        self.root.after(100, self.finish_store_icon, product, results)

    def finish_store_icon(self, product, results):
        try:
            data = results.get_nowait()
        except Empty:
            self.root.after(100, self.finish_store_icon, product, results)
            return
        path = self.store_icon_queue.pop(product)
        if data:
            try:
                icon = tk.PhotoImage(master=self.root, data=data, format="png")
                for key, job in self.jobs.items():
                    if store_product_id(job) == product:
                        self.invalidate_app_icon(key)
                        self.app_images[key] = icon
                        if self.show_app_icons.get():
                            self.tree.item(key, image=icon)
                cache_store_logo(path, data)
            except (tk.TclError, OSError):
                pass
        if self.store_icon_queue:
            self.start_store_icon()

    def refresh_theme(self):
        if self.theme_timer is not None:
            self.root.after_cancel(self.theme_timer)
            self.theme_timer = None
        mode = self.mode.get()
        if mode == "System":
            mode = system_mode()
            self.theme_timer = self.root.after(1500, self.refresh_theme)
        palette = PALETTES[self.palette_name.get()][mode]
        if palette is self.palette:
            return
        self.palette = palette
        style_widgets(self.style, palette)
        self.sync_categories_button()
        self.tree.tag_configure("error", foreground=palette.error)
        self.app_column_icon = make_icon(self.root, "picture_frame", palette.muted)
        self.refresh_checkbox_column()
        if self.show_app_icons.get():
            for key, icon in self.app_images.items():
                if icon is None:
                    self.tree.item(key, image=self.app_column_icon)
        self.root.configure(bg=palette.canvas)
        self.panes.configure(background=palette.line)
        for name in self.category_images:
            self.set_category_icon(name)
        for widget in self.icon_widgets:
            self.refresh_icon(widget)
        for menu in (self.app_menu, self.category_menu, self.more_menu):
            menu.refresh_icons(palette)
        if self.root.winfo_ismapped():
            self.apply_titlebar()
        if self.options is not None:
            self.options.apply_theme(palette)
        if self.editor is not None:
            self.editor.apply_theme(palette)

    def set_category_icon(self, name):
        self.category_images[name] = make_icon(self.root, name, self.palette.text)
        self.category_list.tag_configure(name, image=self.category_images[name])

    def refresh_icon(self, widget):
        name, color, size = self.icon_widgets[widget]
        color = getattr(self.palette, color)
        if isinstance(widget, ttk.Button):
            disabled = self.style.lookup(widget.cget("style"), "foreground", ("disabled",))
            chevron = None
            if widget is self.categories_button and self.sidebar_compact:
                chevron = self.icon_widgets[self.categories_arrow][0]
            self.images[widget] = set_button_icon(widget, name, color, disabled, size, list_chevron=chevron)
            if widget is self.relf_refresh_button:
                self.relf_refresh_frames = [self.images[widget], *zip(
                    reload_spin_frames(widget, color, size), reload_spin_frames(widget, disabled, size))]
                self.relf_rate_limit_images = tuple(make_icon(widget, "reload-rate-limited", tint, size)
                                                    for tint in (color, disabled))
                self.show_relf_refresh_frame()
        else:
            icon = make_icon(self.root, name, color, size)
            widget.configure(image=icon)
            self.images[widget] = (icon,)

    def bind_context_menu(self, tree):
        for sequence in ("<<ContextMenu>>", "<Shift-F10>", "<App>" if sys.platform == "win32" else "<Menu>"):
            tree.bind(sequence, self.show_context_menu)

    def show_context_menu(self, event):
        tree = event.widget
        keyboard = event.type == tk.EventType.KeyPress
        if keyboard:
            selected = tree.selection()
            if not selected:
                return "break"
            key = selected[0]
            tree.see(key)
            bounds = tree.bbox(key)
            if not bounds:
                return "break"
            _, y, _, height = bounds
            screen_x = tree.winfo_rootx() + 8
            screen_y = tree.winfo_rooty() + y + height
        else:
            region = tree.identify_region(event.x, event.y)
            if region in ("heading", "separator"):
                if tree is self.tree and self.view.get() != "checklist":
                    self.column_menu.popup(event.x_root, event.y_root)
                return "break"
            key = tree.identify_row(event.y)
            if not key or region not in ("tree", "cell"):
                return "break"
            tree.selection_set(key)
            screen_x, screen_y = event.x_root, event.y_root

        tree.focus(key)
        tree.focus_set()
        if tree is self.category_list:
            self.category_menu_key = key
            self.category_menu.buttons[RENAME].state(["disabled" if self.busy else "!disabled"])
            menu = self.category_menu
        else:
            self.app_menu_key = key
            self.update_app_menu(key, check_running=True)
            menu = self.app_menu
        menu.popup(screen_x, screen_y, keyboard=keyboard)
        return "break"

    def update_app_menu(self, key, *, check_running=False):
        token = self.cancel_events.get(key)
        cancel_action = self.requested_action if token is not None and not token.is_set() else None
        job = self.jobs[key]
        can_start = not self.busy and isinstance(job, Recipe)
        disabled = updates_disabled(job)
        toggle = self.app_menu.buttons["Disable updates"]
        toggle.configure(text=tr("Enable updates" if disabled else "Disable updates"),
                         state="normal" if can_start else "disabled")
        self.app_menu.set_action_icon(toggle, "updates" if disabled else "pause_circle", self.palette)
        for action, label in ACTIONS.items():
            cancel = action == cancel_action
            button = self.app_menu.buttons[label]
            button.configure(text=tr("Cancel" if cancel else label),
                             state="normal" if cancel or (can_start and (action == "verify" or not disabled)) else "disabled")
            self.app_menu.set_action_icon(button, "cancel" if cancel else ACTION_ICONS[action], self.palette)
        can_open = not self.busy and isinstance(job, (Recipe, LocalItem))
        if check_running:
            self.app_menu_close_path = self.running_app_path(job) if can_open else None
        close = self.app_menu.buttons["Close"]
        install = self.app_menu.buttons["Install"]
        can_close = can_open and self.app_menu_close_path is not None
        close.configure(state="normal" if can_close else "disabled")
        if can_close:
            close.pack(fill="x", before=install)
        else:
            close.pack_forget()
        cancel_install = cancel_action == "install"
        can_install = can_open and not self.app_menu_close_path and key not in self.installing and self.can_install(job)
        install.configure(text=tr("Cancel" if cancel_install else "Install"),
                          state="normal" if cancel_install or can_install else "disabled")
        self.app_menu.set_action_icon(install, "cancel" if cancel_install else "download", self.palette)
        self.app_menu.buttons["Open app folder"].state(["!disabled" if can_open else "disabled"])
        self.app_menu.buttons[MOVE].state(["!disabled" if can_open else "disabled"])
        self.app_menu.buttons["Edit item"].state(["disabled" if self.busy else "!disabled"])
        self.app_menu.buttons[DELETE].state(["disabled" if self.busy else "!disabled"])
        self.app_menu.buttons[FOLDER].state(["!disabled" if can_open else "disabled"])

    def delete_selected_item(self, mode):
        key = self.app_menu_key
        if self.busy or key not in self.jobs:
            return
        path, job = Path(key), self.jobs[key]
        name = self.name(key)
        try:
            original = path.read_bytes()
            plan = deletion_plan(mode, path, job, self.dest, self.targets, app_folder=self.app_root)
            detail = [tr("All item files will be kept.")]
            paths = ()
            if mode == FOLDER:
                detail = [tr("These files and folders will be permanently deleted:")]
                if plan.folders:
                    detail.append(tr("Everything inside the listed folders will be lost."))
                paths = (*plan.folders, path, *plan.manifests)
            if not deletion_dialog(self.root, self.palette, mode, name, "\n".join(detail), paths):
                return
            try:
                delete_item(mode, path, job, original, plan, self.dest, self.targets, app_folder=self.app_root)
            finally:
                self.app_menu_key = None
                self.reload()
        except ERRORS as exc:
            error = error_detail(exc)
            self.set_status("{error}", error=error)
            deletion_dialog(self.root, self.palette, mode, name, tr(error), blocked=True)
            return
        self.set_status("Deleted {name}", name=name)

    def toggle_updates(self):
        key = self.app_menu_key
        job = self.jobs.get(key)
        if self.busy or not isinstance(job, Recipe):
            return
        path = Path(key)
        try:
            original = path.read_bytes()
            data = json.loads(original.decode("utf-8-sig"))
            if catalog_item(data, path=path) != job:
                raise ValueError("This recipe changed on disk. Cancel and reopen it to load the latest version.")
            if job.updates_disabled:
                data.pop("updates_disabled")
            else:
                data["updates_disabled"] = True
            save_recipe(self.catalog, data, path, original)
        except ERRORS as exc:
            self.set_status("{error}", error=error_detail(exc))
            return
        self.reload(keep_results=True)

    def category_choices(self):
        return sorted((view.removeprefix("category:") for view in self.category_groups
                       if view != "category:"), key=str.casefold)

    def edit_category(self, *, rename=False):
        if self.busy:
            return
        if rename:
            keys = self.category_groups.get(self.category_menu_key, ())
            if not keys:
                return
            subject = self.view_title(self.category_menu_key)
            choices = None
        else:
            key = self.app_menu_key
            if not isinstance(self.jobs.get(key), (Recipe, LocalItem)):
                return
            keys = [key]
            subject = self.name(key)
            choices = self.category_choices()
        source = self.jobs[keys[0]].category
        members = {Path(key): self.jobs[key].id for key in keys}

        def save(destination):
            change_category(self.catalog, members, source, destination, rename=rename)
            self.reload(keep_results=True)
            if rename:
                self.select_view("category:" + destination)

        CategoryDialog(self.root, self.palette, RENAME if rename else MOVE, subject, source, choices, save)

    def installer_path(self, job):
        if isinstance(job, LocalItem):
            path = job.path
        elif isinstance(job, Recipe):
            state = read_state(job.cache_root(self.dest), "current.json")
            if not state:
                return None
            path = Path(state.get("published", {}).get("path", ""))
            target = self.configured_target(job)
            if is_folder_target(target):
                if path.parent != target.parent:
                    return None
            elif target is not None and path != target_for_version(target, state["version"]):
                return None
            working = working_files_for(job, state)
            if working and working[0].lower().endswith(".exe"):
                if (not job.matches_fingerprint(state.get("recipe"))
                        or "files/" + working[0] not in state["published"].get("stats", {})):
                    return None
                path = path.parent / working[0]
        else:
            return None
        if path.is_absolute() and (path.suffix.lower() in INSTALLABLE_SUFFIXES
                                   or (isinstance(job, LocalItem) and path.is_dir())):
            return path
        return None

    def can_install(self, job):
        try:
            path = self.installer_path(job)
            if path and path.exists():
                return True
            if not isinstance(job, Recipe) or updates_disabled(job):
                return False
            mapped = self.configured_target(job)
            if mapped and not is_folder_target(mapped):
                return mapped.suffix.lower() in INSTALLABLE_SUFFIXES
            primary = job.primary(job.archive or job.asset_pattern)
            suffix = Path(primary).suffix.lower()
            # These sources can leave the extension unknown until the installer is resolved.
            unknown_suffix = (bool(job.winget and not primary)
                              or (primary == job.asset_pattern and any(c in (suffix or primary) for c in "*?[")))
            return bool(path or suffix in INSTALLABLE_SUFFIXES or unknown_suffix)
        except ERRORS:
            return False

    def has_working_files(self, job):
        return isinstance(job, Recipe) and working_files_for(job, read_state(job.cache_root(self.dest), "current.json"))

    def running_app_path(self, job):
        try:
            path = job.running_exe
            if path is None and self.has_working_files(job):
                path = self.installer_path(job)
            if path is None:
                with suppress(*ERRORS):
                    path = installed_launcher(job.name or job.id, job.id_keys())
            if path is None and isinstance(job, Recipe):
                path = self.configured_target(job)
                if is_folder_target(path):
                    path = None
            if path is None:
                path = self.installer_path(job)
            if path and path.suffix.lower() == ".exe":
                path = path.resolve()
                if app_is_running(path):
                    return path
        except ERRORS:
            pass  # A process lookup failure leaves the regular Install action available.
        return None

    def install_item(self):
        key = self.app_menu_key
        if self.busy:
            if key == self.install_key:
                self.cancel(key)
            return
        if key not in self.jobs or key in self.installing:
            return
        if self.running_app_path(self.jobs[key]) is not None:
            self.set_status("{name} is still running. Exit it and try Install again.", name=self.name(key))
            return
        self.open_installer(key, fetch_missing=True)

    def close_item(self):
        key, path = self.app_menu_key, self.app_menu_close_path
        if key in self.jobs and path is not None:
            self.close_apps({path: [key]})

    def close_apps(self, apps=None):
        batch = apps is None
        if self.exiting or self.busy or (batch and self.installing):
            return
        events = Queue()

        def ask(event, value):
            decision = Future()
            events.put((event, value, decision))
            return decision.result()

        def close_app(item, force=False):
            path, keys = item
            deferred = {}
            if self.exiting:
                return False, None, deferred
            try:
                if not force:
                    for key in keys:
                        job = self.jobs[key]
                        if isinstance(job, Recipe) and (result := defer_app_install(job.cache_root(self.dest))):
                            deferred[key] = result
                closed = close_running_app(path, force=force)
            except ERRORS as exc:
                return False, error_detail(exc), deferred
            return closed, None, deferred

        def work():
            try:
                targets = apps
                if batch:
                    targets = {}
                    for key, job in self.jobs.items():
                        if isinstance(job, (Recipe, LocalItem)) and (path := self.running_app_path(job)):
                            targets.setdefault(path, []).append(key)
                    if not targets:
                        events.put(("status", message("No apps in the app list are running.")))
                        return
                    if not ask("confirm", targets):
                        events.put(("status", message("Canceled")))
                        return
                items = tuple(targets.items())
                outcomes = []
                with ThreadPoolExecutor(max_workers=min(len(items), MAX_PARALLEL_ITEMS)) as pool:
                    normal = list(pool.map(close_app, items))
                for item, (closed, error, deferred) in zip(items, normal):
                    path, keys = item
                    if batch and not closed and error is None:
                        with suppress(*ERRORS):
                            closed = not app_is_running(path)
                    if not closed and error is None and ask("force", keys):
                        closed, error, _ = close_app(item, force=True)
                    outcomes.append((path, keys, closed, error, deferred))
                events.put(("finished", outcomes))
            except ERRORS as exc:
                events.put(("failed", error_detail(exc)))

        def poll(pending=None):
            try:
                event, value, *args = events.get_nowait() if pending is None else pending
            except Empty:
                self.root.after(50, poll)
                return
            if event in ("confirm", "force"):
                if self.exit_confirmation is not None:
                    self.root.after(50, poll, (event, value, *args))
                    return
                (decision,) = args
                confirmed = False
                try:
                    if self.exiting:
                        return
                    if event == "confirm":
                        names = sorted((app_name(keys) for keys in value.values()), key=str.casefold)
                        confirmed = confirmation_dialog(self.root, self.palette, tr("Close these running apps?"),
                                                        title=CLOSE_RUNNING_APPS, names=names)
                        if confirmed:
                            self.set_status("Closing running apps…")
                    else:
                        confirmed = confirm_force_close(self.root, self.palette, app_name(value))
                finally:
                    decision.set_result(confirmed)
                    self.root.after(50, poll)
                return
            self.busy = False
            if event == "finished":
                needs_attention = finished(value)
            else:
                self.set_status("{status}", status=value)
                needs_attention = event == "failed"
            self.controls()
            self.finish_close_confirmation(issue=self.status_message if needs_attention else None)

        def app_name(keys):
            return " / ".join(dict.fromkeys(self.name(key) for key in keys))

        def finished(outcomes):
            remaining = []
            refresh = False
            for path, keys, closed, error, deferred in outcomes:
                for key, result in deferred.items():
                    self.results[key] = result
                    self.version_stamps[key] = version_stamp(self.jobs[key], self.dest)
                    self.paint(key)
                    refresh = True
                if self.app_menu_key in keys:
                    self.app_menu_close_path = None if closed else path
                if not closed:
                    remaining.append(app_name(keys))
            if refresh:
                self.refresh_view(select_first=False)
            if batch:
                total = len(outcomes)
                summary = message("Closed {closed} of {total} apps.", closed=total - len(remaining), total=total)
                if remaining:
                    detail = message("Still running ({names}).", names=", ".join(remaining))
                    self.set_status("{summary}  ·  {detail}", summary=summary, detail=detail)
                else:
                    self.set_status("{summary}", summary=summary)
            else:
                _, keys, closed, error, _ = outcomes[0]
                name = app_name(keys)
                if closed:
                    self.set_status("Closed {name}.", name=name)
                else:
                    self.set_status("{error}", error=error or message("{name} is still running.", name=name))
            return bool(remaining)

        self.busy = True
        self.download_progress.update_progress(None, None)
        self.controls()
        if batch:
            self.set_status("{action}…", action=message("Checking"))
        else:
            self.set_status("Closing {name}.", name=app_name(next(iter(apps.values()))))
        Thread(target=work).start()
        self.root.after(50, poll)

    def open_installer(self, key, *, fetch_missing=False):
        if self.exiting:
            return
        job = self.jobs[key]
        result = self.results[key]
        try:
            if (fetch_missing and result.status == "Pending" and (result.locked_path or result.app_update)
                    and not updates_disabled(job)):
                self.start("resume", key=key, install=True)
                return
            path = self.installer_path(job)
            if path and (path.is_dir() or (path.is_file() and path.suffix.lower() in PORTABLE_ARCHIVES)):
                self.install_portable_app(key, path)
                return
            if path and path.is_file():
                if key in self.installing:
                    return
                if job.companions.after_install:
                    settings = isinstance(job, Recipe) and job.has_portable_settings()
                    if job.companions.script or settings:
                        finished = Queue()

                        def install():
                            try:
                                install_and_restore(path, job, Path(key), self.dest, settings)
                            except Exception as exc:
                                finished.put(error_detail(exc))
                            else:
                                finished.put(None)

                        self.installing.add(key)
                        Thread(target=install).start()
                        self.root.after(150, self.finish_install, key, finished)
                        self.set_status("Started {name}", name=path.name, transient=True)
                        return
                os.startfile(path, cwd=path.parent)
                self.set_status("Started {name}", name=path.name, transient=True)
                return
            elif fetch_missing and isinstance(job, Recipe) and not updates_disabled(job):
                self.start("fetch", key=key, install=True)
                return
            elif path:
                self.set_status("Missing file: {path}", path=path)
            else:
                self.set_status("This item has no Windows installer to run.")
        except ERRORS as exc:
            self.set_status("{error}", error=error_detail(exc))
        return False

    def choose_portable_launcher(self, choices):
        dialog = tk.Toplevel(self.root)
        stage_window(dialog)
        dialog.title(tr("Choose an executable"))
        dialog.transient(self.root)
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill="both", expand=True)
        prompt = ("Choose an executable from the package." if any(is_installer(Path(name)) for name in choices)
                  else "Choose the executable for the Start menu shortcut.")
        ttk.Label(frame, text=tr(prompt)).pack(anchor="w")
        choice = combobox(frame, values=choices, state="readonly", width=50)
        choice.pack(fill="x", pady=8)
        buttons = ttk.Frame(frame)
        buttons.pack(anchor="e")
        selected = None

        def confirm():
            nonlocal selected
            if choice.get() in choices:
                selected = choice.get()
                dialog.destroy()

        cancel = ttk.Button(buttons, text=tr("Cancel"), compound="left", command=dialog.destroy)
        cancel.pack(side="left", padx=(0, BUTTON_GAP))
        install = ttk.Button(buttons, text=tr("Install"), compound="left", command=confirm,
                             style="Primary.TButton", state="disabled")
        install.pack(side="left")
        dialog.action_images = (set_button_icon(cancel, "cancel", self.palette.text, self.palette.muted),
                                set_button_icon(install, "download", self.palette.on_accent, self.palette.muted))
        choice.bind("<<ComboboxSelected>>", lambda _: install.state(["!disabled"]))
        dialog.bind("<Escape>", lambda _: dialog.destroy())
        dialog.bind("<Return>", lambda _: confirm())
        initial_geometry(dialog, 0, 0, parent=self.root)
        map_staged_window(dialog)
        style_titlebar(dialog, self.palette.is_dark)
        make_modal(dialog)
        choice.focus_set()
        show_window(dialog)
        self.root.wait_window(dialog)
        return selected

    def answer_launcher_prompt(self, choices, response):
        if self.exit_confirmation is not None:
            self.root.after(50, self.answer_launcher_prompt, choices, response)
            return
        selected = None
        try:
            if not self.exiting:
                selected = self.choose_portable_launcher(choices)
        finally:
            response.put(selected)

    def install_portable_app(self, key, path):
        job, name = self.jobs[key], self.name(key)
        events, response = Queue(), Queue()

        def choose(choices):
            events.put((choices, None, None))
            return response.get()

        def run_installer(installer):
            restore = job.companions.after_install
            settings = restore and isinstance(job, Recipe) and job.has_portable_settings()
            return install_and_restore(installer, job, Path(key), self.dest, settings,
                                       restore_companions=restore, app_folder=path.parent)

        def install():
            try:
                installed = install_portable_item(job, path, self.dest, choose, run_installer=run_installer)
            except Exception as exc:
                events.put((None, None, error_detail(exc)))
            else:
                events.put((None, installed, None))

        def poll():
            try:
                choices, installed, error = events.get_nowait()
            except Empty:
                self.root.after(50, poll)
                return
            if choices:
                try:
                    self.answer_launcher_prompt(choices, response)
                finally:
                    self.root.after(50, poll)
                return
            self.busy = False
            self.controls()
            if error is not None:
                self.set_status("Could not finish: {error}", error=error)
            elif installed is not None:
                self.set_status("Installed {name}.", name=name)
            else:
                self.set_status("Canceled")
            self.finish_close_confirmation(issue=self.status_message if error is not None else None)

        self.busy = True
        self.controls()
        self.set_status("Installing {name}…", name=name)
        Thread(target=install).start()
        self.root.after(50, poll)

    def finish_install(self, key, finished):
        try:
            error = finished.get_nowait()
        except Empty:
            self.root.after(150, self.finish_install, key, finished)
            return
        self.installing.discard(key)
        if error is not None:
            self.set_status("Could not finish: {error}", error=error)
        else:
            self.set_status("{label} finished  ·  {finished} of {total} processed",
                            label=message("Install"), finished=1, total=1)
        self.controls()
        self.finish_close_confirmation(issue=self.status_message if error is not None else None)

    def configured_target(self, job):
        return target_for_job(job, load_targets(self.targets, self.dest), self.dest, self.app_root, self.targets)

    def app_folder(self, job):
        with suppress(*ERRORS):
            if not self.has_working_files(job) and installed_launcher(job.name or job.id, job.id_keys()):
                return portable_folder(job.name or job.id, job.id)
        if isinstance(job, LocalItem):
            return job.path if job.path.is_dir() else job.path.parent
        mapped = self.configured_target(job)
        if mapped:
            return mapped.parent
        state = read_state(job.cache_root(self.dest), "current.json") or {}
        target = state.get("published", {}).get("path")
        return Path(target).parent if target else None

    def open_app_folder(self):
        job = self.jobs.get(self.app_menu_key)
        if not isinstance(job, (LocalItem, Recipe)):
            return
        try:
            folder = self.app_folder(job)
            if not folder or not folder.is_dir():
                self.set_status("Use Get updates to publish the app first.")
                return
            # Explorer can reuse a window without selecting the folder's tab.
            os.startfile(folder, "opennewwindow")
        except ERRORS as exc:
            self.set_status("{error}", error=error_detail(exc))

    def item_command(self, action):
        key = self.app_menu_key
        if key not in self.jobs:
            return
        if key in self.cancel_events and action == self.requested_action:
            self.cancel(key)
        else:
            self.start(action, key=key)

    def edit_selected(self):
        selected = self.tree.selection()
        if selected:
            self.open_editor(Path(selected[0]))

    def open_editor(self, path=None):
        if self.busy:
            return
        if self.editor is not None:
            self.editor.lift()
            return
        try:
            on_action = None
            item_name = None
            if path is not None:
                # The editor reads the recipe from disk. Use the same catalog for its actions.
                self.reload(keep_results=True)
                key = str(path)
                if key not in self.jobs:
                    self.set_status("Item is no longer in the app list: {filename}", filename=path.name)
                    return
                item_name = self.name(key)
                if isinstance(self.jobs[key], Recipe):
                    on_action = lambda action: self.start(action, key=key)
            if isinstance(self.jobs.get(str(path)), Checklist):
                self.editor = ChecklistWindow(self.root, self.catalog, path, self.palette, self.recipe_saved,
                                              self.checklist_history, self.checklist_result_changed, self.close,
                                              self.finish_close_confirmation)
            else:
                self.editor = RecipeEditor(self.root, self.catalog, path, self.palette, self.recipe_saved,
                                           on_action=on_action, categories=self.category_choices(),
                                           get_app_folder=lambda: self.app_folder(self.jobs[str(path)]),
                                           item_name=item_name)
            self.editor.bind("<Destroy>", self.editor_closed, add="+")
            if path is not None:
                self.update_app_info(str(path))
            show_window(self.editor)
        except ERRORS as exc:
            self.set_status("Could not open recipe: {error}", error=error_detail(exc))

    def editor_closed(self, event):
        if event.widget is self.editor:
            self.editor = None

    def checklist_result_changed(self, path):
        key = str(path)
        self.results[key] = Result(self.checklist_history.summary(self.jobs[key]))
        self.paint(key)
        self.refresh_view(select_first=False)

    def recipe_saved(self, path):
        self.reload(saved=str(path), keep_results=True)
        item = self.jobs.get(str(path))
        if isinstance(item, Recipe) and item.apply_custom_settings:
            try:
                applied = apply_published_settings(item, self.dest)
            except ERRORS as exc:
                self.set_status("Item saved. Could not apply custom settings: {error}", error=error_detail(exc))
                return
            self.set_status("Custom settings applied." if applied else "Custom settings will apply on Get updates.")
            return
        self.set_status("Saved {filename}", filename=path.name)

    def recipe_files(self):
        return {path: file_stamp(path) for path in self.catalog.glob("*.json")}

    def poll_catalog(self):
        self.catalog_timer = self.root.after(CATALOG_POLL_MS, self.poll_catalog)
        if self.exiting or self.editor is not None or self.operation_in_progress():
            return
        if self.recipe_files() != self.recipe_stamps:
            self.reload(keep_results=True)
        else:
            self.refresh_list(self.jobs, keep_results=True)

    def reload(self, saved=None, *, keep_results=False):
        if self.busy:
            return
        self.recipe_stamps = self.recipe_files()
        jobs = {str(path): job for path, job in read_jobs(sorted(self.recipe_stamps))}
        self.refresh_list(jobs, saved, keep_results=keep_results)

    def refresh_list(self, jobs, saved=None, *, keep_results):
        versions = {key: version_stamp(job, self.dest) for key, job in jobs.items() if isinstance(job, Recipe)}
        if keep_results and saved is None and jobs == self.jobs and versions == self.version_stamps:
            return
        changed = {key for key, value in versions.items() if self.version_stamps.get(key) != value}
        self.version_stamps = versions
        previous = self.tree.selection()
        old_jobs, old_results = self.jobs, self.results
        removed = old_jobs.keys() - jobs.keys()
        if removed:
            self.tree.delete(*removed)
        for key in removed:
            self.invalidate_app_icon(key)
        self.jobs = jobs
        self.checked_items.intersection_update(key for key, job in jobs.items() if isinstance(job, Checklist))
        self.results = {}
        for key, job in self.jobs.items():
            previous_job = old_jobs.get(key)
            if (keep_results and key not in changed and (previous_job == job or (
                    isinstance(previous_job, Recipe) and isinstance(job, Recipe)
                    and previous_job.previous_ids == job.previous_ids
                    and previous_job.fingerprint() == job.fingerprint()
                    and previous_job.release_channel == job.release_channel
                    and previous_job.apply_custom_settings == job.apply_custom_settings
                    and previous_job.settings_files == job.settings_files))):
                self.results[key] = old_results[key]
            else:
                self.results[key] = initial_result(job, self.dest, self.checklist_history)
        for key, job in self.jobs.items():
            if key not in old_jobs:
                self.tree.insert("", "end", iid=key)
            if not keep_results or key in changed or old_jobs.get(key) != job:
                self.invalidate_app_icon(key)
            if old_jobs.get(key) != job or old_results.get(key) != self.results[key]:
                self.paint(key)
            if self.show_app_icons.get() and key not in self.app_images:
                self.set_app_icon(key)
        self.refresh_categories(force=not keep_results)
        view = self.view.get()
        if ((view == "checklist" and not any(isinstance(job, (Checklist, ChecklistLoadError)) for job in jobs.values()))
                or (view == "local" and not any(isinstance(job, LocalItem) for job in jobs.values()))
                or (view == "disabled" and not any(updates_disabled(job) for job in jobs.values()))):
            self.view.set("all")
        self.refresh_view(preferred=saved or next(iter(previous), None))
        if not keep_results or not old_jobs or not jobs:
            self.set_status("Ready" if jobs else "No items yet")
        self.schedule_pending_updates()

    def schedule_pending_updates(self):
        if not self.exiting and self.publication_timer is None and any(
                (result.locked_path or result.app_update) and result.status == "Pending" and not result.manual_install
                and not updates_disabled(self.jobs[key])
                for key, result in self.results.items()):
            self.publication_timer = self.root.after(PUBLICATION_RETRY_MS, self.check_pending_updates)

    def check_pending_updates(self):
        self.publication_timer = None
        if self.exiting:
            return
        if self.busy or self.installing:
            self.schedule_pending_updates()
            return
        waiting = {key: result for key, result in self.results.items()
                   if (result.locked_path or result.app_update) and result.status == "Pending" and not result.manual_install
                   and not updates_disabled(self.jobs[key])}
        if not waiting:
            return
        ready = Queue()

        def check():
            statuses = {}
            unlocked = []
            for key, result in waiting.items():
                try:
                    closing = result.running_executable_blocks_publication()
                    if not closing and (result.locked_path is None or not file_in_use(result.locked_path)):
                        unlocked.append(key)
                    elif closing != result.waiting_for_close:
                        statuses[key] = closing
                except OSError:
                    continue
            ready.put((unlocked, statuses))

        def finish():
            if ready.empty():
                self.publication_timer = self.root.after(50, finish)
                return
            self.publication_timer = None
            unlocked, statuses = ready.get_nowait()
            for key, closing in statuses.items():
                if self.results.get(key) is waiting[key]:
                    waiting[key].waiting_for_close = closing
                    self.paint(key)
            keys = [key for key in unlocked if self.results.get(key) is waiting[key]]
            if keys and not self.installing:
                self.start("resume", keys=keys)
            self.schedule_pending_updates()

        Thread(target=check, daemon=True).start()
        self.publication_timer = self.root.after(50, finish)

    def refresh_view(self, *_trace, preferred=None, select_first=True):
        view = self.view.get()
        self.page_title.set(self.view_title(view))
        checklists = {key for key, job in self.jobs.items() if isinstance(job, (Checklist, ChecklistLoadError))}
        groups = {"checklist": checklists,
                  "all": tuple(key for key, job in self.jobs.items() if isinstance(job, Recipe)),
                  "local": tuple(key for key, job in self.jobs.items() if isinstance(job, LocalItem)),
                  "disabled": {key for key, job in self.jobs.items() if updates_disabled(job)},
                  "progress": self.active_items.keys() | self.github_paused | {
                      key for key, result in self.results.items()
                      if result.status == "Pending" or self.is_queued_update(key)}}
        for group, statuses in (("updates", {"Update available", "Pending"}),
                                ("attention", {"Repair needed", "Source error", "Error", "Pending"})):
            groups[group] = tuple(key for key in self.jobs if key not in checklists and self.results[key].status in statuses
                                  and (group != "updates" or key not in groups["disabled"]))
        for group, keys in groups.items():
            self.view_counts[group].set(str(len(keys)))
            if group == "all" or keys:
                self.nav_buttons[group].grid()
            else:
                self.nav_buttons[group].grid_remove()

        members = groups[view] if view in VIEWS else self.category_groups[view]
        visible = members
        query = self.search.get().strip().casefold()
        if query:
            visible = tuple(key for key in visible if self.matches_search(key, query))
        visible = tuple(sorted(visible, key=self.row_sort_key, reverse=self.sort_descending))

        previous_rows = self.tree.get_children()
        selected = self.tree.selection()
        key = preferred or next(iter(selected), None)
        if key not in visible:
            key = visible[0] if visible and (select_first or selected or not previous_rows) else None
        if selected and selected != (key,):
            self.tree.selection_remove(*selected)
        if visible != previous_rows:
            self.tree.set_children("", *visible)
        self.fit_table_rows()
        if key and self.tree.selection() != (key,):
            self.tree.selection_set(key)
            self.tree.focus(key)
            self.tree.see(key)
        elif not key and self.tree.focus() not in visible:
            self.tree.focus("")

        total = len(members)
        count = total if len(visible) == total else tr("{shown} of {total}", shown=len(visible), total=total)
        self.count.configure(text=tr("{count} item" if total == 1 else "{count} items", count=count))
        if visible:
            self.empty_panel.place_forget()
        else:
            if query and (members or view == "all"):
                title, detail = "No matching items", "Try a different name, category, or item ID."
            elif view == "checklist":
                title, detail = "No checklists yet", ""
            elif view == "local":
                title, detail = "No local-only items", ""
            elif view == "disabled":
                title, detail = "No apps with updates disabled", ""
            elif view == "all":
                title, detail = "No tracked items yet", ""
            elif view == "updates":
                title, detail = "No updates listed", ""
            elif view == "progress":
                title, detail = "No operations in progress", "Items being checked, updated, or verified appear here."
            else:
                title, detail = "No issues reported", "Items with source, file, or publication problems appear here."
            self.empty_title.set(tr(title))
            self.empty_detail.set(tr(detail))
            if query and (members or view == "all"):
                self.reset_search_button.pack(pady=(10, 0))
            else:
                self.reset_search_button.pack_forget()
            self.empty_panel.place(relx=0.5, rely=0.5, relwidth=1, anchor="center")
        self.controls()

    def matches_search(self, key, query):
        job = self.jobs[key]
        fields = [self.name(key)]
        if not isinstance(job, Result):
            fields.extend([job.id, self.category(key)])
            if isinstance(job, Recipe):
                fields.extend(job.previous_ids)
                result = self.results[key]
                fields.extend(version for version in (result.local, result.available) if version != "-")
        return any(query in value.casefold() for value in fields)

    def name(self, key):
        job = self.jobs[key]
        if isinstance(job, Result):
            return Path(key).name
        return job.name or job.id

    def category(self, key):
        job = self.jobs[key]
        if isinstance(job, Result):
            return "—"
        return job.category or tr("Checklist" if isinstance(job, Checklist) else "Uncategorized")

    def displayed_status(self, key):
        if key in self.github_paused:
            return tr("Canceling…" if self.cancel_events[key].is_set() else GITHUB_PAUSED)
        if key in self.active_items:
            if self.cancel_events[key].is_set():
                return tr("Canceling…")
            if key in self.retry_counts:
                return tr("Retry {attempt}/{total}", attempt=self.retry_counts[key], total=len(UPDATE_RETRY_DELAYS))
            action = "Downloading" if key in self.transfers else WORKING[self.active_items[key][0]]
            return tr("{action}…", action=tr(action))
        status = self.results[key].status
        if updates_disabled(self.jobs[key]) and status in ("Unknown", "Update available", "Latest"):
            return tr("Disabled")
        if self.is_queued_update(key):
            return tr("Pending")
        return tr(self.results[key].display_status)

    def is_queued_update(self, key):
        return (self.results[key].status == "Unknown" and key in self.cancel_events
                and self.requested_action in ("fetch", "install"))

    def shows_error(self, key):
        return (key not in self.active_items and key not in self.github_paused
                and self.results[key].status in ("Error", "Source error"))

    def refresh_row_tags(self, key):
        tags = []
        if self.shows_error(key):
            tags.append("error")
        if isinstance(self.jobs[key], Checklist):
            tags.append("checked" if key in self.checked_items else "unchecked")
        elif isinstance(self.jobs[key], ChecklistLoadError):
            tags.append("invalid_checklist")
        self.tree.item(key, tags=tags)

    def paint(self, key):
        job, result = self.jobs[key], self.results[key]
        source = "—"
        if isinstance(job, Checklist):
            source = tr("Local setup")
        elif isinstance(job, LocalItem):
            source = tr("Local only")
        elif isinstance(job, Recipe):
            source = "github.com" if job.github else "WinGet" if job.winget else urlsplit(job.page or job.download).hostname
        local = "—" if result.local == "-" else display_app_version(result.local)
        available = "—" if result.available == "-" else display_app_version(result.available)
        values = (self.name(key), self.category(key), local, available, self.displayed_status(key), source)
        self.refresh_row_tags(key)
        self.tree.set_values(key, values)
        self.update_app_info(key)

    def update_app_info(self, key):
        if self.editor is None or isinstance(self.editor, ChecklistWindow) or self.editor.path != Path(key):
            return
        job, result = self.jobs[key], self.results[key]
        lines = [tr("Status: {value}", value=self.displayed_status(key))]
        if not isinstance(job, Result):
            lines = [tr("Category: {value}", value=self.category(key)), tr("Item ID: {value}", value=job.id), *lines]
        if isinstance(job, Recipe):
            if job.description:
                lines = [job.description, "", *lines]
            lines += [tr("Local version: {value}", value=display_app_version(result.local)),
                      tr("Available version: {value}", value=display_app_version(result.available)),
                      tr("Source: {value}", value=job.page or job.github or job.winget or job.download)]
            try:
                lines.append(tr("Cache: {value}", value=job.cache_root(self.dest)))
            except ERRORS as exc:
                if str(exc) != result.detail:
                    lines.append(tr("Cache: {value}", value=tr(error_detail(exc))))
        self.editor.set_app_info(self.name(key), "\n".join(lines), tr(result.detail), error=self.shows_error(key))

    def working_status(self):
        key = next(iter(self.transfers), None) or next(iter(self.active_items), None)
        self.download_progress.update_progress(*self.transfers.get(key, (None, None)))
        if isinstance(self.editor, RecipeEditor):
            self.editor.download_progress.update_progress(*self.transfers.get(str(self.editor.path), (None, None)))
        if key is None:
            if self.github_paused:
                self.set_status(GITHUB_PAUSED if any(not self.cancel_events[key].is_set() for key in self.github_paused)
                                else "Canceling…")
            return
        if self.cancel_events[key].is_set():
            self.set_status("Canceling…")
            return
        action, index = self.active_items[key]
        name = self.name(key)
        if key in self.transfers:
            if self.unresolved_checks:
                self.set_status("{action} {name}  ·  #{index}", action=message("Downloading"),
                                name=name, index=index)
            else:
                remaining = sum(not self.cancel_events[key].is_set() for key in self.pending_downloads)
                total = self.download_index + remaining
                template = ("Downloading {name}  ·  {index} of {total} download" if total == 1 else
                            "Downloading {name}  ·  {index} of {total} downloads")
                self.set_status(template, name=name, index=index, total=total)
        elif action == "fetch":
            self.set_status("Updating {name}…", name=name)
        else:
            self.set_status("{action} {name}  ·  {index} of {total}", action=message(WORKING[action]),
                            name=name, index=index, total=self.total)

    def controls(self, event=None):
        self.refresh_checkbox_column()
        cancel_state = "normal" if any(not token.is_set() for token in self.cancel_events.values()) else "disabled"
        for action, button in self.bulk_buttons.items():
            active = action == self.bulk_action
            icon = "cancel" if active else BULK_ICONS[action]
            if action == "verify":
                self.more_menu.set_action_icon(button, icon, self.palette)
            else:
                current, color, size = self.icon_widgets[button]
                if current != icon:
                    self.icon_widgets[button] = (icon, color, size)
                    self.refresh_icon(button)
            if action in APPLY_ACTIONS:
                eligible = self.checked_items if action == "apply_selected" else any(
                    isinstance(job, Checklist) for job in self.jobs.values())
            elif action == "fetch_selected":
                eligible = self.selected_update_key() is not None
            else:
                eligible = any(eligible_for_action(action, job) for job in self.jobs.values())
            state = "normal" if eligible and not self.busy else "disabled"
            button.configure(state=cancel_state if active else state,
                             text=tr("Cancel" if active else ALL_ACTIONS[action]))
        selected_state = "disabled" if self.busy or not self.tree.selection() else "normal"
        idle_state = "disabled" if self.busy else "normal"
        self.more_menu.buttons["Reload"].configure(state=idle_state)
        self.more_menu.buttons[CLOSE_RUNNING_APPS].configure(state="disabled" if self.installing else idle_state)
        self.more_menu.buttons[CHECK_RELF_UPDATES].configure(state=idle_state)
        update_state = "disabled" if self.relf_checking else idle_state
        self.relf_refresh_button.configure(state="disabled" if self.relf_dialog is not None else update_state)
        self.relf_update_button.configure(state="disabled" if self.relf_check_manual else idle_state)
        self.more_button.configure(state="normal" if self.bulk_action == "verify" else idle_state)
        self.more_menu.sync_arrow()
        self.add_button.configure(state=idle_state)
        self.edit_button.configure(state=selected_state)
        if self.app_menu_key in self.jobs:
            self.update_app_menu(self.app_menu_key)
        if self.editor is not None:
            self.editor.set_busy(self.busy)

    def selected_update_key(self):
        key = next(iter(self.tree.selection()), None)
        job = self.jobs.get(key)
        if isinstance(job, Recipe) and eligible_for_action("fetch", job):
            return key
        return None

    def bulk_command(self, action):
        if action == self.bulk_action:
            self.cancel()
        elif action == "fetch_selected":
            if (key := self.selected_update_key()) is not None:
                self.start("fetch", key=key, bulk_action=action)
        else:
            self.start(action)

    def cancel(self, key=None):
        if not self.busy:
            return
        if key is None:
            for token in self.cancel_events.values():
                token.set()
        elif key in self.cancel_events:
            self.cancel_events[key].set()
        for active_key in (*self.active_items, *self.github_paused):
            if self.cancel_events[active_key].is_set():
                self.paint(active_key)
        if self.active_items or self.github_paused:
            self.working_status()
        elif key is None:
            self.set_status("Canceling…")
        self.controls()

    def start(self, action, *, key=None, install=False, keys=None, bulk_action=None):
        if keys is None:
            keys = self.jobs if key is None else (key,)
        if action in APPLY_ACTIONS:
            keys = [k for k in keys if isinstance(self.jobs[k], Checklist)
                    and (action == "apply_all" or k in self.checked_items)]
        else:
            keys = [k for k in keys if eligible_for_action(action, self.jobs[k])]
        if self.exiting or self.busy or not keys or (isinstance(self.editor, ChecklistWindow) and self.editor.running):
            return
        self.busy = True
        self.download_progress.update_progress(None, None)
        self.cancel_events = {recipe_key: Event() for recipe_key in keys}
        self.install_key = key if install else None
        self.requested_action = "install" if install else action
        self.bulk_action = bulk_action or (action if key is None and action != "resume" else None)
        self.total, self.finished, self.canceled, self.failure = len(keys), 0, 0, ""
        self.batch_outcomes = Counter()
        self.unresolved_checks = set(keys) if action == "fetch" else set()
        self.pending_downloads = set()
        self.download_index = 0
        if action == "fetch":
            for recipe_key in keys:
                if self.results[recipe_key].status == "Unknown":
                    self.paint(recipe_key)
        self.refresh_view(select_first=False)
        items = [(k, self.jobs[k], token) for k, token in self.cancel_events.items()]
        if action in APPLY_ACTIONS:
            self.set_status("{action}…", action=message("Applying"))
            Thread(target=run_checklists, args=(self.events, items, self.checklist_history)).start()
        else:
            self.set_status("{action}…", action=message(WORKING[action]))
            delays = UPDATE_RETRY_DELAYS if self.bulk_action == "fetch" else ()
            Thread(target=run_batch, args=(self.events, action, items, self.dest, self.targets),
                   kwargs={"retry_delays": delays, "app_folder": self.app_root,
                           "previous_versions": self.previous_versions, "install": install}).start()
        label = ALL_ACTIONS[self.bulk_action] if self.bulk_action else ACTIONS["fetch" if action == "resume" else action]
        if install:
            label = "Install"
        self.root.after(50, self.poll, action, label)

    def poll(self, action, label):
        view_changed = False
        status_changed = False
        while True:
            try:
                event, *data = self.events.get_nowait()
            except Empty:
                if view_changed:
                    self.refresh_view(select_first=False)
                if status_changed:
                    self.working_status()
                if status_changed or self.transfers:
                    self.position_row_progress()
                self.root.after(50, self.poll, action, label)
                return
            status_changed = True
            if event == "started":
                key, phase, index = data
                self.github_paused.discard(key)
                self.active_items[key] = (phase, index)
                self.paint(key)
                view_changed = True
            elif event == "github_paused":
                key, = data
                self.active_items.pop(key, None)
                self.retry_counts.pop(key, None)
                self.transfers.pop(key, None)
                self.pending_downloads.discard(key)
                if action == "fetch":
                    self.unresolved_checks.add(key)
                self.github_paused.add(key)
                self.paint(key)
                view_changed = True
            elif event == "prepared":
                key, = data
                self.unresolved_checks.discard(key)
                self.pending_downloads.add(key)
                self.active_items[key] = ("fetch", None)
                self.paint(key)
                view_changed = True
            elif event == "retry":
                key, = data
                self.retry_counts[key] = self.retry_counts.get(key, 0) + 1
                self.paint(key)
                view_changed |= self.sort_column == "Status"
            elif event == "progress":
                key, received, total = data
                was_downloading = key in self.transfers
                if received is None:
                    self.transfers.pop(key, None)
                else:
                    self.transfers[key] = (received, total)
                    if key in self.pending_downloads:
                        self.pending_downloads.remove(key)
                        self.download_index += 1
                        self.active_items[key] = ("fetch", self.download_index)
                if was_downloading != (received is not None):
                    self.paint(key)
                    view_changed |= self.sort_column == "Status"
            elif event == "result":
                key, result = data
                self.active_items.pop(key, None)
                self.github_paused.discard(key)
                self.retry_counts.pop(key, None)
                self.transfers.pop(key, None)
                self.pending_downloads.discard(key)
                self.unresolved_checks.discard(key)
                if key == self.install_key and (self.cancel_events[key].is_set() or result.app_update):
                    self.install_key = None
                del self.cancel_events[key]
                if result.status == "Canceled":
                    self.canceled += 1
                    if action in APPLY_ACTIONS:
                        self.results[key] = Result(self.checklist_history.summary(self.jobs[key]))
                else:
                    self.results[key] = result
                    self.finished += 1
                    self.batch_outcomes["Error" if result.status == "Source error" else result.display_status] += 1
                    if result.status in ("Error", "Source error", "Repair needed") or result.manual_install:
                        detail = message("{name} · {error}", name=self.name(key),
                                         error=result.detail or message(result.display_status))
                        self.finish_close_confirmation(issue=message("Could not finish: {error}", error=detail))
                    if action in ("fetch", "resume") and result.status in (
                            "Updated", "Cached", "Pending", "Latest", DOWNGRADE_SKIPPED):
                        # Even an up-to-date fetch can rewrite the saved release history.
                        self.version_stamps[key] = version_stamp(self.jobs[key], self.dest)
                        if result.status in ("Updated", "Cached", "Pending"):
                            self.invalidate_app_icon(key)
                            if self.show_app_icons.get():
                                self.set_app_icon(key)
                self.paint(key)
                view_changed = True
            elif event == "choose_launcher":
                self.answer_launcher_prompt(*data)
            elif event == "failed":
                self.failure = data[0]
                if self.editor is not None:
                    self.editor.error.set(tr("Could not finish: {error}", error=tr(self.failure)))
            else:
                self.active_items.clear()
                self.github_paused.clear()
                self.retry_counts.clear()
                self.transfers.clear()
                self.working_status()
                self.position_row_progress()
                self.busy = False
                install_key, self.install_key = self.install_key, None
                self.requested_action = self.bulk_action = None
                unprocessed = tuple(self.cancel_events)
                self.cancel_events.clear()
                for key in unprocessed:
                    self.paint(key)
                self.refresh_view(select_first=False)
                self.schedule_pending_updates()
                needs_attention = bool(self.failure or self.batch_outcomes["Error"] or self.batch_outcomes["Repair needed"])
                if self.failure:
                    self.set_status("Could not finish: {error}", error=self.failure)
                elif not self.canceled and install_key is not None:
                    result = self.results[install_key]
                    if result.status in ("Updated", "Cached", "Latest"):
                        needs_attention = self.open_installer(install_key) is False
                    else:
                        self.set_status("Could not finish: {error}", error=result.detail or message(result.status))
                        needs_attention = True
                else:
                    template = ("{label}  ·  {finished} of {total} processed, {canceled} canceled" if self.canceled
                                else "{label} finished  ·  {finished} of {total} processed")
                    summary = message(template, label=message(label), finished=self.finished, total=self.total,
                                      canceled=self.canceled)
                    for status in SUMMARY_STATUSES:
                        if count := self.batch_outcomes[status]:
                            summary = message("{summary}  ·  {status}: {count}", summary=summary,
                                              status=message(status), count=count)
                    self.set_status(summary.template, **summary.params)
                self.finish_close_confirmation(issue=self.status_message if needs_attention else None)
                return

    def operation_in_progress(self):
        return self.busy or self.installing or (isinstance(self.editor, ChecklistWindow) and self.editor.running)

    def close_interrupts_work(self):
        return self.operation_in_progress() or self.relf_staging is not None or self.relf_check_manual

    def finish_close_confirmation(self, *, issue=None):
        if self.exit_confirmation is None:
            return False
        if self.exit_confirmation_issue is None and issue is not None:
            self.exit_confirmation_issue = issue
        if not self.close_interrupts_work():
            issue = self.exit_confirmation_issue
            if issue is not None:
                self.set_status(issue.template, **issue.params)
            resolve, self.exit_confirmation = self.exit_confirmation, None
            resolve(issue is None)
        return True

    def close(self, parent=None):
        if self.exiting or self.exit_confirmation is not None:
            return
        if not self.close_interrupts_work():
            self.exit_window()
            return
        detail = ("Close Relf? Downloads and queued work will be canceled. Other work may finish in the background."
                  if self.transfers or self.relf_staging is not None else
                  "Close Relf? Queued work will be canceled. Work already in progress may finish in the background.")

        def remember(resolve):
            self.exit_confirmation = resolve

        try:
            confirmed = confirmation_dialog(parent or self.root, self.palette, tr(detail), title="Close Relf",
                                            buttons=("Keep Relf open", "Close Relf"), on_ready=remember,
                                            accept_icon="checkmark")
        finally:
            self.exit_confirmation = None
            self.exit_confirmation_issue = None
        if confirmed:
            self.exit_window()

    def exit_window(self):
        if self.exiting:
            return
        self.exiting = True
        self.track_window()
        if self.normal_window_bounds:
            mode = "zoomed" if self.window_maximized else "normal"
            bounds = " ".join(map(str, self.normal_window_bounds))
            try:
                write_preference(self.window_file, f"{mode} {bounds}\n")
            except OSError as exc:
                self.set_status("Could not save preference: {error}", error=exc)
        self.root.withdraw()
        for token in self.cancel_events.values():
            token.set()
        self.relf_update_cancel.set()
        if isinstance(self.editor, ChecklistWindow):
            self.editor.stop.set()
        self.finish_exit()

    def finish_exit(self):
        # Keep servicing worker results and cancel their UI prompts until file changes have settled.
        if self.operation_in_progress():
            self.root.after(50, self.finish_exit)
        else:
            self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_recipes_argument(parser)
    parser.add_argument("--dest", type=Path)
    parser.add_argument("--targets", type=Path)
    args = parser.parse_args()
    catalog = (args.recipes or default_catalog()).resolve()
    dest = (args.dest or default_destination()).resolve()
    app_folder = read_destination(app_folder_preference_path()) if args.dest is None else None
    previous_versions = (read_previous_versions(previous_versions_preference_path())
                         if args.dest is None else DEFAULT_PREVIOUS_VERSIONS)
    if app_folder is not None:
        app_folder = validate_app_folder(app_folder.resolve(), dest)
    if sys.platform == "win32":
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Relf.Desktop")
    root = tk.Tk()
    stage_window(root)
    window = ShelfWindow(root, catalog, dest, args.targets or dest / "targets.json",
                         app_folder=app_folder, previous_versions=previous_versions)
    map_staged_window(root, zoomed=window.window_maximized, prepare_maximize=True)
    show_window(root)
    try:
        if failure := finish_relaunch():
            window.set_status("Could not update Relf: {error}", error=failure)
    except OSError as exc:
        window.set_status("Could not confirm the Relf update: {error}", error=error_detail(exc))
    window.start_relf_update_checks()
    root.mainloop()
