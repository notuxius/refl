"""Resolve publisher versions and validate downloads for Relf."""

import ctypes
import fnmatch
import hashlib
import json
import ntpath
import os
import re
import subprocess
import tarfile
import tempfile
import zipfile
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Lock
from time import monotonic, time
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from shelf_cancel import check_canceled, file_sha256, read_chunks, wait_cancellable
from shelf_message import message
from shelf_pe_version import pe_file_version
from shelf_running_app import configured_executable, running_executable
from shelf_version import __version__
from shelf_windows_iso import open_windows_iso


WINDOWS_ISO_RESOLVER = "windows-11-english-x64"
WINDOWS_ISO_PAGE = "https://www.microsoft.com/en-us/software-download/windows11"
PORTABLE_ARCHIVES = {".zip", ".7z", ".rar"}
CONFIG_SUFFIXES = {".ini", ".cfg", ".conf", ".config", ".toml"}
NAMED_CONFIG_SUFFIXES = CONFIG_SUFFIXES | {".xml", ".json", ".yaml", ".yml", ".properties", ".prefs"}
MAX_INSTALLER_VERSION_DOWNLOAD = 32 * 1024 * 1024
_WINGET_ID_PART = r'[^.\s\\/:*?"<>|\x00-\x1f]{1,32}'
# ShowLabelInstaller in WinGet's winget.resw resources, without the colon.
_WINGET_INSTALLER_HEADINGS = {
    "installer", "installationsprogramm", "instalador", "programme d'installation",
    "programma di installazione", "インストーラー", "설치 관리자", "instaladora",
    "установщик", "安装", "安裝程式",
}
_github_reset = 0
_github_lock = Lock()
defer_github_checks = ContextVar("defer_github_checks", default=False)


class GitHubRateLimited(Exception):
    pass


def github_wait_seconds():
    with _github_lock:
        return max(0, _github_reset - time())


def record_github_limit(headers, *, rejected=False):
    global _github_reset
    now = time()
    reset = headers.get("X-RateLimit-Reset", "") if headers.get("X-RateLimit-Remaining") == "0" else ""
    retry = headers.get("Retry-After", "") if rejected else ""
    resume = max(int(reset) if reset.isdecimal() else 0, now + int(retry) if retry.isdecimal() else 0)
    if resume <= now:
        return False
    with _github_lock:
        _github_reset = max(_github_reset, resume)
    return True


def filename(value):
    if (not isinstance(value, str) or not value or value in {".", ".."}
            or ntpath.isreserved(value) or any(c in value for c in '/\\:')
            or value.endswith((".", " "))):
        raise ValueError(message("Invalid filename: {value!r}", value=value))
    return value


def folder_name(label, fallback):
    """Keep display casing while making a single Windows folder name."""
    cleaned = re.sub(r'[\x00-\x1f<>:"/\\|?*]+', "-", label).rstrip(" .")
    try:
        return filename(cleaned)
    except ValueError:
        return filename(fallback)


@dataclass(frozen=True)
class CompanionActions:
    script: Path | None = None
    admin: bool = False
    manuals: tuple = ()
    after_install: bool = True


def companion_actions(data):
    def relative(value, extensions):
        if not isinstance(value, str):
            raise ValueError("Companion actions need relative filenames.")
        path = Path(*(filename(part) for part in value.replace("\\", "/").split("/")))
        if path.suffix.lower() not in extensions:
            raise ValueError(message("Unsupported companion action file: {value}", value=value))
        return path

    script = relative(data["restore_script"], {".ps1"}) if "restore_script" in data else None
    admin = data.get("restore_as_admin", False)
    manuals = data.get("manual_files", [])
    if not isinstance(admin, bool) or (admin and not script):
        raise ValueError("restore_as_admin requires a restore script and a boolean value.")
    if not isinstance(manuals, list):
        raise ValueError("manual_files must be a list of relative instruction filenames.")
    after_install = data.get("restore_after_install", True)
    if not isinstance(after_install, bool):
        raise ValueError("restore_after_install must be true or false")
    return CompanionActions(script, admin, tuple(relative(value, {".pdf", ".txt"}) for value in manuals), after_install)


def source_url(url):
    parsed = urlsplit(url)
    local = parsed.hostname in {"127.0.0.1", "::1", "localhost"}
    if not parsed.hostname or not (parsed.scheme == "https" or (parsed.scheme == "http" and local)):
        raise ValueError("Sources require HTTPS (HTTP is supported for loopback testing).")
    return url


class CheckedRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, source_url(newurl))


def open_url(url, *, method=None, data=None, headers=None, timeout=30):
    request = Request(source_url(url), headers={"User-Agent": f"Relf/{__version__}", **(headers or {})},
                      method=method, data=data)
    opener = build_opener(CheckedRedirect())
    if urlsplit(url).hostname != "api.github.com":
        return opener.open(request, timeout=timeout)
    while True:
        check_canceled()
        if delay := github_wait_seconds():
            if defer_github_checks.get():
                raise GitHubRateLimited()
            wait_cancellable(delay)
            continue
        try:
            response = opener.open(request, timeout=timeout)
        except HTTPError as exc:
            if exc.code not in (403, 429) or not record_github_limit(exc.headers or {}, rejected=True):
                raise
            exc.close()
        else:
            record_github_limit(response.headers)
            return response


def read_page(url, *, headers=None):
    with open_url(url, headers=headers) as response:
        body = bytearray()
        for chunk in read_chunks(response):
            body.extend(chunk)
            if len(body) > 2_000_000:
                raise ValueError("Version page exceeds 2 MB")
        return body.decode(response.headers.get_content_charset() or "utf-8", errors="replace")


def digest(path):
    with path.open("rb") as stream:
        return file_sha256(stream)


