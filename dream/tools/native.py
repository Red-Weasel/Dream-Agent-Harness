"""Native file and shell tools, including Dream's enforced run_bash executor.

Backends can expose these directly or through Dream MCP. Provider-owned Bash must
not inherit the native executor's containment evidence.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from claude_agent_sdk import tool

from . import mirror
from .context import ctx, err, ok

_MAX_READ = 200_000
_TAIL_READ = 48_000    # DREAM-536: bytes of a flooding command's ENDING kept beside its first _MAX_READ
_BASH_TIMEOUT = 1800   # seconds; the owner, 2026-10-11 (was 120)


def _resolve(raw: str) -> Path:
    """Relative paths live in the session workspace; absolute paths pass through."""
    return (ctx().workspace / Path(raw).expanduser()).resolve()


@tool(
    "read_file",
    "Read text or PDF/DOCX/XLSX/PPTX extracts. Images: metadata; ZIP/TAR: listings. "
    "No OCR, macros or transcription. To read LINES, use start_line and line_count (the "
    "first 200 lines: start_line=1, line_count=200). offset and limit count CHARACTERS, "
    "never lines: limit=200 returns 200 characters. Use query for keyword excerpts with "
    "source locations. Defaults: 12000 characters, 10 PDF pages. Follow offset hints for "
    "more. No approval needed.",
    {"type": "object", "properties": {
        "path": {"type": "string"},
        "offset": {"type": "integer", "minimum": 0, "description": "A position in CHARACTERS, not a line number; default 0. For lines: start_line."},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50000, "description": "A number of CHARACTERS, not lines; default 12000. For lines: line_count."},
        "start_line": {"type": "integer", "minimum": 1, "description": "First LINE to read, 1-based; default 1."},
        "line_count": {"type": "integer", "minimum": 1, "maximum": 2000, "description": "Number of LINES to read; default 200."},
        "page_start": {"type": "integer", "minimum": 1, "description": "First PDF page; default 1."},
        "page_count": {"type": "integer", "minimum": 1, "maximum": 50, "description": "PDF page count; default 10."},
        "sheet": {"type": "string", "description": "Exact XLSX sheet; default up to 50."},
        "query": {"type": "string", "maxLength": 256, "description": "Keywords within selected extraction; omit for full text."},
    }, "required": ["path"]},
)
async def read_file(args: dict[str, Any]) -> dict[str, Any]:
    from ..files import read_document
    from ..core.read_effects import note_read_failure
    from .context import in_thread

    raw = args.get("path")
    if not isinstance(raw, str) or not raw:
        note_read_failure(read_file.handler, 'invalid_path')
        return err("read_file needs a 'path' argument.")
    plain_text_lines = False
    try:
        p = _resolve(raw)
        if not p.is_file():
            note_read_failure(read_file.handler, 'missing_file')
            return err(f"No file at {p}")
        if 'start_line' in args or 'line_count' in args:
            plain_text_lines = True
            return ok(await in_thread(_read_lines, p, int(args.get('start_line') or 1), int(args.get('line_count') or 200)))
        options = {key: args[key] for key in ('offset', 'limit', 'page_start', 'page_count', 'sheet', 'query') if key in args}
        text = await in_thread(read_document, p, workspace=ctx().workspace, **options)
        limit = args.get('limit')
        if isinstance(limit, int) and limit < 1000:
            text += (f"\n[read_file: limit is in CHARACTERS — this returned {limit} characters. "
                     "For lines, call read_file with start_line and line_count.]")
        return ok(text)
    except Exception as e:
        if plain_text_lines:
            note_read_failure(read_file.handler, 'plain_text_lines')
        return err(f"Could not read {raw}: {type(e).__name__}: {e}")


# What ends a line for str.splitlines once CR and CRLF have been read as LF (DREAM-585).
_LINE_END = re.compile('[\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]')


def _read_lines(p, start_line: int, line_count: int) -> str:
    """Lines [start_line, start_line + line_count) of a text file, 1-based, with a hint that
    says where the block sits and where the next one starts."""
    # DREAM-571: read the lines that are shown, not the whole file into a list of all its lines (twenty lines of
    # a 1 GiB log decoded and split the whole log). The rest is only counted, a megabyte at a time.
    # DREAM-582: the same lines as before -- CRLF and a bare CR read as a line end (and come back as LF), and
    # the Unicode separators end a line too -- but taken a line at a time, never as one list of the whole file.
    start = max(1, start_line)
    wanted = start + max(1, line_count) - 1
    # DREAM-585: a megabyte of text at a time. A line outside the range is only counted, never held: one huge
    # line further down the file used to be loaded whole to return a few lines above it.
    kept: list[str] = []
    piece: list[str] = []          # the parts so far of a wanted line that spans chunks
    total = 0                      # lines that have ended
    open_line = False
    with open(p, 'r', encoding='utf-8', errors='replace') as fh:       # universal newlines, as read_text
        while chunk := fh.read(1 << 20):
            at = 0
            for found in _LINE_END.finditer(chunk):
                if start <= total + 1 <= wanted:
                    piece.append(chunk[at:found.end()])
                    kept.append(''.join(piece))
                    piece = []
                total += 1
                at = found.end()
            open_line = at < len(chunk)
            if open_line and start <= total + 1 <= wanted:
                piece.append(chunk[at:])
    if open_line:                  # the last line has no line end
        total += 1
        if start <= total <= wanted:
            kept.append(''.join(piece))
    end = min(total, wanted)
    if start > total:
        return f"[lines {start}-{start} of {total}: past the end of file]"
    body = ''.join(kept)
    if not body.endswith('\n'):
        body += '\n'
    tail = 'end of file' if end >= total else f'next: start_line={end + 1}'
    return body + f"[lines {start}-{end} of {total}; {tail}]"


@tool(
    "write_file",
    "Write (create or overwrite) a text file; `append` adds to its end (write big "
    "files in ~300-line parts). An .html, .svg or .md you write opens in the user's preview panel. "
    "`asset` registers a design deliverable as a version of that asset (see register_assets); omit for support files.",
    {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "content": {"type": "string"},
            "append": {"type": "boolean"},
            "asset": {"type": "string"},
            "group": {"type": "string", "enum": ["Type", "Colors", "Spacing", "Components", "Brand"]},
        },
        "required": ["path", "content"],
    },
)
async def write_file(args: dict[str, Any]) -> dict[str, Any]:
    raw = args.get("path")
    if not raw:
        return err("write_file needs a 'path' argument.")
    from ..core.worker_checkpoints import protected_write
    if protected_write(ctx().workspace, raw):
        return err("Dream checkpoint authority and saved originals cannot be written by file tools.")
    content = args.get("content", "")
    append = args.get("append") is True
    p = _resolve(raw)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        # DREAM-590: the write's locks are taken here, with the event loop running while it waits for another
        # Dream process. Waiting inside the write stopped the window and every other conversation for up to
        # ten seconds. A free lock is taken at once, so nothing changes in the ordinary case.
        from .safe_write import append_text, replace_text, write_turn
        async with write_turn(p):
            if append:
                append_text(p, content)           # under the same locks as any other write
            else:
                # DREAM-567: write_text opened (and so emptied) the file before encoding the content; content
                # that could not be encoded left an existing file empty.
                replace_text(p, str(content), translate_newlines=True)
    except UnicodeEncodeError as e:
        return err(f"content contains a character that cannot be written as UTF-8 (position {e.start}: "
                   f"{e.object[e.start:e.start + 1]!r}), usually a broken \\u escape. Nothing was written.")
    except Exception as e:
        return err(f"{type(e).__name__}: {e}")
    mirror.file_written(p)   # the shown page reloads in the owner's pane (DREAM-104)
    note = (f"Appended {len(content)} chars to {p} (now {p.stat().st_size:,} bytes)" if append
            else f"Wrote {len(content)} chars to {p}")
    asset = str(args.get("asset") or "").strip()
    if asset:
        from .context import in_thread
        from .project import _register

        ws = ctx().workspace.resolve()
        if not p.is_relative_to(ws):
            return ok(note + f"\nNot registered as '{asset}': the file is outside the workspace.")
        rel = str(p.relative_to(ws))
        group = str(args.get("group") or "Brand").strip().title()
        from .project import GROUPS

        if group not in GROUPS:
            return ok(note + f"\nNot registered as '{asset}': group must be one of {', '.join(GROUPS)}.")
        try:
            summary = await in_thread(_register, [{"path": rel, "asset": asset, "group": group,
                                                   "status": "needs-review", "subtitle": "",
                                                   "viewport": None}], ws)
            note += "\n" + summary
        except Exception as e:
            note += f"\nWritten, but not registered as '{asset}': {type(e).__name__}: {e}"
    return ok(note)


@tool(
    "list_dir",
    "List the entries in a directory. No approval needed.",
    {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
)
async def list_dir(args: dict[str, Any]) -> dict[str, Any]:
    raw = args.get("path")
    if not raw:
        return err("list_dir needs a 'path' argument.")
    p = _resolve(raw)
    if not p.is_dir():
        return err(f"Not a directory: {p}")
    entries = sorted(f"{e.name}{'/' if e.is_dir() else ''}" for e in p.iterdir())
    return ok("\n".join(entries) or "(empty)")


_SECRET_HINTS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "AUTH", "SESSION")

# Variables a shell genuinely needs, kept even if their name trips the hints above.
_ENV_KEEP = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TERM", "TMPDIR", "PWD"}


def _scrubbed_env() -> dict[str, str]:
    """Compatibility helper: fixed ordinary variables, never a secret denylist."""
    from ..core.execution import minimal_environment
    return minimal_environment(inherit=("EDITOR", "DREAM_MONITOR"))


# Redirections that throw stderr away. A command that hides its own errors and then
# prints nothing is indistinguishable from one that succeeded quietly — and that
# ambiguity is what a small model gets stuck on.
_SUPPRESSED_RE = re.compile(r"2\s*>\s*(?:/dev/null|&\s*1\s*>\s*/dev/null)|2>&-")


def _describe_run(command: str, rc: int, text: str) -> str:
    """Say what happened, not just what was printed.

    Observed failure (2026-08-24): a model ran ``cat /etc/firmware 2>/dev/null`` —
    a path that does not exist — got back ``(exit 0)`` and an empty line, and had no
    way to tell that from a command that worked and had nothing to say. It re-ran the
    identical command five times before the loop guard stopped the turn.

    A tool result is the model's only sense organ. When it carries no information,
    saying so explicitly — and naming the reason the information is missing — is what
    lets the model change approach instead of repeating itself.
    """
    body = text if text.strip() else ""
    head = f"(exit {rc})"
    if body:
        return f"{head}\n{body}" if rc == 0 else (
            f"{head} — FAILED\n{body}\nThe command returned a non-zero exit status. "
            f"Read the output above before retrying; running it again unchanged will "
            f"fail the same way.")

    # Nothing was printed. Explain the silence.
    notes: list[str] = []
    if _SUPPRESSED_RE.search(command):
        notes.append(
            "Your command sent stderr to /dev/null, so any error it hit was thrown "
            "away before Dream saw it. Re-run WITHOUT the '2>/dev/null' to find out "
            "what actually happened — a missing path, a directory where a file was "
            "expected, or a permission denial all look like this.")
    if rc == 0:
        notes.append("Exit 0 with no output usually means the command genuinely had "
                     "nothing to report — the file was empty, the search matched "
                     "nothing, or the tool is silent on success.")
    else:
        notes.append(f"It failed (exit {rc}) and printed nothing, which usually means "
                     f"the error went to a stream that was discarded.")
    notes.append("Do NOT repeat this exact command — it will return exactly this "
                 "again. Change the command or verify your assumption another way "
                 "(e.g. `ls -la <path>` to check something exists and what type it is).")
    return f"{head} — no output.\n" + "\n".join(notes)


@tool(
    "run_bash",
    "Run a bash command and return its combined stdout/stderr (asks for approval in Ask and Accept "
    "edits, runs without asking in Auto; read with read_file/list_dir/grep instead). There is no "
    "sandbox: the command runs on this computer, in the workspace, with the user's normal access, "
    "network and local services included. Installed skills' script folders are at $UA_SKILLS. "
    "Avoid '2>/dev/null': it hides why a command did nothing.",
    {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
)
async def run_bash(args: dict[str, Any]) -> dict[str, Any]:
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        return err("run_bash needs a 'command' argument.")
    from ..core.execution import ExecutionUnavailable
    mark = mirror.shell_mark()   # images modified from here on were written by this call (DREAM-111)
    try:
        from ..core.execution import current_execution, execute_bash
        result, _ = await execute_bash(
            command, current_execution(ctx().workspace), timeout=_BASH_TIMEOUT, max_output=_MAX_READ,
            keep_tail=_TAIL_READ)
    except ExecutionUnavailable as e:
        return err(f"{type(e).__name__}: {e}\n"
                   "Execution prerequisite unavailable. Rewriting the command will not resolve "
                   "this failure; report the prerequisite issue and await an environment change.")
    except Exception as e:
        return err(f"{type(e).__name__}: {e}")
    # A script that rewrote the page the owner is watching reloads it (DREAM-104, one
    # stat); the newest image the call wrote shows in the owner's pane (DREAM-111).
    await mirror.after_shell(mark)
    text = result.output.decode("utf-8", "replace")
    if result.truncated and b"bytes of output omitted here; the start and the end are kept" not in result.output:
        text += "\n[...truncated]"      # cut at its end; with the ending kept, the line in the gap says so
    if result.timed_out:
        return err(f"Command timed out (limit {_BASH_TIMEOUT}s or scope expiry); "
                   f"owned processes terminated and reaped.\n{text}")
    # No per-result containment label: since 2026-10-11 every command is uncontained, the description says so once,
    # and "explicitly approved" was false in Auto, which never asks.
    description = _describe_run(command, result.returncode, text)
    return err(description) if result.returncode != 0 else ok(description)


from .files import FILE_TOOLS  # noqa: E402 — after the four above are defined
from .measure_image import measure_image  # noqa: E402 — its own module, so the local backend may defer it
from .visual_check import visual_check  # noqa: E402 — likewise (DREAM-097)
from .project_outline import project_outline  # noqa: E402 — likewise (DREAM-113)

NATIVE_TOOLS = [read_file, write_file, list_dir, run_bash, *FILE_TOOLS, measure_image, visual_check,
                project_outline]
