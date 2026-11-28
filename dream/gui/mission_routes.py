"""Authenticated identity-bound mission planning API; no execution endpoints."""
import inspect
import json
from pathlib import Path
import sqlite3

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..missions import MissionConflict, MissionError, MissionService

MAX_REQUEST_BYTES = 40000


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise MissionError('Duplicate JSON fields are not allowed.')
        value[key] = item
    return value


def _constant(value):
    raise MissionError('JSON numbers must be finite.')


def routes(server, recovery_provider=None, *, db_path=None):
    async def endpoint(request):
        headers = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}

        def response(data, code=200):
            return JSONResponse(data, status_code=code, headers=headers)

        if not server._authorized(request):
            return response({'error': 'unauthorized'}, 401)
        origin = request.headers.get('origin')
        if ((origin is not None and origin.rstrip('/') != str(request.base_url).rstrip('/'))
                or request.headers.get('sec-fetch-site', 'same-origin').lower() not in ('same-origin', 'none')):
            return response({'error': 'Origin does not match this session.'}, 403)
        action = request.path_params['action']
        method = {'list': 'GET', 'detail': 'GET', 'create': 'POST', 'update': 'POST',
                  'task_add': 'POST', 'task_link': 'POST', 'task_update': 'POST',
                  'task_order': 'POST', 'handoff': 'POST'}.get(action)
        if method is None:
            return response({'error': 'Unknown mission operation.'}, 404)
        if request.method != method:
            return response({'error': f'This operation requires {method}.'}, 405)
        committed = False
        try:
            workspace = server._workspace()
            if workspace is None:
                raise MissionError('Choose a workspace first.')
            workspace = str(Path(workspace).expanduser().resolve())
            session = getattr(server, '_session', {})
            session_id = session.get('session_id') or ''
            if not isinstance(session_id, str):
                raise MissionError('Session identity unavailable.')

            def guard():
                current = server._workspace()
                if (current is None or str(Path(current).expanduser().resolve()) != workspace
                        or (getattr(server, '_session', {}).get('session_id') or '') != session_id):
                    raise MissionConflict('Workspace or conversation changed. Refresh Lucid before continuing.')

            if method == 'POST':
                content_type = request.headers.get('content-type', '').split(';')[0].strip().lower()
                if content_type != 'application/json':
                    raise MissionError('Mission requests require application/json.')
                raw = bytearray()
                async for chunk in request.stream():
                    raw.extend(chunk)
                    if len(raw) > MAX_REQUEST_BYTES:
                        return response({'error': 'Mission request exceeds the size limit.'}, 413)
                payload = json.loads(raw, object_pairs_hook=_object, parse_constant=_constant)
                if not isinstance(payload, dict):
                    raise MissionError('Expected a mission request object.')
            else:
                if any(len(request.query_params.getlist(key)) != 1 for key in request.query_params):
                    raise MissionError('Duplicate query fields are not allowed.')
                payload = dict(request.query_params)
            if not isinstance(payload.get('workspace'), str) or not isinstance(payload.get('session_id'), str):
                raise MissionError('Workspace and conversation identity are required.')
            if payload.pop('workspace') != workspace or payload.pop('session_id') != session_id:
                raise MissionConflict('Workspace or conversation changed. Refresh Lucid before continuing.')
            service = MissionService(workspace, db_path)
            identity = {'workspace': workspace, 'session_id': session_id}
            guard()

            async def recoveries_view():
                if recovery_provider is None:
                    return [], False
                try:
                    records = await run_in_threadpool(recovery_provider, Path(workspace))
                    if inspect.isawaitable(records):
                        records = await records
                    if not isinstance(records, list) or len(records) > 30:
                        return [], False
                    return records, True
                except (OSError, ValueError, TypeError, sqlite3.Error):
                    return [], False

            if action in ('list', 'detail', 'handoff'):
                allowed = {'list': set(), 'detail': {'mission_id'},
                           'handoff': {'mission_id', 'expected_revision'}}[action]
                if set(payload) != allowed:
                    raise MissionError('Unexpected or missing mission fields.')
            if action == 'list':
                missions = await run_in_threadpool(service.list)
                recoveries, available = await recoveries_view()
                result = {**identity, 'missions': missions, 'recoveries': recoveries,
                          'recovery_available': available}
            elif action == 'detail':
                mission = await run_in_threadpool(service.detail, payload['mission_id'])
                result = {**identity, 'mission': mission}
            elif action == 'handoff':
                recoveries, available = await recoveries_view()
                guard()
                result = {**identity, **await run_in_threadpool(service.handoff,
                          payload['mission_id'], payload['expected_revision'])}
                lines = ['\n\nWorkspace recovery inspection (these runs are not automatically linked to this mission):']
                if not available:
                    lines.append('Recovery records are unavailable; inspect them before execution.')
                elif not recoveries:
                    lines.append('No matching saved runs were found in the bounded workspace scan.')
                recovery_chars = sum(len(line) + 1 for line in lines)
                for index, record in enumerate(recoveries):
                    if not isinstance(record, dict):
                        continue
                    line = ' | '.join(f'{key}: {str(record.get(key, "unknown"))[:200]}'
                                      for key in ('run_id', 'status', 'ownership', 'continuation',
                                                  'requires_reconciliation'))
                    if recovery_chars + len(line) > 11500:
                        lines.append(f'{len(recoveries) - index} additional recovery records omitted from this brief; '
                                     'inspect the workspace recovery list before resuming any run.')
                        break
                    lines.append(line)
                    recovery_chars += len(line) + 1
                lines.append('Inspect the saved goal and reconcile uncertain effects before any resume. '
                             'This brief starts no work and replays no tools.')
                result['text'] += '\n'.join(lines)
            else:
                mission = await run_in_threadpool(service.mutate, action, payload, guard)
                committed = True
                result = {**identity, 'mission': mission}
            guard()
            return response(result)
        except MissionConflict as exc:
            if committed:
                return response({'error': 'Saved in the previous workspace or conversation. '
                                 'Refresh there before retrying.', 'saved': True}, 409)
            return response({'error': str(exc)}, 409)
        except MissionError as exc:
            return response({'error': str(exc)}, 400)
        except (ValueError, TypeError, UnicodeError, RecursionError):
            return response({'error': 'Invalid mission request.'}, 400)
        except (OSError, sqlite3.Error):
            return response({'error': 'Mission storage is unavailable. Refresh before retrying.'}, 503)
    return [Route('/api/missions/{action}', endpoint, methods=['GET', 'POST'])]
