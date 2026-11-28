"""Model controls for lazy, session-owned, workspace-contained Craft MCP clients."""
import json
from pathlib import Path

from claude_agent_sdk import tool

from ..craft_apps import CraftApps, app_catalog
from .context import ctx, err, ok


def _pool(context, *, create=False, directory=None):
    base = Path(context.workspace).resolve()
    target = base
    if directory is not None and directory != '.':
        if (not isinstance(directory, str) or not directory or len(directory) > 1024
                or '\\' in directory or any(p in {'', '.', '..'} or p.startswith('.') for p in directory.split('/'))):
            raise ValueError('Choose an existing workspace-relative asset directory without hidden paths or aliases.')
        target = base / directory
        if not target.is_dir() or target.resolve() != target or not target.is_relative_to(base):
            raise ValueError('The asset directory must exist inside this workspace without symlink aliases.')
    pool = getattr(context, 'craft_apps', None)
    if pool is not None and getattr(pool, '_dream_parent_workspace', pool.workspace) != base:
        raise ValueError('The workspace changed. Save any pending work and close the previous Craft sessions before discovery in this workspace.')
    if pool is not None and directory is not None and pool.workspace != target:
        raise ValueError('Save and close the current Craft sessions before changing their asset directory.')
    if pool is None and create:
        pool = CraftApps(target)
        pool._dream_parent_workspace = base
        context.craft_apps = pool
    if pool is None:
        raise ValueError('Discover a selected app with craft_tools before calling its native tools.')
    return pool


@tool('craft_apps',
      'List installed Craft creative apps and qualified versions without launching an editor. Ready for discovery is metadata, not a successful native MCP test.',
      {'type': 'object', 'properties': {}, 'additionalProperties': False})
async def craft_apps(args):
    try:
        return ok(json.dumps({'apps': await app_catalog()}, ensure_ascii=False))
    except (OSError, ValueError, RuntimeError):
        return err('Craft installation metadata is unavailable. No editor was launched.')


@tool('craft_tools',
      'Discover one contained headless Craft app\'s tools in pages. Prefer an existing asset directory inside the workspace to avoid repository caches/hard links. Supply tool for its exact schema before craft_call. Close sessions before changing directory; never attaches an existing GUI.',
      {'type': 'object', 'properties': {'app': {'type': 'string', 'maxLength': 32},
          'directory': {'type': 'string', 'maxLength': 1024, 'description': 'Existing workspace-relative asset folder. Omit to reuse the current scope; the first discovery otherwise uses the workspace.'},
          'tool': {'type': 'string', 'maxLength': 256},
          'offset': {'type': 'integer', 'minimum': 0},
          'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50}},
       'required': ['app'], 'additionalProperties': False})
async def craft_tools(args):
    try:
        offset, limit = args.get('offset', 0), args.get('limit', 20)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError('Use a nonnegative offset and a limit from 1 to 50.')
        pool = _pool(ctx(), create=True, directory=args.get('directory'))
        tools = await pool.discover(args['app'])
        if args.get('tool'):
            rows = [entry for entry in tools if entry['name'] == args['tool']]
            if not rows:
                raise ValueError('Use an exact tool name from this app catalog.')
            next_offset = None
        else:
            rows = [{'name': entry['name'], 'description': entry.get('description', '')[:1000]}
                    for entry in tools[offset:offset + limit]]
            next_offset = offset + len(rows) if offset + len(rows) < len(tools) else None
        return ok(json.dumps({'app': args['app'], 'tools': rows, 'total_tools': len(tools),
                              'next_offset': next_offset,
                              'next_step': 'Use craft_tools with tool set to an exact returned name to inspect its schema before calling it.',
                              'directory': str(pool.workspace.relative_to(Path(ctx().workspace).resolve())) or '.',
                              'scope': 'Selected asset directory only. Existing hard links are refused; avoid concurrent host file-tree changes. Native file paths are relative to this directory. Save a separate output and inspect it before reporting completion.'}, ensure_ascii=False))
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        return err(str(exc)[:1600])


@tool('craft_call',
      'Call one previously discovered native Craft tool. May edit or export files in this workspace and holds in-memory document state. Inspect first, save a copy, then verify the actual output. A timeout or uncertain result must not be retried blindly.',
      {'type': 'object', 'properties': {
          'app': {'type': 'string', 'maxLength': 32},
          'tool': {'type': 'string', 'maxLength': 256},
          'arguments': {'type': 'object'}},
       'required': ['app', 'tool', 'arguments'], 'additionalProperties': False})
async def craft_call(args):
    try:
        return await _pool(ctx()).call(args['app'], args['tool'], args['arguments'])
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        return err(str(exc)[:1600])


@tool('craft_close',
      'Close this session\'s selected Craft app, or all its Craft apps when app is omitted. Save edits first: unsaved in-memory changes are discarded. Does not close owner GUI windows.',
      {'type': 'object', 'properties': {'app': {'type': 'string', 'maxLength': 32}},
       'additionalProperties': False})
async def craft_close(args):
    context = ctx()
    pool = getattr(context, 'craft_apps', None)
    if pool is None:
        return ok(json.dumps({'closed': []}))
    try:
        result = await pool.close(args.get('app'))
        if args.get('app') is None:
            context.craft_apps = None
        return ok(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, RuntimeError) as exc:
        return err(str(exc)[:1600])


CRAFT_TOOLS = [craft_apps, craft_tools, craft_call, craft_close]
