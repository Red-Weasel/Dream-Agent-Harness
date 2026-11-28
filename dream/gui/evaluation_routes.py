"""Owner-only live evaluations, scoped to the current workspace and conversation."""
from pathlib import Path
import json
import sqlite3

from starlette.responses import JSONResponse
from starlette.routing import Route

from ..missions import MissionConflict, MissionError

MAX_REQUEST_BYTES = 128 * 1024
_READS = frozenset({'catalog', 'runs', 'status', 'compare', 'adoption'})
_WRITES = frozenset({'preview', 'start', 'control', 'adopt', 'rollback'})


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise MissionError('Duplicate request fields are not allowed.')
        result[key] = value
    return result


def _nonfinite(value):
    raise MissionError('Request numbers must be finite.')


def routes(server, *, service_factory=None):
    async def endpoint(request):
        headers = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}

        def reply(value, status=200):
            return JSONResponse(value, status_code=status, headers=headers)

        if not server._authorized(request):
            return reply({'error': 'unauthorized'}, 401)
        origin = request.headers.get('origin')
        if ((origin is not None and origin.rstrip('/') != str(request.base_url).rstrip('/'))
                or request.headers.get('sec-fetch-site', 'same-origin').lower() not in ('same-origin', 'none')):
            return reply({'error': 'Origin does not match this session.'}, 403)
        action = request.url.path.rsplit('/', 1)[-1]
        read = action in _READS
        if request.method != ('GET' if read else 'POST'):
            return reply({'error': 'This operation requires ' + ('GET.' if read else 'POST.')}, 405)
        dispatched = False
        try:
            workspace = server._workspace()
            session_id = getattr(server, '_session', {}).get('session_id')
            if workspace is None or not isinstance(session_id, str) or not session_id:
                raise MissionError('Choose a workspace and conversation first.')
            workspace = str(Path(workspace).expanduser().resolve())

            def guard():
                current = server._workspace()
                if (current is None or str(Path(current).expanduser().resolve()) != workspace
                        or getattr(server, '_session', {}).get('session_id') != session_id):
                    raise MissionConflict('Workspace or conversation changed. Refresh Lucid before continuing.')

            if read:
                if any(len(request.query_params.getlist(key)) != 1 for key in request.query_params):
                    raise MissionError('Duplicate query fields are not allowed.')
                payload = dict(request.query_params)
            else:
                if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
                    raise MissionError('Evaluation requests require application/json.')
                raw = bytearray()
                async for chunk in request.stream():
                    raw.extend(chunk)
                    if len(raw) > MAX_REQUEST_BYTES:
                        return reply({'error': 'Evaluation request exceeds the size limit.'}, 413)
                payload = json.loads(raw, object_pairs_hook=_pairs, parse_constant=_nonfinite)
                if not isinstance(payload, dict):
                    raise MissionError('Expected an evaluation request object.')
            if not isinstance(payload.get('workspace'), str) or not isinstance(payload.get('session_id'), str):
                raise MissionError('Workspace and conversation identity are required.')
            if payload.pop('workspace') != workspace or payload.pop('session_id') != session_id:
                raise MissionConflict('Workspace or conversation changed. Refresh Lucid before continuing.')
            guard()
            service = getattr(server, '_evaluations', None)
            if service is None:
                if service_factory is None:
                    from ..evaluations import EvaluationsService
                    service = EvaluationsService()
                else:
                    service = service_factory()
                server._evaluations = service
            if action in {'adoption', 'adopt', 'rollback'}:
                from ..improvement_adoption import dispatch as guidance_dispatch
                result = await guidance_dispatch(server, service, action, payload,
                    workspace=workspace, session_id=session_id, guard=guard)
            else:
                if action == 'preview' and payload.get('suite_id') == 'improvement-files-v1':
                    from ..improvement_store import AdoptionStore
                    store = getattr(server, '_improvement_store', None)
                    if store is None:
                        store = AdoptionStore()
                        server._improvement_store = store
                    service.adoption_store = store
                result = await service.dispatch(action, payload, workspace=workspace,
                                                session_id=session_id, guard=guard)
            dispatched = not read
            guard()
            if not isinstance(result, dict):
                raise TypeError('Invalid evaluation service response')
            return reply({**result, 'workspace': workspace, 'session_id': session_id})
        except MissionConflict as exc:
            if dispatched:
                return reply({'error': 'The request was accepted in the previous conversation. '
                                      'Inspect its run before retrying.', 'accepted': True}, 409)
            return reply({'error': str(exc)}, 409)
        except MissionError as exc:
            return reply({'error': str(exc)}, 400)
        except (ValueError, TypeError, UnicodeError, RecursionError):
            return reply({'error': 'Invalid evaluation request.'}, 400)
        except (OSError, sqlite3.Error):
            return reply({'error': 'Evaluation storage is unavailable. Inspect the run before retrying.'}, 503)

    return [Route('/api/evaluations/' + action, endpoint, methods=['GET', 'POST'])
            for action in sorted(_READS | _WRITES)]
