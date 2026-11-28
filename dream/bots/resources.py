"""Owner-facing bot files and private copies of installed skills.

Every filesystem operation is anchored to descriptors opened without following
symlinks. These helpers do not grant a bot access to the owner's skill catalog.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import mimetypes
import os
from pathlib import Path
import secrets
import shutil
import stat
import warnings

from ..projects.workspace import _directory, _safe_parts
from . import paths
from .store import _validate

MAX_DOWNLOAD = 50 * 1024 * 1024
MAX_TEXT = 256 * 1024
MAX_IMAGE = 2 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
MAX_ENTRIES = 1000
MAX_DEPTH = 8
MAX_SKILL_FILES = 128
MAX_SKILL_FILE = 1024 * 1024
MAX_SKILL_BYTES = 8 * 1024 * 1024
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_PROTECTED = {"settings.json", "bot.md", "memory.md", "id_rsa", "id_ed25519", "id_ecdsa", "dream-root",
              "credentials.json", "auth.json", "signin", "secrets", "node_modules", "__pycache__"}
_AREAS = {"output": "work", "reference": "files"}
_RASTER = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
           ".webp": "image/webp"}
_TEXT = {".txt", ".md", ".csv", ".json", ".jsonl", ".py", ".js", ".ts", ".html", ".css", ".xml",
         ".yaml", ".yml", ".toml", ".log", ".sh", ".svg", ".rst", ".sql"}


def _parts(value):
    parts = _safe_parts(value)
    if (any(not part for part in value.split("/")) or len(parts) > MAX_DEPTH + 1 or any(part.lower() in _PROTECTED
            or any(ord(char) < 32 or ord(char) == 127 for char in part) for part in parts)):
        raise ValueError("That file path is protected or invalid.")
    return parts


def _read(fd, name, limit, *, truncate=False):
    child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        info = os.fstat(child)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Only ordinary files without links are available.")
        if info.st_size > limit and not truncate:
            raise ValueError("File exceeds the size limit.")
        with os.fdopen(child, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
        if len(data) > limit and not truncate:
            raise ValueError("File exceeds the size limit.")
        return data[:limit], info, len(data) > limit or info.st_size > limit
    finally:
        os.close(child)


def resource_bot(store, bot_id):
    """Read the bot record through the same no-link boundary as its files."""
    if not isinstance(bot_id, str) or not paths.BOT_ID.fullmatch(bot_id):
        raise KeyError("Bot not found.")
    with _directory(store.root() / bot_id) as fd:
        data, _, _ = _read(fd, "settings.json", 128 * 1024)
    bot, _ = _validate(json.loads(data))
    if bot.id != bot_id:
        raise KeyError("Bot not found.")
    bot.root = store.root()
    return bot


def _descriptor(area, relative, info):
    suffix = Path(relative).suffix.lower()
    preview = "image" if suffix in _RASTER and info.st_size <= MAX_IMAGE else "text" if suffix in _TEXT else None
    return {"name": Path(relative).name, "path": relative, "area": area, "size": info.st_size,
            "modified": info.st_mtime, "mime": _RASTER.get(suffix) or mimetypes.guess_type(relative)[0]
            or "application/octet-stream", "preview": preview}


def list_files(bot, *, areas=("output", "reference")):
    if not isinstance(areas, tuple) or any(area not in _AREAS for area in areas):
        raise ValueError("Choose output or reference files.")
    rows, visited = [], 0
    truncated = False

    def visit(fd, area, prefix, depth):
        nonlocal visited, truncated
        with os.scandir(fd) as entries:
            for entry in entries:
                visited += 1
                if visited > MAX_ENTRIES:
                    truncated = True
                    return
                relative = "/".join((*prefix, entry.name))
                try:
                    _parts(relative)
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        if depth >= MAX_DEPTH:
                            truncated = True
                            continue
                        child = os.open(entry.name, _DIR, dir_fd=fd)
                        try:
                            visit(child, area, (*prefix, entry.name), depth + 1)
                        finally:
                            os.close(child)
                    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        rows.append(_descriptor(area, relative, info))
                except (OSError, ValueError):
                    continue
    with _directory(bot.home()) as home:
        for area, folder in _AREAS.items():
            if area not in areas:
                continue
            if visited >= MAX_ENTRIES:
                truncated = True
                break
            try:
                fd = os.open(folder, _DIR, dir_fd=home)
            except FileNotFoundError:
                continue
            try:
                visit(fd, area, (), 0)
            finally:
                os.close(fd)
    return {"files": sorted(rows, key=lambda row: (row["area"], row["path"])), "truncated": truncated}


def _read_area(bot, area, relative, limit, *, truncate=False):
    if area not in _AREAS:
        raise ValueError("Choose output or reference files.")
    parts = _parts(relative)
    with _directory(bot.home() / _AREAS[area]) as root:
        fd = os.dup(root)
        try:
            for part in parts[:-1]:
                child = os.open(part, _DIR, dir_fd=fd)
                os.close(fd)
                fd = child
            data, info, truncated = _read(fd, parts[-1], limit, truncate=truncate)
        finally:
            os.close(fd)
    return data, info, truncated


def read_bytes(bot, area, relative, *, limit=MAX_DOWNLOAD):
    """Bounded bytes for trusted preview adapters, through the same descriptor boundary."""
    if type(limit) is not int or not 0 < limit <= MAX_DOWNLOAD:
        raise ValueError("Invalid file size limit.")
    data, info, _ = _read_area(bot, area, relative, limit)
    return _descriptor(area, relative, info), data


def file_metadata(bot, area, relative):
    """Safe metadata without reading the file body, including oversized media."""
    if area not in _AREAS:
        raise ValueError("Choose output or reference files.")
    parts = _parts(relative)
    with _directory(bot.home() / _AREAS[area]) as root:
        fd = os.dup(root)
        try:
            for part in parts[:-1]:
                child = os.open(part, _DIR, dir_fd=fd)
                os.close(fd)
                fd = child
            child = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            try:
                info = os.fstat(child)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Only ordinary files without links are available.")
                return _descriptor(area, relative, info)
            finally:
                os.close(child)
        finally:
            os.close(fd)


def read_file(bot, area, relative, *, download=False):
    suffix = Path(relative).suffix.lower() if isinstance(relative, str) else ""
    limit = MAX_DOWNLOAD if download else MAX_IMAGE if suffix in _RASTER else MAX_TEXT
    data, info, truncated = _read_area(bot, area, relative, limit, truncate=not download)
    row = _descriptor(area, relative, info)
    if download:
        return row, data
    if row["preview"] == "image":
        signatures = {".png": data.startswith(b"\x89PNG\r\n\x1a\n"), ".jpg": data.startswith(b"\xff\xd8\xff"),
                      ".jpeg": data.startswith(b"\xff\xd8\xff"), ".gif": data.startswith((b"GIF87a", b"GIF89a")),
                      ".webp": data.startswith(b"RIFF") and data[8:12] == b"WEBP"}
        valid = signatures[suffix]
        if valid:
            from PIL import Image
            try:
                with warnings.catch_warnings(record=True) as seen:
                    with Image.open(io.BytesIO(data)) as picture:
                        valid = (picture.format in {"PNG", "JPEG", "GIF", "WEBP"}
                                 and picture.width * picture.height <= MAX_IMAGE_PIXELS)
                        picture.verify()
                    valid = valid and not seen
            except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError):
                valid = False
        if valid:
            row["base64"] = base64.b64encode(data).decode("ascii")
        else:
            row["preview"] = None
    elif row["preview"] == "text":
        try:
            text = data.decode("utf-8", errors="strict" if not truncated else "replace")
            if "\x00" in text:
                raise ValueError
            row.update(text=text, truncated=truncated)
        except (UnicodeError, ValueError):
            row["preview"] = None
    return row


def _inventory():
    from ..tools.installed_skill_tools import inventory
    return inventory()


def _skill_id(skill):
    return hashlib.sha256((skill.name + "\0" + str(skill.root.absolute())).encode()).hexdigest()


def _bundle(skill, *, contents):
    files, count, total = [], 0, 0

    def visit(fd, prefix, depth):
        nonlocal count, total
        if depth > MAX_DEPTH:
            raise ValueError("Skill bundle is too deeply nested.")
        with os.scandir(fd) as entries:
            for entry in entries:
                count += 1
                if count > MAX_SKILL_FILES:
                    raise ValueError("Skill bundle has too many files.")
                relative = "/".join((*prefix, entry.name))
                _parts(relative)
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    child = os.open(entry.name, _DIR, dir_fd=fd)
                    try:
                        visit(child, (*prefix, entry.name), depth + 1)
                    finally:
                        os.close(child)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    total += info.st_size
                    if info.st_size > MAX_SKILL_FILE or total > MAX_SKILL_BYTES:
                        raise ValueError("Skill bundle exceeds the import size limit.")
                    if contents or relative == "SKILL.md":
                        data, _, _ = _read(fd, entry.name, MAX_SKILL_FILE)
                        total += len(data) - info.st_size
                        if total > MAX_SKILL_BYTES:
                            raise ValueError("Skill bundle exceeds the import size limit.")
                        files.append((relative, data, bool(info.st_mode & 0o111)))
                else:
                    raise ValueError("Skills with links or special files cannot be imported.")
    if skill.manifest != skill.root / "SKILL.md":
        raise ValueError("Invalid skill manifest.")
    with _directory(skill.root) as fd:
        visit(fd, (), 0)
    manifest = next((data for name, data, _ in files if name == "SKILL.md"), None)
    if manifest is None:
        raise ValueError("Skill manifest is missing.")
    text = manifest.decode("utf-8")
    if len(text) > 16000 or "\x00" in text:
        raise ValueError("Skill text exceeds the bot editor limit.")
    return text, files


def library():
    rows = []
    for skill in _inventory()[:MAX_ENTRIES]:
        try:
            _bundle(skill, contents=False)
        except (OSError, ValueError):
            continue
        rows.append({"id": _skill_id(skill), "name": skill.name[:60], "about": skill.description[:300]})
    return rows


def import_skill(bot, skill_id):
    if not isinstance(skill_id, str) or len(skill_id) != 64:
        raise ValueError("Choose an installed skill from the library.")
    skill = next((skill for skill in _inventory()[:MAX_ENTRIES] if _skill_id(skill) == skill_id), None)
    if skill is None:
        raise ValueError("That installed skill is no longer available.")
    try:
        text, files = _bundle(skill, contents=True)
        with _directory(bot.home()) as home:
            try:
                os.mkdir("skills", mode=0o700, dir_fd=home)
            except FileExistsError:
                pass
            parent = os.open("skills", _DIR, dir_fd=home)
            try:
                target = secrets.token_hex(8)
                os.mkdir(target, mode=0o700, dir_fd=parent)  # never replace an existing bot skill
                try:
                    destination = os.open(target, _DIR, dir_fd=parent)
                    try:
                        for relative, data, executable in files:
                            fd = os.dup(destination)
                            try:
                                parts = _parts(relative)
                                for part in parts[:-1]:
                                    try:
                                        os.mkdir(part, mode=0o700, dir_fd=fd)
                                    except FileExistsError:
                                        pass
                                    child = os.open(part, _DIR, dir_fd=fd)
                                    os.close(fd)
                                    fd = child
                                child = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                                0o700 if executable else 0o600, dir_fd=fd)
                                with os.fdopen(child, "wb") as stream:
                                    stream.write(data)
                            finally:
                                os.close(fd)
                    finally:
                        os.close(destination)
                except BaseException:
                    shutil.rmtree(target, dir_fd=parent)
                    raise
            finally:
                os.close(parent)
    except OSError:
        raise ValueError("The skill could not be copied safely. Check its files and the bot folder.") from None
    return {"id": target, "name": skill.name[:60], "about": skill.description[:300], "text": text, "on": True}


async def _launch_folder(path):
    process = await asyncio.create_subprocess_exec("xdg-open", str(path), stdout=asyncio.subprocess.DEVNULL,
                                                   stderr=asyncio.subprocess.DEVNULL)
    try:
        result = await asyncio.wait_for(process.wait(), 10)
    except BaseException:
        process.kill()
        await process.wait()
        raise
    if result:
        raise ValueError("The desktop could not open the bot folder.")


async def open_folder(bot):
    """Only the explicit owner UI action calls this OS integration boundary."""
    try:
        with _directory(bot.home()):
            await _launch_folder(bot.home())
    except (OSError, TimeoutError):
        raise ValueError("The desktop could not open the bot folder.") from None
