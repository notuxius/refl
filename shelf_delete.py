"""Plan and confirm catalog deletion against the same paths that will be removed."""

from contextlib import nullcontext
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil

from fetch_sources import Recipe, filename
from fetch_store import (check_link, fetch_lock, is_folder_target, partial_paths, previous_app_folder, read_state,
                         retry_readonly_removal, target_for_version)
from releaseshelf import APP_DIR, load_targets, read_jobs, target_for_job
from shelf_checklist import LocalItem
from shelf_message import message


DELETE = "Delete item"
FOLDER = "Delete item with data"


@dataclass(frozen=True)
class Deletion:
    folders: tuple = ()
    manifests: tuple = ()
    cache: Path | None = None


def check_location(path):
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(message("Expected an absolute path: {path}", path=path))
    for part in (*reversed(path.parents), path):
        check_link(part)


def deletion_plan(mode, path, job, dest, targets, *, app_folder=None):
    if mode == DELETE:
        return Deletion()
    if mode != FOLDER:
        raise ValueError(message("Unknown delete command: {mode}", mode=message(mode)))
    folders, manifests, app_folders = set(), [], set()
    cache = None
    if isinstance(job, LocalItem):
        # Relative local references are resolved by the catalog loader. Inspect the
        # original path as well so a junction cannot redirect a recursive deletion.
        source = json.loads(path.read_text(encoding="utf-8-sig"))["local_path"]
        reference = path.parent / os.path.expandvars(source)
        for part in (*reversed(reference.parents), reference):
            check_link(part)
        local = reference.resolve()
        if local.is_dir():
            app_folders.add(local)
        elif local.is_file():
            app_folders.add(local.parent)
    elif isinstance(job, Recipe):
        root = job.cache_root(dest)
        check_location(root)
        root = root.resolve()
        cache = root if root.is_dir() else None
        releases = root / "releases"
        check_link(releases)
        if releases.is_dir():
            folders.update(child for child in releases.iterdir()
                           if re.fullmatch(r"[0-9a-f]{32}", child.name) and child.is_dir())
        for name in ("current.json", "pending.json"):
            manifest = root / name
            check_link(manifest)
            state = read_state(root, name)
            if state is None:
                continue
            manifests.append(manifest)
            published = state.get("published", {})
            if not published.get("path"):
                continue
            primary = Path(published["path"])
            check_location(primary)
            primary = primary.resolve()
            filename(primary.name)
            managed = primary.parent in (root / "current", root / "bin")
            if not managed:
                mappings = load_targets(targets, dest)
                mapped = target_for_job(job, mappings, dest, app_folder, targets)
                folder_mapped = is_folder_target(mapped) and mapped.parent == primary.parent
                if not folder_mapped and target_for_version(mapped, state["version"]) != primary:
                    raise ValueError(message("Published path no longer matches the item's target mapping: {path}",
                                             path=primary))
                if folder_mapped:
                    backup = previous_app_folder(root, primary.parent)
                    if backup.is_dir():
                        folders.add(backup)
            app_folders.add(primary.parent)
        if (root / ".previous-app").is_dir():
            folders.add(root / ".previous-app")
        partials = [file for file in partial_paths(root) if file.is_file()]
        if not app_folders and not partials:
            raise ValueError("This item has no app folder.")
        manifests.extend(partials)
    else:
        raise ValueError("This item has no app folder.")

    folders.update(folder for folder in app_folders if folder.is_dir())
    protected = [APP_DIR, path.parent, dest, targets.resolve(), Path.home()]
    if os.environ.get("SystemRoot"):
        protected.append(Path(os.environ["SystemRoot"]))
    protected = tuple(p.resolve() for p in protected)
    for target in (*folders, *manifests):
        check_location(target)
        resolved = target.resolve()
        if (resolved == Path(resolved.anchor) or any(p.is_relative_to(resolved) for p in protected)
                or (resolved.parent == path.parent.resolve() and resolved.suffix.lower() == ".json")):
            raise ValueError(message("Cannot delete Relf storage or a protected folder: {path}", path=target))
    return Deletion(tuple(sorted(folders)), tuple(manifests), cache)


def delete_item(mode, path, job, original, plan, dest, targets, *, app_folder=None):
    """Delete the recipe last so locked files and partial cleanup can be retried."""
    with fetch_lock(path.parent):
        check_link(path)
        if (path.read_bytes() != original
                or dict(read_jobs(path.parent.glob("*.json"))).get(path) != job):
            raise ValueError("This recipe changed on disk. Cancel and reopen it to load the latest version.")
        if plan.cache:
            check_location(plan.cache / ".fetch.lock")
        with fetch_lock(plan.cache) if plan.cache else nullcontext():
            if deletion_plan(mode, path, job, dest, targets, app_folder=app_folder) != plan:
                raise ValueError("Reload the app list and try again.")
            for folder in plan.folders:
                shutil.rmtree(folder, onexc=retry_readonly_removal)
            for manifest in plan.manifests:
                manifest.unlink()
            path.unlink()
