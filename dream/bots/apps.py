"""Connected Apps owner controls, using Dream's extension settings and trust gates.

Configuration and source review never connect to a server or import plugin code.
New MCP entries are saved disabled; selected bot Engines connect on their next turn.
"""
from __future__ import annotations

import fcntl
import asyncio
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
from urllib.parse import urlsplit

from .. import config, extensions, plugins
from ..mcp_client import load_config, parse_config_document
from ..mcp_limits import MAX_CONFIG_BYTES
from ..projects.workspace import _directory

MAX_CONFIG = MAX_CONFIG_BYTES


def _configured(mcp_path=None):
    """Metadata for every configured server, including disabled plugin children."""
    plugins.load()
    own, _ = load_config(config.MCP_CONFIG_PATH if mcp_path is None else mcp_path)
    found, seen = [], set()
    catalogs = [(own, None)]
    for plugin in plugins.loaded():
        rows, _ = load_config(plugin.path / "mcp.json")
        catalogs.append((rows, plugin))
    for rows, plugin in catalogs:
        for row in rows:
            key = extensions.extension_id("mcp", row["name"])
            if key in seen:
                continue  # Same precedence as Settings: root first, then plugins.
            seen.add(key)
            found.append((row, plugin))
    return found


def _modules(plugin):
    paths = []
    for directory in (plugin.path / "tools", plugin.path / "sleepwalk"):
        paths.extend(path for path in sorted(directory.glob("*.py")) if not path.name.startswith("_"))
    return paths


def _needs_review(plugin):
    return any(extensions.module_status(path, plugin.name)["trust_state"] != "trusted" for path in _modules(plugin))


def _server_row(spec, plugin, overrides):
    identifier = extensions.extension_id("mcp", spec["name"])
    parent = extensions.extension_id("plugin", plugin.name) if plugin else None
    configured = overrides.get(identifier, True)
    on = extensions.is_enabled(identifier, parent=parent)
    if spec.get("url"):
        host = urlsplit(spec["url"]).hostname or "remote server"
        transport = "sse" if spec.get("transport") == "sse" else "http"
        about = ("SSE MCP · " if transport == "sse" else "HTTP MCP · ") + host[:80]
    else:
        executable = Path(str(spec.get("command", ""))).name
        about = executable[:80] if re.fullmatch(r"[A-Za-z0-9_.+-]+", executable) else "Local MCP command"
        transport = "stdio"
    from ..mcp_registry import revision
    secret = bool(spec.get('oauth_ref') or spec.get('credential_ref') or spec.get('headers') or spec.get('env') or spec.get('inherit_env'))
    return {"connection_id": spec.get('connection_id', revision(spec)[:32]), "revision": revision(spec),
            "editable": plugin is None, "deletable": plugin is None, "credential_configured": secret,
            "id": spec["name"], "setting_id": identifier, "name": spec["name"], "about": about,
            "state": "on" if on else "off", "on": on, "configured": configured,
            "parent": plugin.name if plugin else None, "parent_id": parent, "transport": transport,
            "connection": "not-tested", "auth": "oauth" if spec.get('oauth_ref') else "keyring" if spec.get("credential_ref") else "legacy" if secret else "none",
            "reason": "Enable the parent plugin first." if configured and plugin and not plugin.enabled else ""}


def listing():
    configured = _configured()
    try:
        overrides = extensions.settings()["overrides"]
    except extensions.SettingsError:
        overrides = {}  # Effective checks still deny; mutations preserve the damaged file.
    rows = [_server_row(spec, plugin, overrides) for spec, plugin in configured]
    plugin_rows = []
    for plugin in plugins.loaded():
        needs = _needs_review(plugin)
        plugin_rows.append({"id": plugin.name, "setting_id": extensions.extension_id("plugin", plugin.name),
            "name": plugin.name, "about": plugin.description[:120], "review": "needs" if needs else "reviewed",
            "on": plugin.enabled, "reason": "Review the current Python source before enabling." if needs else ""})
    from .google_connections import catalog, setup_guide
    return {"servers": rows, "plugins": plugin_rows,
            "catalog": [{**row, "guide": setup_guide(row["id"])} for row in catalog()]}


def _bool(value):
    if type(value) is not bool:
        raise ValueError("Choose an explicit enabled or disabled value.")


