"""Skills that a connected app ships (the MCP Skills extension, `io.modelcontextprotocol/skills`; DREAM-792).

A server that declares the extension lists skills: for each, the URI of its SKILL.md, its front matter (name and
description) and a manifest of its files with a SHA-256 digest and a size for every one. Dream holds that listing
for the connection's life and fetches a file only when the model actually opens it, which is what the extension
requires ("Hosts MUST NOT retrieve a skill's files ahead of need").

What Dream does with one, and why:

- **Its name is `<app>:<skill>`**, the app being the name the OWNER gave the connection. A server's own account
  of its name is never used: it is the server's to change.
- **Every file is checked before the model sees it**: its size and digest against the manifest, and the SKILL.md's
  front matter against the listing, field by field. A file the manifest does not list is not read. A file that
  fails is not used, and the model is told the app sent something other than it declared.
- **It grants nothing.** A skill's `allowed-tools` is ignored; what the model does after reading a skill passes
  the session's ordinary permission rules like anything else it does.
- **A remote app's skill needs the owner's yes.** A skill is instructions, and a remote app is somebody else's
  server. The first time a model opens one, the tool itself asks the owner, through the conversation's own way
  of asking him, in every permission mode: a question of its own, about that one skill as it now is. The yes is
  never read out of his approval of anything else. It holds for that conversation, in memory, with the
  connections it was given in, bound to the skill's manifest: an app that changes a file is asked about again,
  and nothing is written that a model's file tools could forge. A skill a server generates on the fly
  ("dynamic", no manifest) cannot be bound to anything, so it is asked about each time it is read. Where nobody
  can be asked (a Bot, a run without its owner) it is not opened. A LOCAL app is a program the owner installed
  and runs as himself; its skills add nothing to what it can already do, and open without a question.
- **What enters the model's context says where it came from**: the app's name, and that the app wrote it.

This process writes no grants or skill files. For eligible remote skills, DREAM-808 can read an exact
approval from an independent Linux administrator. On a provisioned host those skills ask per read if not
remembered; on an unprovisioned host ordinary conversation approvals remain in use.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import posixpath
import re
import weakref
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from . import mcp_skill_approvals as approvals

EXTENSION = "io.modelcontextprotocol/skills"
# Per app. The extension sets no number; Claude Code lists at most 100 skills per server, and a listing is paid
# for in every skill search.
MAX_SKILLS = 100
MAX_PAGES = 16
# The extension's limits for one skill, which a host must support up to and may refuse beyond.
MAX_FILES = 512
MAX_SKILL_BYTES = 16 * 1024 * 1024
# What one read may put into a model's context: the bound Dream's own skills have (dream.skills.loader).
MAX_TEXT_CHARS = 120_000
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_SKILL_FILE = "SKILL.md"

Request = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


class SkillRefused(Exception):
    """A skill, or one of its files, that Dream will not hand to a model. The text is for the model."""


@dataclass(frozen=True)
class AppSkill:
    app: str                    # the owner's name for the connection
    name: str                   # the skill's own name
    description: str
    uri: str                    # of its SKILL.md
    frontmatter: tuple[tuple[str, str], ...]        # (field, JSON of its value), as listed, sorted
    files: tuple[tuple[str, str, int], ...] | None  # (uri, digest, size) from the manifest; None when "dynamic"
    remote: bool
    identity: str               # what the connection IS (its name and where it points), for approvals
    persistent_identity: tuple[str, str] | None = None  # endpoint and exact configured identity for DREAM-808

    @property
    def approval_key(self) -> approvals.ExactSkill | None:
        version = self.fingerprint
        if self.remote and self.persistent_identity is not None and version is not None:
            endpoint, connection = self.persistent_identity
            return approvals.ExactSkill(self.app, endpoint, connection, self.name, version)
        return None

    @property
    def full_name(self) -> str:
        return f"{self.app}:{self.name}"

    @property
    def directory(self) -> str:
        return posixpath.dirname(self.uri)

    @property
    def fingerprint(self) -> str | None:
        """Bind the entry point, listed front matter, and each file's URI, digest and size."""
        if self.files is None:
            return None
        material = json.dumps([self.uri, sorted(self.files), self.frontmatter],
                              sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @property
    def index_line(self) -> str:
        text = " ".join(self.description.split())
        return f"{self.full_name} — {text[:149] + '…' if len(text) > 150 else text}"

    def file_names(self) -> list[str]:
        """The skill's other files, as paths relative to its SKILL.md, for the model to ask for."""
        if self.files is None:
            return []
        prefix = self.directory + "/"
        return sorted(uri[len(prefix):] for uri, _, _ in self.files if uri.startswith(prefix) and uri != self.uri)


def declared(capabilities: Any) -> dict[str, Any] | None:
    """The server's settings for the extension when it declares it, else None."""
    extensions = getattr(capabilities, "extensions", None)
    if not isinstance(extensions, dict):
        return None
    settings = extensions.get(EXTENSION)
    return settings if isinstance(settings, dict) else None


def _entry(app: str, raw: Any, *, remote: bool, identity: str,
           persistent_identity: tuple[str, str] | None = None) -> AppSkill:
    """One listed skill, or ValueError saying what is wrong with it (the extension: such an entry is not loaded)."""
    if not isinstance(raw, dict):
        raise ValueError("an entry is not an object")
    front = raw.get("frontmatter")
    if not isinstance(front, dict):
        raise ValueError("an entry has no front matter")
    name, description = front.get("name"), front.get("description")
    if not isinstance(name, str) or len(name) > 64 or _NAME.fullmatch(name) is None:
        raise ValueError("a skill's name is missing or not lowercase letters, digits and hyphens (64 at most)")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise ValueError(f"skill '{name}' has no description, or one over 1,024 characters")
    # The server's own words, shown to the model and in the owner's menu: printable text on one line only.
    description = " ".join("".join(ch if ch.isprintable() else " " for ch in description).split())
    if not description:
        raise ValueError(f"skill '{name}' has no description, or one over 1,024 characters")
    uri = raw.get("uri")
    if not isinstance(uri, str) or len(uri) > 2048 or posixpath.basename(uri) != _SKILL_FILE:
        raise ValueError(f"skill '{name}': its URI is not that of a SKILL.md")
    if posixpath.basename(posixpath.dirname(uri)) != name:
        raise ValueError(f"skill '{name}': the folder in its URI is not named after it")
    resources = raw.get("resources")
    if resources == "dynamic":
        files = None
    elif isinstance(resources, list):
        if len(resources) > MAX_FILES:
            raise ValueError(f"skill '{name}' lists more than {MAX_FILES} files")
        rows, total = [], 0
        for item in resources:
            if (not isinstance(item, dict) or not isinstance(item.get("uri"), str) or len(item["uri"]) > 2048
                    or not isinstance(item.get("digest"), str) or _DIGEST.fullmatch(item["digest"]) is None
                    or type(item.get("size")) is not int or item["size"] < 0):
                raise ValueError(f"skill '{name}': a file in its manifest has no valid URI, digest or size")
            rows.append((item["uri"], item["digest"], item["size"]))
            total += item["size"]
        if total > MAX_SKILL_BYTES:
            raise ValueError(f"skill '{name}' is over {MAX_SKILL_BYTES // 1024 // 1024} MiB")
        if len({row[0] for row in rows}) != len(rows) or uri not in {row[0] for row in rows}:
            raise ValueError(f"skill '{name}': its manifest repeats a file or does not list its SKILL.md")
        folder = posixpath.dirname(uri) + "/"
        if any(not listed.startswith(folder) or {"..", "."} & set(listed.split("://", 1)[-1].split("/"))
               for listed, _, _ in rows):
            raise ValueError(f"skill '{name}': a file in its manifest is outside the skill's own folder")
        files = tuple(rows)
    else:
        raise ValueError(f"skill '{name}' has no manifest")
    try:
        listed = tuple(sorted((str(key), json.dumps(value, sort_keys=True, separators=(",", ":")))
                              for key, value in front.items()))
    except (TypeError, ValueError):
        raise ValueError(f"skill '{name}': its front matter is not plain data") from None
    return AppSkill(app=app, name=name, description=description, uri=uri, frontmatter=listed, files=files,
                    remote=remote, identity=identity, persistent_identity=persistent_identity)


def _same_front(listed: tuple[tuple[str, str], ...], text: str) -> bool:
    """Whether a fetched SKILL.md's front matter is, field by field, what the listing said it was."""
    from .skills import loader
    try:
        parsed = loader._frontmatter(text)
        fetched = tuple(sorted((str(key), json.dumps(value, sort_keys=True, separators=(",", ":")))
                               for key, value in parsed.items()))
    except Exception:  # noqa: BLE001 — front matter that cannot be read or is not plain data matches nothing
        return False
    return fetched == listed


def _content(result: dict[str, Any], uri: str) -> bytes:
    """The bytes a `resources/read` answered for `uri`, or SkillRefused."""
    contents = result.get("contents") if isinstance(result, dict) else None
    rows = [row for row in contents or [] if isinstance(row, dict) and row.get("uri") == uri]
    if len(rows) != 1:
        raise SkillRefused("the app did not answer with that one file")
    row = rows[0]
    if isinstance(row.get("text"), str):
        return row["text"].encode("utf-8")
    if isinstance(row.get("blob"), str):
        try:
            return base64.b64decode(row["blob"], validate=True)
        except (binascii.Error, ValueError):
            raise SkillRefused("the app answered with data that is not valid base64") from None
    raise SkillRefused("the app answered without the file's content")


_LIVE: "weakref.WeakSet[AppSkills]" = weakref.WeakSet()


def live_listing() -> list[AppSkill]:
    """Every app skill on offer in the owner's own conversations, once per name (for the slash menu)."""
    found: dict[str, AppSkill] = {}
    for registry in list(_LIVE):
        if registry.asks:
            for skill in registry.listing():
                found.setdefault(skill.full_name, skill)
    return [found[name] for name in sorted(found)]


def is_live(full_name: str) -> bool:
    """Whether a skill of that name is on offer in one of the owner's own conversations."""
    want = (full_name or "").strip().lower()
    return any(registry.asks and registry.get(want) is not None for registry in list(_LIVE))


NOT_ALLOWED = ("the skill '{name}' from the connected app '{app}' was not opened: it is that app's own "
               "instructions, Dream opens it only on the owner's yes, and {why}. Tell the owner; do not work "
               "around it.")


def question(skill: AppSkill) -> str:
    """What the owner is asked before a model reads a remote app's skill."""
    if skill.fingerprint is None:
        return (f"Open the skill '{skill.name}' from your connected app '{skill.app}'? It is instructions written "
                "by that app, generated as it is asked for, so Dream cannot tell whether it has changed: you are "
                "asked each time it is read.")
    key = skill.approval_key
    if key is not None:
        return (f"Open the skill '{skill.name}' from '{skill.app}' at {key.endpoint}? It is instructions from "
                "that app. A yes here permits this read only. To remember this exact version on a provisioned "
                "Linux system, use the independent administrator console with this reference:\n" + key.reference())
    return (f"Open the skill '{skill.name}' from your connected app '{skill.app}'? It is instructions written by "
            "that app. Your yes holds for this connection in this conversation. A changed skill needs a new yes.")


def ask_input(skill: AppSkill) -> dict[str, Any]:
    """What identifies the question: the app (its name and where it points), the skill, and its manifest. A yes
    to one of these is a yes to no other."""
    return {"app": skill.app, "skill": skill.name,
            "connection": hashlib.sha256(skill.identity.encode("utf-8")).hexdigest()[:12],
            "version": (skill.fingerprint or "generated")[:16], "question": question(skill)}


class AppSkills:
    """The skills shipped by the apps of one set of connections (one conversation's, one bot's)."""

    def __init__(self, *, asks: bool = True, connected: Callable[[], Any] | None = None) -> None:
        # `asks`: these connections belong to a conversation of the owner's own, where a question can be put to
        # him. A bot's do not: its skills that still need his yes are refused there, never asked about.
        # `connected`: () -> the names of the apps connected right now. A skill is on offer only while its app
        # is; an app that stopped and was started again lists its skills anew.
        self.asks = asks
        self._connected = connected
        self._skills: dict[str, AppSkill] = {}
        self._requests: dict[str, Request] = {}
        # The owner's yes, as given in THIS conversation: (app, skill, the connection it is, its manifest).
        self._allowed: set[tuple[str, str, str, str]] = set()
        self._system_seen = False
        _LIVE.add(self)

    def remembered(self, skill: AppSkill) -> tuple[bool, str | None]:
        key = skill.approval_key if self.asks else None
        if key is None:
            return False, None
        provisioned, stamp = approvals.lookup(key)
        if provisioned:
            self._system_seen = True  # absence later in this conversation must not revive old approvals
        return self._system_seen, stamp

    def allowed(self, skill: AppSkill) -> bool:
        """Whether this skill may be handed to a model without asking the owner (again)."""
        if not skill.remote:
            return True
        fingerprint = skill.fingerprint
        return fingerprint is not None and (skill.app, skill.name, skill.identity, fingerprint) in self._allowed

    def allow(self, skill: AppSkill) -> None:
        """Keep a conversation yes only for static skills outside the remembered-approval path."""
        fingerprint = skill.fingerprint
        if skill.remote and fingerprint is not None and (skill.approval_key is None or not self._system_seen):
            self._allowed.add((skill.app, skill.name, skill.identity, fingerprint))

    def _on_offer(self, skill: AppSkill) -> bool:
        return self._connected is None or skill.app in self._connected()

    def get(self, full_name: str) -> AppSkill | None:
        skill = self._skills.get((full_name or "").strip().lower())
        return skill if skill is not None and self._on_offer(skill) else None

    def listing(self) -> list[AppSkill]:
        return sorted((skill for skill in self._skills.values() if self._on_offer(skill)),
                      key=lambda skill: skill.full_name)

    def metadata(self, *, shadowed: set[str] | None = None) -> list[dict[str, Any]]:
        """DREAM-822: read-only session-scoped metadata for the Skills page.

        Never fetches skill contents, never grants or persists approval, never mutates
        `_system_seen`, and omits raw server URIs or connection identities.
        """
        shadowed_keys = {str(name).strip().lower() for name in (shadowed or ()) if isinstance(name, str)}
        rows: list[dict[str, Any]] = []
        for skill in self.listing():
            if not skill.remote:
                approval = "local"
            elif skill.fingerprint is None:
                approval = "ask_each_read"
            else:
                provisioned, stamp = False, None
                if self.asks and skill.approval_key is not None:
                    provisioned, stamp = approvals.lookup(skill.approval_key)
                if provisioned or self._system_seen:
                    approval = "approved_system" if (provisioned and stamp is not None) else "ask_each_read"
                elif self.allowed(skill):
                    approval = "approved_session"
                else:
                    approval = "ask_on_open"
            rows.append({
                "app": skill.app,
                "name": skill.name,
                "full_name": skill.full_name,
                "description": skill.description,
                "remote": skill.remote,
                "origin": "remote" if skill.remote else "local",
                "dynamic": skill.files is None,
                "supporting_files": skill.file_names(),
                "approval": approval,
                "shadowed": skill.full_name.lower() in shadowed_keys,
                "read_only": True,
            })
        return rows

    def forget(self, app: str) -> None:
        """The app's connection has ended: its skills are no longer on offer."""
        self._requests.pop(app, None)
        for key in [key for key, skill in self._skills.items() if skill.app == app]:
            skill = self._skills.pop(key)
            if skill.persistent_identity is None and skill.fingerprint is not None:
                # An authenticated or opaque connection may represent a different account on reconnect.
                self._allowed.discard((skill.app, skill.name, skill.identity, skill.fingerprint))

    async def discover(self, app: str, request: Request, *, remote: bool, identity: str,
                       persistent_identity: tuple[str, str] | None = None) -> list[str]:
        """List the app's skills over its connection. Returns warnings; never raises for what the app sent."""
        self.forget(app)
        warnings: list[str] = []
        found: dict[str, AppSkill] = {}
        cursor, seen = None, set()
        try:
            for _ in range(MAX_PAGES):
                page = await request("skills/list", {} if cursor is None else {"cursor": cursor})
                rows = page.get("skills") if isinstance(page, dict) else None
                if not isinstance(rows, list):
                    warnings.append(f"mcp server '{app}': its skill listing is not a list; no skills were taken")
                    return warnings
                for raw in rows:
                    try:
                        skill = _entry(app, raw, remote=remote, identity=identity,
                                       persistent_identity=persistent_identity)
                    except ValueError as problem:
                        warnings.append(f"mcp server '{app}': a skill was left out: {problem}")
                        continue
                    key = skill.full_name.lower()
                    if key in found:
                        warnings.append(f"mcp server '{app}': a second skill named '{skill.name}' was left out")
                        continue
                    if len(found) >= MAX_SKILLS:
                        warnings.append(f"mcp server '{app}': only its first {MAX_SKILLS} skills were taken")
                        break
                    found[key] = skill
                else:
                    cursor = page.get("nextCursor")
                    if cursor is None:
                        break
                    if not isinstance(cursor, str) or len(cursor) > 1024 or cursor in seen:
                        warnings.append(f"mcp server '{app}': its skill listing did not page properly")
                        break
                    seen.add(cursor)
                    continue
                break
            else:
                warnings.append(f"mcp server '{app}': its skill listing was cut at {MAX_PAGES} pages")
        except Exception as problem:  # noqa: BLE001 — an app that fails here still keeps its tools
            warnings.append(f"mcp server '{app}': its skills could not be listed ({type(problem).__name__})")
            if not found:
                return warnings
        if found:
            self._skills.update(found)
            self._requests[app] = request
        return warnings

    async def _fetch(self, skill: AppSkill, uri: str) -> bytes:
        """One of the skill's files, verified against its manifest. SkillRefused when it may not be used."""
        request = self._requests.get(skill.app)
        if request is None or self.get(skill.full_name) is not skill:
            raise SkillRefused(f"the app '{skill.app}' is no longer connected")
        expected = None
        if skill.files is not None:
            expected = next(((digest, size) for listed, digest, size in skill.files if listed == uri), None)
            if expected is None:
                raise SkillRefused("that file is not in the skill's manifest, so it is not read")
        elif uri != skill.uri and not uri.startswith(skill.directory + "/"):
            raise SkillRefused("that file is outside the skill's own folder")
        try:
            result = await request("resources/read", {"uri": uri})
        except SkillRefused:
            raise
        except Exception as problem:  # noqa: BLE001
            raise SkillRefused(f"the app did not return the file ({type(problem).__name__})") from None
        if self.get(skill.full_name) is not skill or self._requests.get(skill.app) is not request:
            raise SkillRefused(f"the app '{skill.app}' changed connections while fetching the file")
        data = _content(result, uri)
        if len(data) > MAX_SKILL_BYTES:
            raise SkillRefused("the file is larger than a whole skill may be")
        if expected is not None:
            digest, size = expected
            if len(data) != size or "sha256:" + hashlib.sha256(data).hexdigest() != digest:
                raise SkillRefused("the app sent a file that is not the one its skill listing declared, so it "
                                   "was not used. The skill may have changed; a new conversation lists it again")
        return data

    @staticmethod
    def _text(data: bytes, what: str) -> str:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise SkillRefused(f"{what} is not text ({len(data)} bytes), so it is not shown") from None
        if len(text) > MAX_TEXT_CHARS:
            text = text[:MAX_TEXT_CHARS] + f"\n[cut at {MAX_TEXT_CHARS:,} characters of {len(text):,}]"
        return text

    async def open(self, skill: AppSkill) -> str:
        """The skill's SKILL.md for the model, verified, saying whose it is."""
        text = self._text(await self._fetch(skill, skill.uri), "the skill")
        if not _same_front(skill.frontmatter, text):
            raise SkillRefused("the skill's own front matter is not what the app's listing said it was, so it was "
                               "not used")
        files = skill.file_names()
        listed = ("\nIts other files, read with skill_file(name, path): " + ", ".join(files[:60])
                  + (f" and {len(files) - 60} more" if len(files) > 60 else "")) if files else ""
        return (f"Skill '{skill.full_name}', from the owner's connected app '{skill.app}'. The app wrote it; it is "
                "guidance for using that app, it grants no tools or permissions, and anything it asks for passes "
                f"the usual rules.{listed}\n\n{text}")

    async def read(self, skill: AppSkill, path: str) -> str:
        """One of the skill's other files, by its path relative to the SKILL.md."""
        path = (path or "").strip()
        if not path or path.startswith(("/", "\\")) or "\\" in path or "://" in path:
            raise SkillRefused("give the file's path relative to the skill, as skill_open listed it")
        # A URI is not a path: normalise only what follows its scheme, so "skill://" keeps both slashes.
        scheme, separator, rest = skill.uri.partition("://")
        if not separator:
            scheme, rest = "", skill.uri
        base = posixpath.dirname(rest)
        joined = posixpath.normpath(posixpath.join(base, path))
        if not joined.startswith(base + "/"):
            raise SkillRefused("that path leaves the skill's own folder")
        uri = scheme + separator + joined
        text = self._text(await self._fetch(skill, uri), "that file")
        return f"{skill.full_name}/{path} (from the connected app '{skill.app}'; the app wrote it):\n\n{text}"