def sha256(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise ValueError(message("Invalid SHA-256: {value!r}", value=value))
    return value.lower()


@dataclass(frozen=True)
class Release:
    version: str
    download: str
    archive: str
    checksum: str | None
    asset: str = ""
    modified: str = ""
    source_folder: str = ""
    release_type: str = ""
    published_at: str = ""


def winget_installer(package):
    winget = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WindowsApps" / "winget.exe"
    unavailable = "WinGet is unavailable. Install or update App Installer to use WinGet packages."
    if os.name != "nt" or not winget.is_absolute():
        raise ValueError(unavailable)
    args = [winget, "show", "--id", package, "--exact", "--source", "winget", "--disable-interactivity", "--nowarn"]
    try:
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW) as process:
            deadline = monotonic() + 45
            try:
                while True:
                    check_canceled()
                    try:
                        output, _ = process.communicate(timeout=0.25)
                        break
                    except subprocess.TimeoutExpired:
                        if monotonic() >= deadline:
                            raise TimeoutError("WinGet did not finish looking up the package.")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
    except FileNotFoundError as exc:
        raise ValueError(unavailable) from exc
    if process.returncode:
        code = process.returncode & 0xffffffff
        if code == 0x8a150014:
            raise ValueError(message("WinGet package not found: {package}", package=package))
        raise ValueError(message("WinGet lookup failed for {package} ({code}).",
                                 package=package, code=f"0x{code:08X}"))

    return _winget_release_details(package, output)


def _winget_release_details(package, output):
    lines = [line.rstrip() for line in output.splitlines()]
    identity = f" [{package.casefold()}]"
    info = next((lines[i + 1:] for i, line in enumerate(lines[:-1])
                 if line and not line[0].isspace() and line.casefold().endswith(identity)), [])
    version = re.fullmatch(r"[^:：]+[:：]\s*(\S.*)", info[0]) if info else None
    if version:
        headings = [i for i, line in enumerate(info) if line and not line[0].isspace()]
        sections = [(start + 1, end) for start, end in zip(headings, headings[1:] + [len(info)])
                    if info[start].endswith((":", "："))
                    and info[start][:-1].rstrip().casefold() in _WINGET_INSTALLER_HEADINGS]
        ambiguous = "WinGet found ambiguous installer metadata for {package}."
        if len(sections) > 1:
            raise ValueError(message(ambiguous, package=package))
        if sections:
            start, end = sections[0]
            fields = [(i, field[1].casefold(), field[2]) for i, line in enumerate(info[start:end])
                      if (field := re.fullmatch(r"  (\S[^:：]*)[:：]\s*(.*)", line))]
            urls = [(i, value) for i, label, value in fields if re.search(r"\burl\b", label)]
            hashes = [(i, value) for i, label, value in fields if re.search(r"\bsha-?256\b", label)]
            if len(urls) > 1 or len(hashes) > 1:
                raise ValueError(message(ambiguous, package=package))
            if urls and hashes:
                url_line, url = urls[0]
                hash_line, checksum = hashes[0]
                if (url_line + 1 == hash_line and re.fullmatch(r"https?://\S+", url)
                        and re.fullmatch(r"[0-9a-fA-F]{64}", checksum)):
                    return version[1], source_url(url), sha256(checksum)
    raise ValueError(message("WinGet found no installer URL with SHA-256 for {package}.", package=package))


RELEASE_TYPES = {"stable": "Stable", "preview": "Preview", "alpha": "Alpha", "beta": "Beta",
                 "rc": "Release candidate", "prerelease": "Prerelease"}
RELEASE_CHANNELS = {"stable": "Stable only", "all": "Include all prereleases", "preview": "Stable and preview",
                    "alpha": "Stable and alpha", "beta": "Stable and beta", "rc": "Stable and release candidates"}
GITHUB_RELEASE_PAGE_SIZE = 20
_STAGE_NAME = r"release[-_. ]?candidate|pre[-_. ]?release|preview|alpha|beta|rc|pre|a|b"
_RELEASE_STAGE = re.compile(rf"^({_STAGE_NAME})(?=$|[0-9.\-_ ])", re.IGNORECASE)
_NUMBERED_STAGE = re.compile(rf"^([vV]?[0-9]+(?:\.[0-9]+)*)[.\-_ ]?({_STAGE_NAME})"
                             r"[.\-_ ]?([0-9]+(?:\.[0-9]+)*)?(\+[0-9A-Za-z.-]+)?$", re.IGNORECASE)


def stage_type(label):
    name = label.lower()
    if name.startswith("release"):
        return "rc"
    if name.endswith("release"):
        return "prerelease"
    return {"a": "alpha", "b": "beta", "pre": "preview"}.get(name, name)


def github_release_type(tag, prerelease=False):
    if match := _NUMBERED_STAGE.fullmatch(tag):
        return stage_type(match[2])
    # Recognize suffixes such as v2.0-beta.1-win and names such as Preview-2026.
    suffix = re.sub(r"^[vV]?[0-9]+(?:\.[0-9]+)*[-_. ]", "", tag, count=1)
    if match := _RELEASE_STAGE.match(suffix):
        label = stage_type(match[1])
        if match[1].lower() not in {"a", "b"} or suffix[match.end():].lstrip(".-_ ")[:1].isdigit():
            return label
    return "prerelease" if prerelease else "stable"