def set_server(identifier, enabled):
    _bool(enabled)
    configured = _configured()
    match = next(((spec, plugin) for spec, plugin in configured if spec["name"] == identifier), None)
    if match is None:
        raise ValueError("That MCP server is no longer configured.")
    spec, plugin = match
    extensions.set_enabled(extensions.extension_id("mcp", spec["name"]), enabled)
    row = _server_row(spec, plugin, extensions.settings()["overrides"])
    return {"server": row, "affected": [row["id"]]}


def _plugin(identifier):
    plugins.load()
    plugin = next((row for row in plugins.loaded() if row.name == identifier), None)
    if plugin is None:
        raise ValueError("That plugin is no longer installed.")
    return plugin


def set_plugin(identifier, enabled):
    _bool(enabled)
    plugin = _plugin(identifier)
    if enabled and _needs_review(plugin):
        raise ValueError("Review and approve this plugin's current Python source before enabling it.")
    extensions.set_enabled(extensions.extension_id("plugin", plugin.name), enabled)
    snapshot = listing()
    return {"plugin": next(row for row in snapshot["plugins"] if row["id"] == identifier),
            "affected": [row["id"] for row in snapshot["servers"] if row["parent"] == identifier]}


def review_plugin(identifier):
    plugin = _plugin(identifier)
    modules = []
    for path in _modules(plugin):
        module_id = extensions.tool_module_id(path, plugin.name)
        source = extensions.review_module(module_id)
        modules.append({"id": module_id, "name": path.relative_to(plugin.path).as_posix(),
                        "source": source["source"], "sha256": source["sha256"],
                        "trust_state": extensions.module_status(path, plugin.name)["trust_state"]})
    return {"id": plugin.name, "name": plugin.name, "modules": modules,
            "message": "Review this source before approving. Approved Python runs as trusted host code."}


def approve_plugin(identifier, hashes):
    if not isinstance(hashes, dict):
        raise ValueError("Approve the hashes from the source review.")
    review = review_plugin(identifier)
    expected = {row["id"]: row["sha256"] for row in review["modules"]}
    if hashes != expected:
        raise ValueError("Plugin source changed since review. Open its source again before approving.")
    # The existing service verifies the current source again for every approval.
    # A concurrent change can leave an unchanged module approved, but never enable
    # an unreviewed changed module: set_plugin rechecks the complete current set.
    for module_id, digest in hashes.items():
        extensions.trust_module(module_id, digest)
    return set_plugin(identifier, True)


def _spec(name, command_or_url):
    if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name)
            or "__" in name or name.casefold() in {config.MCP_SERVER_NAME.casefold(), "mcp", "blender"}):
        raise ValueError("Use an unreserved MCP name: letters, numbers, hyphens or single underscores.")
    if (not isinstance(command_or_url, str) or not command_or_url.strip() or len(command_or_url) > 4096
            or any(ord(c) < 32 or ord(c) == 127 for c in command_or_url)):
        raise ValueError("Enter one MCP command or HTTP URL, without control characters.")
    value = command_or_url.strip()
    if "://" in value:
        try:
            url = urlsplit(value)
            local = url.hostname == "localhost"
            try:
                local = local or ipaddress.ip_address(url.hostname or "").is_loopback
            except ValueError:
                pass
            if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                    or url.password is not None or url.fragment or any(c.isspace() for c in value)
                    or (url.scheme == "http" and not local)):
                raise ValueError
            _ = url.port
        except ValueError:
            raise ValueError("Use HTTPS (or loopback HTTP), without embedded credentials or a fragment.") from None
        return {"name": name, "transport": "http", "url": value}
    try:
        parser = shlex.shlex(value, posix=True, punctuation_chars=";&|<>")
        parser.whitespace_split = True
        parser.commenters = ""
        argv = list(parser)
        if not argv or not argv[0].strip() or any(token and all(c in ";&|<>" for c in token) for token in argv):
            raise ValueError
    except ValueError:
        raise ValueError("Enter one executable and its arguments; shell operators are not supported.") from None
    return {"name": name, "command": argv[0], "args": argv[1:]}