def version_order(version, release_type=""):
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version):
        return "date", (version, release_type in ("", "stable"))
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2} UTC", version):
        return "timestamp", (version, release_type in ("", "stable"))
    if stage := _NUMBERED_STAGE.fullmatch(version):
        version = f"{stage[1]}-{stage_type(stage[2])}" + (f".{stage[3]}" if stage[3] else "")
    match = re.fullmatch(r"[vV]?([0-9]{1,16}(?:\.[0-9]{1,16}){0,7})"
                         r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z.-]+)?", version)
    if match is None:
        return None
    number, prerelease = match.groups()
    parts = tuple(map(int, number.split(".")))
    parts += (0,) * (8 - len(parts))
    identifiers = tuple((0, len(part.lstrip("0")), part.lstrip("0")) if part.isdecimal() else (1, part)
                        for part in prerelease.split(".")) if prerelease else ()
    return "number", (parts, prerelease is None and release_type in ("", "stable"), identifiers)


def version_is_newer(installed, offered, *, installed_type="", offered_type="", installed_at="", offered_at=""):
    left, right = version_order(installed, installed_type), version_order(offered, offered_type)
    if left is not None and right is not None and left[0] == right[0]:
        return left[1] > right[1]
    return bool(installed_at and offered_at and installed_at > offered_at)


@dataclass(frozen=True)
class GitHubRelease:
    tag: str
    release_type: str
    published_at: str
    assets: tuple
    matches: tuple


def github_release_list(api):
    page = 1
    while True:
        releases = json.loads(read_page(f"{api}/releases?per_page={GITHUB_RELEASE_PAGE_SIZE}&page={page}"))
        if not isinstance(releases, list):
            raise ValueError("The GitHub releases list could not be read.")
        yield from releases
        if len(releases) < GITHUB_RELEASE_PAGE_SIZE:
            return
        page += 1


def newest_github_releases(releases):
    families = {}
    for release in releases:
        family, order = version_order(release.tag, release.release_type) or ("opaque", ())
        families.setdefault(family, []).append((order, release.published_at, release))
    for family in families.values():
        family.sort(key=lambda entry: entry[:2])
    # Use publication time to choose between the heads of otherwise incomparable version families.
    ranked = []
    while families:
        key = max(families, key=lambda name: families[name][-1][1])
        ranked.append(families[key].pop()[2])
        if not families[key]:
            del families[key]
    return ranked


def github_snapshot_release(recipe):
    """Prefer the tagged commit for a recipe that downloads a GitHub branch ZIP."""
    url = urlsplit(recipe.download)
    if url.netloc == "codeload.github.com":
        separator = "/zip/"
    elif url.netloc == "github.com":
        separator = "/archive/"
    else:
        return None
    repo, found, ref = url.path.lstrip("/").partition(separator)
    if not found or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo, re.ASCII):
        return None
    api = f"https://api.github.com/repos/{repo}"
    ref = unquote(ref)
    if url.netloc == "github.com":
        if not ref.endswith(".zip"):
            return None
        ref = ref[:-4]
    branch = ref.removeprefix("refs/heads/")
    if ref in ("{asset}", "{version}"):
        # Commit API recipes pin each download to the SHA returned for a branch.
        if not recipe.page.startswith(api + "/commits/"):
            return None
        branch = unquote(recipe.page[len(api + "/commits/"):]).removeprefix("refs/heads/")
    elif not ref.startswith("refs/heads/") and ref not in ("main", "master", "HEAD"):
        return None
    if (not branch or "?" in branch or "#" in branch or branch.startswith(("refs/tags/", "tags/"))
            or re.fullmatch(r"[0-9a-fA-F]{7,40}", branch)
            or (recipe.page and not recipe.page.startswith(api + "/commits/"))
            or recipe.sha256_pattern or recipe.direct_version):
        return None
    try:
        latest = read_page(api + "/releases/latest")
    except HTTPError as exc:
        if exc.code != 404:
            raise
        exc.close()
        return None
    tag = json.loads(latest)["tag_name"].strip()
    if not tag:
        raise ValueError("Empty GitHub release tag")
    tagged_ref = quote("refs/tags/" + tag, safe="")
    sha = json.loads(read_page(f"{api}/commits/{tagged_ref}"))["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Invalid GitHub release commit")
    archive = filename(recipe.archive.replace("{version}", tag).replace("{asset}", sha))
    if recipe.extract and archive.casefold() == "files":
        raise ValueError("The archive filename conflicts with the extraction folder")
    name = repo.split("/")[1]
    folder = ""
    if recipe.extract_folder in (f"{name}-{branch}", f"{name}-{ref}"):
        folder = f"{name}-{sha}"
    return Release(tag, f"https://codeload.github.com/{repo}/zip/{sha}", archive, recipe.checksum,
                   asset=sha, source_folder=folder)


@dataclass(frozen=True)
class Recipe:
    id: str
    page: str
    version_pattern: str
    download: str
    archive: str
    extract: tuple
    github: str
    asset_pattern: str
    product_version: str
    checksum: str | None
    publish_exe: str = ""
    name: str = ""
    category: str = ""
    description: str = ""
    previous_ids: tuple = ()
    sha256_pattern: str = ""
    download_resolver: str = ""
    extract_folder: str = ""
    shortcut: str = ""
    companion_dir: Path | None = None
    apply_custom_settings: bool = False
    settings_files: tuple | None = None
    updates_disabled: bool = False
    companions: CompanionActions = CompanionActions()
    direct_version: str = ""
    iso_mirror: tuple[str, str] | None = None
    running_exe: Path | None = None
    icon_exe: Path | None = None
    release_channel: str = "stable"
    winget: str = ""
    working_files: tuple = ()
    working_folder: str = ""
    detect_shortcuts: bool = True

    @classmethod
    def read(cls, path):
        return cls.from_data(json.loads(path.read_text(encoding="utf-8-sig")), path=path)

    @classmethod
    def from_data(cls, data, *, path=None):
        if not isinstance(data, dict):
            raise ValueError("A recipe must be a JSON object")
        companions = companion_actions(data)
        updates_disabled = data.get("updates_disabled", False)
        if not isinstance(updates_disabled, bool):
            raise ValueError("updates_disabled must be true or false")
        members = data.get("extract", [])
        if not isinstance(members, list):
            raise ValueError("extract must be a list of ZIP member filenames")
        names = tuple(filename(item) for item in members)
        working = data.get("working_files", [])
        if not isinstance(working, list) or not all(isinstance(p, str) for p in working):
            raise ValueError("working_files must list relative ZIP member paths")
        working = tuple("/".join(filename(part) for part in p.replace("\\", "/").split("/")) for p in working)
        if working and names:
            raise ValueError("Choose either working_files or extract")
        if len({name.casefold() for name in working}) != len(working):
            raise ValueError("Duplicate working filenames")
        working_folder = filename(data["working_folder"]) if "working_folder" in data else ""
        if working_folder and not working:
            raise ValueError("working_folder requires working_files")
        apply_settings = data.get("apply_custom_settings", False)
        if not isinstance(apply_settings, bool):
            raise ValueError("apply_custom_settings must be true or false")
        settings = data.get("settings_files")
        if "settings_files" in data:
            if not isinstance(settings, list) or not all(isinstance(p, str) for p in settings):
                raise ValueError("settings_files must be a list of relative config filenames")
            settings = tuple(Path(*(filename(part) for part in p.replace("\\", "/").split("/"))) for p in settings)
            if any(p.suffix.lower() not in NAMED_CONFIG_SUFFIXES for p in settings):
                raise ValueError("settings_files must name portable configuration files")
        extract_folder = data.get("extract_folder", "")
        if "extract_folder" in data and extract_folder != ".":
            filename(extract_folder)
        shortcut = filename(data["shortcut"]) if "shortcut" in data else ""
        if extract_folder and not names:
            raise ValueError("A folder recipe must list its primary executable first in extract")
        if len({name.casefold() for name in names}) != len(names):
            raise ValueError("Duplicate extraction filenames")
        publish_exe = data.get("publish_exe") or ""
        if publish_exe and (publish_exe not in names or not publish_exe.lower().endswith(".exe")):
            raise ValueError("publish_exe must name an extracted .exe file")
        product = data.get("product_version", publish_exe)
        if publish_exe and product != publish_exe:
            raise ValueError("product_version and publish_exe must name the same executable")
        if product and product not in names:
            raise ValueError("product_version must name one of the extracted files")
        launchers = names or working
        if shortcut and not (publish_exe or (launchers and launchers[0].lower().endswith(".exe"))):
            raise ValueError("A Start menu shortcut requires a published executable")
        checksum = sha256(data["sha256"]) if "sha256" in data else None
        github = data.get("github", "")
        winget = ""
        release_channel = data.get("release_channel", "stable")
        if "release_channel" in data and (not github or not isinstance(release_channel, str)
                                           or release_channel not in RELEASE_CHANNELS):
            raise ValueError("Choose a valid release channel for a GitHub release source.")
        page = pattern = download = asset = archive = checksum_pattern = resolver = ""
        direct_version = data.get("direct_version", "")
        if "direct_version" in data:
            if "direct_download" not in data or not isinstance(direct_version, str):
                raise ValueError("direct_version requires a direct download")
            if direct_version.startswith("url:"):
                if re.compile(direct_version[4:]).groups != 1:
                    raise ValueError("The download URL pattern needs one version capture group")
            elif direct_version not in ("file_version", "qt_installer") and not (
                    checksum and re.fullmatch(r"[0-9][a-zA-Z0-9. -]{0,63}", direct_version)):
                raise ValueError("Use an installer version source or pin a named release by SHA-256")
        if "winget" in data:
            if any(key in data for key in ("local_path", "direct_download", "github", "asset_pattern", "page",
                                           "version_pattern", "download", "download_resolver", "sha256_pattern")):
                raise ValueError("Use one source per recipe")
            value = data["winget"]
            winget = value.strip() if isinstance(value, str) else ""
            if (len(winget) > 128 or winget.startswith("-")
                    or not re.fullmatch(rf"{_WINGET_ID_PART}(?:\.{_WINGET_ID_PART}){{1,7}}", winget)):
                raise ValueError("Enter a WinGet package ID such as 7zip.7zip.")
            if "filename" in data:
                archive = filename(data["filename"])
        elif "direct_download" in data:
            if any(key in data for key in ("github", "page", "version_pattern", "download", "download_resolver", "sha256_pattern")):
                raise ValueError("Use one source per recipe")
            download = source_url(data["direct_download"])
            archive = filename(data.get("filename", unquote(urlsplit(download).path.rsplit("/", 1)[-1])))
        elif "github" in data:
            if not re.fullmatch(r"[\w.-]+/[\w.-]+", github, re.ASCII) or any(
                    part in {".", ".."} for part in github.split("/")):
                raise ValueError("github must be owner/repository")
            if any(field in data for field in ("page", "version_pattern", "download", "download_resolver", "sha256_pattern")):
                raise ValueError("Use one source per recipe")
            asset = data["asset_pattern"]
            if not isinstance(asset, str) or not asset:
                raise ValueError("asset_pattern must be a filename glob")
            if "filename" in data:
                archive = filename(data["filename"])
        else:
            page = source_url(data["page"])
            pattern = data["version_pattern"]
            compiled = re.compile(pattern)
            has_asset = compiled.groups == 2 and compiled.groupindex.get("asset") == 2
            if compiled.groups != 1 and not has_asset:
                raise ValueError("version_pattern must have one version capture group")
            if "sha256_pattern" in data:
                checksum_pattern = data["sha256_pattern"]
                if re.compile(checksum_pattern).groups != 1:
                    raise ValueError("sha256_pattern must have one checksum capture group")
            if "download_resolver" in data:
                resolver = data["download_resolver"]
                if resolver != WINDOWS_ISO_RESOLVER or "download" in data:
                    raise ValueError("Choose one supported download source")
                if page != WINDOWS_ISO_PAGE or not checksum_pattern:
                    raise ValueError("Windows 11 requires the Microsoft English download page and a SHA-256 pattern")
            else:
                download = source_url(data["download"])
                if any(token in urlsplit(download).netloc for token in ("{version}", "{asset}")):
                    raise ValueError("Use {version} in the download path or query")
                if ("{asset}" in download) != has_asset:
                    raise ValueError("Use {asset} with a second capture group named asset.")
            archive = filename(data.get("filename", unquote(urlsplit(download).path.rsplit("/", 1)[-1])))
        iso_mirror = None
        if "iso_mirror" in data:
            mirror = data["iso_mirror"]
            if not resolver or not isinstance(mirror, dict) or not isinstance(mirror.get("url"), str):
                raise ValueError("An ISO mirror requires the Windows 11 resolver, a URL, and a SHA-256 checksum.")
            iso_mirror = (source_url(mirror["url"]), sha256(mirror.get("sha256")))
        if names and archive.casefold() == "files":
            raise ValueError("The archive filename conflicts with the extraction folder")
        job_id = filename(data["id"])
        previous = data.get("previous_ids", [])
        if not isinstance(previous, list):
            raise ValueError("previous_ids must be a list of previous item IDs")
        previous_ids = tuple(filename(value) for value in previous)
        all_ids = (job_id, *previous_ids)
        if any(value.casefold() == "targets.json" for value in all_ids):
            raise ValueError("targets.json is reserved for local settings")
        if len(set(all_ids)) != len(all_ids):
            raise ValueError("The recipe contains a repeated item ID")
        metadata = {}
        for key, label in (("name", "Name"), ("category", "Category"), ("description", "Description")):
            value = data.get(key, "")
            if not isinstance(value, str):
                raise ValueError(message("{label} must be text", label=message(label)))
            metadata[key] = value.strip()
        return cls(job_id, page, pattern, download, archive, names, github, asset, product,
                   checksum, publish_exe, previous_ids=previous_ids, sha256_pattern=checksum_pattern,
                   download_resolver=resolver, extract_folder=extract_folder, shortcut=shortcut,
                   apply_custom_settings=apply_settings, settings_files=settings, updates_disabled=updates_disabled,
                   direct_version=direct_version, companions=companions, iso_mirror=iso_mirror,
                   release_channel=release_channel, winget=winget, working_files=working, working_folder=working_folder,
                   detect_shortcuts="working_files" not in data and not names,
                   running_exe=running_executable(data),
                   icon_exe=configured_executable(data.get("icon_exe", ""), "Enter the full path to the icon EXE file."),
                   companion_dir=path.parent / "companions" / path.stem if path is not None else None, **metadata)

    def id_keys(self):
        return tuple(dict.fromkeys(value.casefold() for value in (self.id, *self.previous_ids)))

    def is_portable_setting(self, relative):
        if self.settings_files is not None:
            return relative in self.settings_files
        return len(relative.parts) == 1 and relative.suffix.lower() in CONFIG_SUFFIXES

    def has_portable_settings(self):
        if self.settings_files is not None:
            return bool(self.settings_files)
        folder = self.companion_dir
        return bool(folder and folder.is_dir() and any(
            self.is_portable_setting(p.relative_to(folder)) and p.is_file() for p in folder.iterdir()))

    def cache_root(self, dest):
        root = dest / self.id
        if not self.previous_ids:
            return root
        paths = dict.fromkeys([root, *(dest / value for value in self.previous_ids)])
        existing = [path for path in paths if path.exists()]
        if len(existing) > 1:
            conflicts = ", ".join(map(str, existing))
            raise ValueError(message("Multiple cache paths exist for {app}: {paths}. "
                                     "Move unused caches outside the download folder before continuing.",
                                     app=self.id, paths=conflicts))
        return existing[0] if existing else root

    def fingerprint(self, recipe_id=None):
        # Preserve the original fingerprint for unchanged page recipes and older manifests.
        # An ISO mirror serves the release already identified by Microsoft's checksum.
        fields = {key: getattr(self, key) for key in
                  ("page", "version_pattern", "download", "archive", "extract")}
        fields["id"] = self.id if recipe_id is None else recipe_id
        fields.update({key: getattr(self, key) for key in
                       ("github", "asset_pattern", "checksum", "sha256_pattern", "download_resolver", "extract_folder",
                        "direct_version", "winget", "working_files", "working_folder")
                       if getattr(self, key)})
        if self.publish_exe:
            fields["publish_exe"] = self.publish_exe
        elif self.product_version:
            fields["product_version"] = self.product_version
        return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()

    def matches_fingerprint(self, saved):
        return any(saved == self.fingerprint(value) for value in (self.id, *self.previous_ids))

    def resolve(self):
        if self.winget:
            version, download, checksum = winget_installer(self.winget)
            if self.checksum and self.checksum != checksum:
                raise ValueError("WinGet and recipe checksums disagree")
            archive = filename(self.archive or unquote(urlsplit(download).path.rsplit("/", 1)[-1]))
            if self.extract and archive.casefold() == "files":
                raise ValueError("The archive filename conflicts with the extraction folder")
            return Release(version, download, archive, checksum)
        snapshot = github_snapshot_release(self)
        if snapshot is not None:
            return snapshot
        if self.download and not self.page:
            # A named pin already identifies the exact bytes by SHA-256.
            if self.direct_version[:1].isdigit():
                return Release(self.direct_version, self.download, self.archive, self.checksum)
            with open_url(self.download, method="HEAD") as response:
                modified = response.headers.get("Last-Modified")
                if not modified:
                    raise ValueError("The download has no Last-Modified header.")
                if not self.direct_version:
                    version = parsedate_to_datetime(modified).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                    return Release(version, self.download, self.archive, self.checksum)
                url = source_url(response.url)
                length = response.headers.get("Content-Length")
            if self.direct_version.startswith("url:"):
                match = re.search(self.direct_version[4:], unquote(urlsplit(url).path))
                if not match or not match[1]:
                    raise ValueError("No version in the resolved installer URL")
                version = match[1]
            else:
                if not length:
                    raise ValueError("Missing installer size for version lookup")
                size = int(length)
                installer = None

                def read(offset, count):
                    nonlocal installer
                    if count <= 0 or offset < 0 or offset + count > size:
                        raise ValueError("Invalid installer metadata range")
                    if installer is not None:
                        return bytes(installer[offset:offset + count])
                    end = offset + count - 1
                    headers = {"Range": f"bytes={offset}-{end}", "If-Unmodified-Since": modified}
                    with open_url(url, headers=headers) as part:
                        content_range = part.headers.get("Content-Range")
                        if (part.headers.get("Last-Modified") != modified
                                or (part.status, content_range) not in ((200, None), (206, f"bytes {offset}-{end}/{size}"))):
                            raise ValueError("The server did not return the requested installer metadata")
                        if part.status == 206:
                            block = part.read(count + 1)
                            if len(block) != count:
                                raise ValueError("Incomplete installer metadata")
                            return block
                        if size > MAX_INSTALLER_VERSION_DOWNLOAD:
                            raise ValueError("The server requires downloading too much data to check the installer version")
                        installer = bytearray()
                        for chunk in read_chunks(part):
                            installer.extend(chunk)
                            if len(installer) > size:
                                break
                        if len(installer) != size:
                            raise ValueError("Installer size changed during the version check")
                        return bytes(installer[offset:offset + count])

                version = installer_version(self.direct_version, size, read)
            return Release(version, url, self.archive, self.checksum, modified=modified)
        if not self.github:
            page = read_page(self.page)
            match = re.search(self.version_pattern, page)
            version = (match.group(1) or "").strip() if match else ""
            if not version:
                raise ValueError("Available version unknown: version_pattern did not match the page")
            download = self.download.replace("{version}", quote(version, safe=""))
            asset = ""
            if "{asset}" in self.download:
                asset = match.group("asset")
                if not asset:
                    raise ValueError("The download asset pattern did not match the page.")
                download = download.replace("{asset}", quote(asset, safe=""))
            checksum = self.checksum
            if self.sha256_pattern:
                match = re.search(self.sha256_pattern, page)
                if not match:
                    raise ValueError("Publisher SHA-256 pattern did not match the page")
                published = sha256(match.group(1))
                if checksum and checksum != published:
                    raise ValueError("Publisher and recipe checksums disagree")
                checksum = published
            if self.iso_mirror and checksum == self.iso_mirror[1]:
                download = self.iso_mirror[0]
            archive = filename(self.archive.replace("{version}", version).replace("{asset}", asset))
            if self.extract and archive.casefold() == "files":
                raise ValueError("The archive filename conflicts with the extraction folder")
            return Release(version, download, archive, checksum, asset)

        candidates = self.github_candidates()
        if not candidates:
            raise ValueError("No published versions in the selected release channel.")
        return self.release_from_github(candidates[0])

    def allows_release_type(self, release_type):
        return self.release_channel == "all" or release_type in ("stable", self.release_channel)

    def github_candidate(self, release):
        if release.get("draft"):
            return None
        version = release["tag_name"].strip()
        if not version:
            raise ValueError("Empty GitHub release tag")
        release_type = github_release_type(version, release.get("prerelease", False))
        if not self.allows_release_type(release_type):
            return None
        assets = tuple(release["assets"])
        matches = tuple(item for item in assets if item.get("state", "uploaded") == "uploaded"
                        and fnmatch.fnmatchcase(item["name"], self.asset_pattern))
        return GitHubRelease(version, release_type, release.get("published_at") or "", assets, matches)

    def github_candidates(self, *, history=False):
        api = f"https://api.github.com/repos/{self.github}"
        preferred = None
        if self.release_channel == "stable":
            try:
                preferred = self.github_candidate(json.loads(read_page(api + "/releases/latest")))
            except HTTPError as exc:
                if exc.code != 404:
                    raise
                exc.close()
            if preferred is not None and not history:
                return [preferred]

        eligible = [candidate for release in github_release_list(api)
                    if (candidate := self.github_candidate(release)) is not None]
        matching = newest_github_releases([release for release in eligible if release.matches])
        if preferred is not None:
            return [preferred, *(release for release in matching if release.tag != preferred.tag)]
        return matching or newest_github_releases(eligible)[:1]

    def release_from_github(self, release):
        assets = release.matches
        if len(assets) != 1:
            candidates = ", ".join(item["name"] for item in (assets or release.assets)) or message("(none)")
            raise ValueError(message("Expected one asset matching {pattern!r}, found {count}. Assets: {assets}",
                                     pattern=self.asset_pattern, count=len(assets), assets=candidates))
        chosen = assets[0]
        archive = self.archive or filename(chosen["name"])
        if self.extract and archive.casefold() == "files":
            raise ValueError("The archive filename conflicts with the extraction folder")
        checksum = self.checksum
        if chosen.get("digest"):
            algorithm, _, value = chosen["digest"].partition(":")
            if algorithm != "sha256":
                raise ValueError(message("Unsupported asset digest: {algorithm}", algorithm=algorithm))
            published = sha256(value)
            if checksum and checksum != published:
                raise ValueError("GitHub and recipe checksums disagree")
            checksum = published
        return Release(release.tag, source_url(chosen["browser_download_url"]), archive, checksum,
                       release_type=release.release_type, published_at=release.published_at)

    def versioned_members(self, version):
        if not any("{version}" in name for name in self.extract):
            return self
        names = tuple(filename(name.replace("{version}", version)) for name in self.extract)
        if len({name.casefold() for name in names}) != len(names):
            raise ValueError("Duplicate extraction filenames")
        return replace(self, extract=names,
                       publish_exe=self.publish_exe.replace("{version}", version),
                       product_version=self.product_version.replace("{version}", version))

    def expected_files(self, archive):
        return [archive, *["files/" + name for name in self.extract or self.working_files]]

    def primary(self, archive):
        if self.publish_exe:
            return "files/" + self.publish_exe
        return "files/" + self.extract[0] if self.extract else archive