def _raw_at(fd, name):
    try:
        child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return {"servers": []}
    with os.fdopen(child, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_CONFIG:
            raise ValueError("MCP settings cannot be safely updated.")
        raw = stream.read(MAX_CONFIG + 1)
    if len(raw) > MAX_CONFIG:
        raise ValueError("MCP settings exceed the size limit.")
    try:
        data = json.loads(raw, object_pairs_hook=extensions._unique_object, parse_constant=extensions._nonfinite)
        if not isinstance(data, dict) or not isinstance(data.get("servers"), list):
            raise ValueError
    except (ValueError, UnicodeError):
        raise ValueError("MCP settings are invalid; repair the existing file before adding a server.") from None
    return data


def add_server(name, command_or_url):
    from ..settings_paths import require_resolved_path
    path = require_resolved_path(config.MCP_CONFIG_PATH, "DREAM_MCP_CONFIG").absolute()
    spec = _spec(name, command_or_url)
    key = extensions.extension_id("mcp", name)
    configured = _configured(path)
    if any(extensions.extension_id("mcp", row["name"]) == key for row, _ in configured):
        raise ValueError("An MCP server with that name already exists.")
    try:
        with _directory(path.parent, create=True) as fd:
            lock = os.open(".bots-mcp.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                           0o600, dir_fd=fd)
            try:
                if not stat.S_ISREG(os.fstat(lock).st_mode):
                    raise ValueError("MCP settings lock is invalid.")
                from ..mcp_registry import acquire_lock
                acquire_lock(lock)
                data = _raw_at(fd, path.name)
                if any(isinstance(row, dict) and str(row.get("name", "")).casefold() == name.casefold()
                       for row in data["servers"]):
                    raise ValueError("An MCP server with that name already exists.")
                data["servers"].append(spec)
                _, warnings = parse_config_document(data)
                if warnings:
                    raise ValueError("MCP settings exceed supported limits or contain an invalid server. "
                                     "The existing file was kept.")
                raw = (json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()
                if len(raw) > MAX_CONFIG:
                    raise ValueError("MCP settings exceed the size limit.")
                # Persist the disabled gate first. A concurrent Engine cannot start
                # the newly published executable before the owner enables it.
                extensions.set_enabled(key, False)
                temporary = ".bots-mcp-" + secrets.token_hex(8)
                child = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
                try:
                    with os.fdopen(child, "wb") as stream:
                        stream.write(raw)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temporary, path.name, src_dir_fd=fd, dst_dir_fd=fd)
                    os.fsync(fd)
                finally:
                    try:
                        os.unlink(temporary, dir_fd=fd)
                    except FileNotFoundError:
                        pass
            finally:
                os.close(lock)
    except OSError:
        raise ValueError("MCP settings could not be safely saved.") from None
    return {"server": _server_row(spec, None, extensions.settings()["overrides"]), "affected": [],
            "message": "Saved disabled. Enable the server and select it for a bot to connect on that bot's next turn."}


def connection_spec(name, transport, target):
    if transport not in ('stdio', 'http', 'sse'):
        raise ValueError('Choose stdio, HTTP, or SSE transport.')
    if transport != 'stdio':
        from .google_connections import reject_google_website
        reject_google_website(target)
    value = _spec(name, target)
    if (transport == 'stdio') != ('command' in value):
        raise ValueError('Connection target must match the selected transport.')
    if transport != 'stdio':
        value['transport'] = transport
    rows, warnings = parse_config_document({'servers': [value]})
    if warnings or not rows:
        raise ValueError('Connection configuration is invalid.')
    return rows[0]


def _snapshot(identifier, expected_revision, mcp_path=None):
    from ..mcp_registry import revision
    if not isinstance(expected_revision, str) or not expected_revision:
        raise ValueError('Reload connection settings before continuing.')
    for spec, plugin in _configured(mcp_path):
        if spec['name'] == identifier:
            if revision(spec) != expected_revision:
                raise ValueError('Connection changed. Reload settings and try again.')
            return spec, plugin
    raise ValueError('Connection is no longer configured.')


async def snapshot_connection(identifier, expected_revision):
    return (await asyncio.to_thread(_snapshot, identifier, expected_revision))[0]


def _result_row(name, mcp_path=None):
    for spec, plugin in _configured(mcp_path):
        if spec['name'] == name:
            return _server_row(spec, plugin, extensions.settings()['overrides'])
    raise ValueError('Connection changed. Reload settings and try again.')


async def _cleanup_secret(store, bound, reference):
    if not reference:
        return None
    task = asyncio.create_task(store.delete(bound, reference))
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    try:
        task.result()
    except Exception:
        return 'Credential cleanup could not be confirmed. The removed reference is inactive; unlock the system keyring before retrying cleanup.'
    return None


async def add_connection(spec, *, credential=None):
    return await _mutate_connection(None, None, spec, credential=credential)


async def edit_connection(identifier, expected_revision, spec_patch, *, credential=None, clear_credential=False):
    return await _mutate_connection(identifier, expected_revision, spec_patch, credential=credential,
                                    clear_credential=clear_credential)


async def delete_connection(identifier, expected_revision):
    return await _mutate_connection(identifier, expected_revision, {}, delete=True)


async def _oauth_owned(task):
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


async def _mutate_connection(identifier, expected_revision, patch, *, credential=None, clear_credential=False, delete=False):
    from .. import mcp_registry as registry
    from ..settings_paths import require_resolved_path
    mcp_path = require_resolved_path(config.MCP_CONFIG_PATH, "DREAM_MCP_CONFIG").absolute()
    from ..core import app_credentials as credentials
    if type(clear_credential) is not bool or (clear_credential and credential is not None):
        raise ValueError('Choose either replacing or clearing a credential.')
    if not isinstance(patch, dict):
        raise ValueError('Connection configuration is invalid.')
    old = None
    if identifier is not None:
        old, plugin = await asyncio.to_thread(_snapshot, identifier, expected_revision, mcp_path)
        if plugin is not None:
            raise ValueError('Plugin connections are read-only. Change the plugin configuration instead.')
        if patch and patch.get('name') != identifier:
            raise ValueError('Connection names cannot be changed.')
    elif not patch or 'name' not in patch:
        raise ValueError('Choose a connection name.')
    allowed = {'name', 'command', 'args', 'transport', 'url', 'headers', 'env', 'inherit_env'}
    if set(patch) - allowed or patch.get('headers') or patch.get('env') or patch.get('inherit_env'):
        raise ValueError('New credentials belong in the separate credential field.')
    proposed = dict(old) if old is not None and not patch else dict(patch)
    rows, warnings = parse_config_document({'servers': [proposed]})
    if warnings or not rows:
        raise ValueError('Connection configuration is invalid.')
    proposed = rows[0]
    name = proposed['name']
    if identifier is None:
        existing = await asyncio.to_thread(_configured, mcp_path)
        if any(row['name'].casefold() == name.casefold() for row, _ in existing):
            raise ValueError('An MCP server with that name already exists.')
    old_reference = old.get('credential_ref') if old is not None else None
    old_binding = credentials.binding(old._origin.canonical, old) if old_reference else None
    endpoint_changed = old is not None and (old.get('transport', 'stdio'), old.get('url')) != (
        proposed.get('transport', 'stdio'), proposed.get('url'))
    if endpoint_changed and (old_reference or old.get('headers')) and credential is None and not clear_credential:
        raise ValueError('Changing the endpoint requires replacing or explicitly clearing its credential.')
    proposed['connection_id'] = dict.get(old, 'connection_id') if old is not None else None
    proposed['connection_id'] = proposed['connection_id'] or secrets.token_hex(16)
    proposed['revision'] = secrets.token_hex(16)
    old_oauth = old.get('oauth_ref') if old is not None else None
    # Every settings edit creates a new bound identity. It cannot inherit a
    # grant for the preceding revision, even if its endpoint is unchanged.
    proposed.pop('oauth_ref', None)
    if clear_credential or credential is not None:
        proposed.pop('credential_ref', None)
        proposed.pop('headers', None)
        if clear_credential:
            proposed.pop('env', None)
            proposed.pop('inherit_env', None)
    elif old_reference:
        proposed['credential_ref'] = old_reference
    if (old is not None and not endpoint_changed and old.get('headers')
            and credential is None and not clear_credential):
        proposed['headers'] = dict(old['headers'])
    store = credentials.default_store()
    staged_ref = None
    staged_binding = None
    if credential is not None:
        if proposed.get('transport') not in ('http', 'sse'):
            raise ValueError('Stored authentication headers require HTTP or SSE.')
    oauth_store = None
    if old_oauth:
        from ..core.app_oauth_runtime import default_grant_store
        oauth_store = default_grant_store()
        try:
            await _oauth_owned(asyncio.create_task(oauth_store.fence(old_oauth, missing_ok=True)))
        except Exception:
            raise ValueError('App access could not be revoked. Settings were kept; resolve authorization storage and retry.') from None
    if credential is not None:
        staged_ref = secrets.token_hex(16)
        staged_binding = credentials.binding(mcp_path, proposed)
        value = credentials.envelope(staged_binding, staged_ref, credential)
        try:
            await store.write(staged_binding, staged_ref, value)
        except BaseException as error:
            warning = await _cleanup_secret(store, staged_binding, staged_ref)
            if isinstance(error, asyncio.CancelledError):
                raise
            raise credentials.CredentialError('Credential could not be stored; configuration was not published.' +
                                              (' ' + warning if warning else '')) from None
        proposed['credential_ref'] = staged_ref
    def transform(document):
        entries = document['servers']
        affected = sorted({row['name'] for row in entries if isinstance(row, dict) and isinstance(row.get('name'), str)} | {name})
        if old is not None:
            current, plugin = _snapshot(identifier, expected_revision, mcp_path)
            if plugin is not None:
                raise ValueError('Plugin connections are read-only.')
            index = next((i for i, row in enumerate(entries) if isinstance(row, dict) and row.get('name') == identifier), None)
            if index is None or registry.digest(registry.effective(entries[index])) != current._origin.entry:
                raise ValueError('Connection changed. Reload settings and try again.')
            if delete:
                entries.pop(index)
            else:
                entries[index] = proposed
        else:
            if any(isinstance(row, dict) and str(row.get('name', '')).casefold() == name.casefold() for row in entries):
                raise ValueError('An MCP server with that name already exists.')
            if any(row['name'].casefold() == name.casefold() for row, _ in _configured(mcp_path)):
                raise ValueError('An MCP server with that name already exists.')
            entries.append(proposed)
            extensions.set_enabled(extensions.extension_id('mcp', name), False)
        return {'id': name, 'removed': True, 'affected': affected} if delete else {
            'affected': affected, 'message': 'Connection saved. Verify it before use.'}
    try:
        result, cancelled = await registry.publish_async(mcp_path, transform)
    except BaseException as error:
        if isinstance(error, registry.PublicationUncertain):
            raise
        warning = await _cleanup_secret(store, staged_binding, staged_ref)
        if warning and not isinstance(error, asyncio.CancelledError):
            raise ValueError('Connection was not published. ' + warning) from None
        raise
    # Publication is already committed. Response enrichment cannot turn it into
    # an ordinary validation failure: the host must still retire old sessions.
    try:
        retired = old_reference if (delete or old_reference != proposed.get('credential_ref')) else None
        warning = await _cleanup_secret(store, old_binding, retired)
        if warning:
            result['cleanup_warning'] = ' '.join(filter(None, (result.get('cleanup_warning'), warning)))
        if oauth_store is not None:
            try:
                await _oauth_owned(asyncio.create_task(oauth_store.cleanup()))
            except Exception:
                warning = 'Access was revoked, but stored token cleanup is incomplete. Resolve the system keyring before retrying cleanup.'
                result['cleanup_warning'] = ' '.join(filter(None, (result.get('cleanup_warning'), warning)))
        if not delete:
            result['server'] = await asyncio.to_thread(_result_row, name, mcp_path)
            if old_oauth:
                result['message'] += ' Previous app authorization was revoked.'
                if credential is None:
                    result['message'] += ' Sign in again to authorize this connection.'
            if clear_credential:
                result['message'] += ' Stored authentication headers and legacy environment overrides were cleared.'
            if patch and old is not None and ('command' in patch) and (old.get('env') or old.get('inherit_env')):
                result['message'] += ' Previous environment settings were cleared for the replacement command.'
    except Exception:
        warning = result.get('cleanup_warning')
        raise registry.PublicationUncertain(
            'Connection settings were saved, but current details could not be read. Reload settings before retrying.'
            + (' ' + warning if warning else '')) from None

    if cancelled:
        raise asyncio.CancelledError
    return result


async def set_connection_enabled(identifier, expected_revision, enabled):
    """Compare and toggle under the registry lock; name reuse cannot inherit an enable."""
    from ..mcp_registry import publish_async, PublicationUncertain
    _bool(enabled)
    def transform(document):
        spec, plugin = _snapshot(identifier, expected_revision)
        key = extensions.extension_id('mcp', spec['name'])
        try:
            extensions.set_enabled(key, enabled)
            return {'server': _server_row(spec, plugin, extensions.settings()['overrides']),
                    'affected': [spec['name']]}
        except Exception:
            # set_enabled can itself fail during durability/response work after
            # its atomic replacement. Preserve the host's reconciliation path.
            raise PublicationUncertain(
                'Connection settings may have changed, but current details could not be read. Reload settings before retrying.') from None
    result, cancelled = await publish_async(config.MCP_CONFIG_PATH, transform, write=False)
    if cancelled:
        raise asyncio.CancelledError
    return result