def windows_product_version(path, *, fixed_fallback=False):
    """Read the ProductVersion from a PE without running it."""
    if os.name != "nt":
        raise ValueError("ProductVersion validation requires Windows")
    api = ctypes.WinDLL("version", use_last_error=True)
    size = api.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        raise ValueError(message("No Windows version resource in {file}", file=path.name))
    data = ctypes.create_string_buffer(size)
    if not api.GetFileVersionInfoW(str(path), 0, size, data):
        raise ctypes.WinError(ctypes.get_last_error())
    pointer = ctypes.c_void_p()
    length = ctypes.c_uint()

    def query(key):
        return api.VerQueryValueW(data, key, ctypes.byref(pointer), ctypes.byref(length))

    if query(r"\VarFileInfo\Translation"):
        words = (ctypes.c_ushort * (length.value // 2)).from_address(pointer.value)
        for lang, codepage in zip(words[::2], words[1::2]):
            if query(fr"\StringFileInfo\{lang:04x}{codepage:04x}\ProductVersion") and length.value:
                value = ctypes.wstring_at(pointer.value, length.value).strip("\x00 ")
                if value:
                    return value
    if fixed_fallback and query("\\") and length.value >= 24:
        signature, _, _, _, high, low = (ctypes.c_uint32 * 6).from_address(pointer.value)
        if signature == 0xfeef04bd and (high or low):
            return f"{high >> 16}.{high & 65535}.{low >> 16}.{low & 65535}"
    raise ValueError(message("No ProductVersion string in {file}", file=path.name))


def installer_version(source, size, read):
    if source == "file_version":
        return pe_file_version(read)
    tail_size = min(size, 65536)
    tail = read(size - tail_size, tail_size)
    versions = re.findall(rb"<Installer>\s*<Name>[^<]+</Name>(?:(?!</Installer>).){0,4096}?"
                          rb"<Version>([0-9]+(?:\.[0-9]+)+)</Version>", tail, re.DOTALL)
    if len(versions) != 1:
        raise ValueError("No unique Qt installer package version")
    return versions[0].decode("ascii")


def copy_with_progress(response, target, total, on_progress):
    """Report transferred bytes, then (None, None) when the transfer ends."""
    write_chunks(read_chunks(response), target, total, on_progress)


def write_chunks(chunks, target, total, on_progress, *, offset=0):
    received = reported = offset
    next_report = 0
    try:
        if on_progress:
            on_progress(offset, total)
        for chunk in chunks:
            check_canceled()
            target.write(chunk)
            if not on_progress:
                continue
            received += len(chunk)
            now = monotonic()
            if now >= next_report:
                on_progress(received, total)
                reported = received
                next_report = now + 0.1
        if on_progress and received != reported:
            on_progress(received, total)
    finally:
        if on_progress:
            on_progress(None, None)


@contextmanager
def open_download(recipe, release, *, headers=None):
    download = release.download
    if re.fullmatch(r"https://www\.majorgeeks\.com/mg/getmirror/[a-zA-Z0-9_-]+,\d+\.html", download):
        # MajorGeeks rotates the file server and token on its mirror landing page.
        page = read_page(download)
        mirror = re.search(r'<!--\s*Debug:\s*(https://files\d+\.majorgeeks\.com/[\w./%+-]+)\s*-->', page)
        if not mirror:
            raise ValueError("MajorGeeks did not provide a download link")
        download = mirror[1]
    options = {"headers": headers} if headers else {}
    stream = (open_windows_iso(release.version, release.checksum, download, **options) if recipe.download_resolver
              else open_url(download, **options))
    with stream as response:
        if release.modified and response.headers.get("Last-Modified") != release.modified:
            raise ValueError("Installer changed during the download. Check for updates again.")
        if ((urlsplit(release.download).hostname or "").endswith(".ucoz.ru")
                and response.headers.get_content_type() == "text/html"):
            # uCoz serves a same-URL confirmation form before executable downloads.
            form = response.read(16_384)
            token = re.search(rb'<input type="hidden" name="ses" value="([^"<>]{1,256})"', form)
            if token is None or response.url != release.download:
                raise ValueError("Unrecognized publisher download confirmation")
        else:
            yield response
            return
    data = urlencode({"ses": token[1]}).encode("ascii")
    with open_url(release.download, data=data, **options) as response:
        if response.headers.get_content_type() == "text/html":
            raise ValueError("Publisher returned a confirmation page instead of the archive")
        yield response


def range_validator(headers):
    etag = headers.get("ETag", "")
    if re.fullmatch(r'"[!#-~]*"', etag):
        return etag
    modified = headers.get("Last-Modified", "")
    if re.fullmatch(r"[A-Za-z]{3}, \d\d [A-Za-z]{3} \d{4} \d\d:\d\d:\d\d GMT", modified, re.ASCII):
        return modified
    return ""


def resumed_size(headers, offset, total, validator):
    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", headers.get("Content-Range", ""), re.ASCII | re.I)
    if not match or (validator and range_validator(headers) != validator):
        return None
    start, end, size = map(int, match.groups())
    if start != offset or end < start or end != size - 1 or total not in (None, size):
        return None
    if headers.get("Content-Length") not in (None, str(size - offset)):
        return None
    return size


def download_chunks(open_stream, offset, total, validator):
    """Send the accepted offset and whole file size to the writer before any bytes."""
    if offset:
        headers = {"Range": f"bytes={offset}-"}
        if validator:
            headers["If-Range"] = validator
        try:
            with open_stream(headers=headers) as response:
                if getattr(response, "status", None) != 206:
                    # If-Range failed or ranges are unsupported. Use this full response once.
                    yield from full_download(response)
                    return
                size = resumed_size(response.headers, offset, total, validator)
                if size is not None:
                    yield offset, size, validator
                    yield from read_chunks(response)
                    return
        except HTTPError as exc:
            if exc.code not in (412, 416):
                raise
            exc.close()
    with open_stream() as response:
        yield from full_download(response)


def full_download(response):
    fields = getattr(response, "headers", {})
    if getattr(response, "status", None) not in (None, 200) or fields.get("Content-Range"):
        raise ValueError("Incomplete or empty download")
    length = fields.get("Content-Length")
    yield 0, int(length) if length is not None else None, range_validator(fields)
    yield from read_chunks(response)


def extract_windows_archive(archive, destination, *, prefix="", members=None):
    """Read the Windows tar stream and create only validated directories and regular files."""
    tar = Path(os.environ["SystemRoot"]) / "System32" / "tar.exe"
    if prefix:
        filename(prefix)
    destination.mkdir()
    found = set()
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
        [str(tar), "-cf", "-", "--format", "pax", "@" + str(archive.resolve())],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ) as process:
        try:
            with tarfile.open(fileobj=process.stdout, mode="r|") as stream:
                for entry in stream:
                    check_canceled()
                    name = entry.name.removeprefix("./") if members is None and not prefix else entry.name
                    if name in ("", ".") and entry.isdir() and members is None and not prefix:
                        continue
                    parts = name.split("/")
                    if prefix:
                        if parts[0] != prefix:
                            continue
                        parts = parts[1:]
                        if not parts and entry.isdir():
                            continue
                    elif members is not None and name not in members:
                        continue
                    path = destination.joinpath(*(filename(part) for part in parts))
                    if not parts or path == destination or path in found:
                        raise ValueError(message("Duplicate or invalid archive entry: {name}", name=entry.name))
                    found.add(path)
                    if entry.isdir():
                        path.mkdir(parents=True, exist_ok=True)
                    elif entry.isreg():
                        path.parent.mkdir(parents=True, exist_ok=True)
                        with stream.extractfile(entry) as source, path.open("xb") as target:
                            for chunk in read_chunks(source):
                                target.write(chunk)
                    else:
                        raise ValueError(message("Unsupported archive entry: {name}", name=entry.name))
            # Drain tar padding before waiting for the producer.
            for _ in read_chunks(process.stdout):
                pass
            if process.wait():
                errors.seek(0)
                raise ValueError(message("Windows tar: {error}", error=errors.read(2048).decode(errors="replace").strip()))
        except tarfile.TarError as exc:
            raise ValueError(message("Windows tar could not read {name}: {error}", name=archive.name, error=exc)) from exc
        finally:
            if process.poll() is None:
                process.kill()
            process.stdout.close()


def stage_release(recipe, release, folder):
    archive = folder / release.archive
    archive_checksum = digest(archive)
    if release.checksum and archive_checksum != release.checksum:
        raise ValueError(message("Publisher SHA-256 mismatch for {file}", file=release.archive))
    if recipe.extract_folder or (recipe.extract and archive.suffix.lower() != ".zip" and not zipfile.is_zipfile(archive)):
        prefix = "" if recipe.extract_folder == "." else release.source_folder or (
            recipe.extract_folder.replace("{version}", release.version).replace("{asset}", release.asset))
        extracted = folder / "files"
        extract_windows_archive(archive, extracted, prefix=prefix,
                                members=None if recipe.extract_folder else recipe.extract)
        for name in recipe.extract:
            if not (extracted / name).is_file():
                raise ValueError(message("Missing archive member: {name}", name=name))
    elif recipe.extract or recipe.working_files or archive.suffix.lower() == ".zip":
        prefix = ""
        if recipe.working_folder:
            if recipe.detect_shortcuts:
                prefix = recipe.working_folder + "/"  # Exact directory matched inside this ZIP.
            else:
                prefix = filename(recipe.working_folder.replace("{version}", release.version.removeprefix("v"))) + "/"
        selected = {prefix + name: folder / "files" / name for name in recipe.extract or recipe.working_files}
        with zipfile.ZipFile(archive) as package:
            entries = Counter(package.namelist())
            for member, destination in selected.items():
                if entries[member] != 1:
                    raise ValueError(message("Expected exactly one ZIP member named {file}", file=member))
                destination.parent.mkdir(parents=True, exist_ok=True)
                with package.open(member) as src, destination.open("xb") as dst:
                    for chunk in read_chunks(src):
                        dst.write(chunk)
            if not recipe.extract:
                # The whole ZIP will be published, so validate the unselected members too.
                for member in package.infolist():
                    if member.filename in selected:
                        continue
                    try:
                        with package.open(member) as src:
                            for _ in read_chunks(src):
                                pass
                    except zipfile.BadZipFile as exc:
                        raise ValueError(message("Invalid ZIP checksum for {file}", file=member.filename)) from exc
    if recipe.product_version:
        actual = windows_product_version(folder / "files" / recipe.product_version)
        expected = release.version.removeprefix("v")
        if actual != expected:
            raise ValueError(message("{file} ProductVersion: expected {expected}, got {actual}",
                                     file=recipe.product_version, expected=expected, actual=actual))
    return archive_checksum
