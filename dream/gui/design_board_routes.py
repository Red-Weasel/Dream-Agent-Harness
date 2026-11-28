"""Authenticated, bounded design-board API for the active Studio workspace."""
import json

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .design_board import BoardBusy, BoardConflict, BoardError, DesignBoardStore, MAX_DOCUMENT_BYTES

MAX_REQUEST_BYTES = MAX_DOCUMENT_BYTES + 80 * 1024


def _strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BoardError('Duplicate JSON fields are not allowed.')
        result[key] = value
    return result


def _reject_constant(value):
    raise BoardError('JSON numbers must be finite.')


def routes(server, *, store_factory=DesignBoardStore, file_store_factory=None):
    async def bundle_endpoint(request):
        headers = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}
        if not server._authorized(request):
            return JSONResponse({'error': 'unauthorized'}, status_code=401, headers=headers)
        origin = request.headers.get('origin')
        if ((origin is not None and origin.rstrip('/') != str(request.base_url).rstrip('/'))
                or request.headers.get('sec-fetch-site', 'same-origin').lower() not in ('same-origin', 'none')):
            return JSONResponse({'error': 'Origin does not match this session.'}, status_code=403, headers=headers)
        try:
            from .design_board_bundle import export_bundle
            from .design_board_files import BoardFileStore

            workspace = server._workspace()
            if workspace is None:
                raise BoardError('Choose a workspace first.')
            service = store_factory(workspace)
            query = request.query_params
            if set(query) != {'workspace', 'expected_revision'} or any(len(query.getlist(key)) != 1 for key in query):
                raise BoardError('Portable export requires one workspace and saved board revision.')
            if query['workspace'] != str(service.workspace):
                raise BoardConflict('The workspace changed. Reopen the design board.')
            revision_text = query['expected_revision']
            if not revision_text.isascii() or not revision_text.isdecimal() or len(revision_text) > 16:
                raise BoardError('Portable export requires the saved integer board revision.')
            revision = int(revision_text)

            def perform():
                if server._workspace() != workspace:
                    raise BoardConflict('The workspace changed. Reopen the design board.')
                state = service._checked_state(revision)
                if state['board'] is None:
                    raise BoardError('Create or import a design before exporting it.')
                assets = (file_store_factory or BoardFileStore)(workspace)
                result = export_bundle(state['board'], assets)
                service._checked_state(revision)
                return result
            data = await run_in_threadpool(perform)
            if server._workspace() != workspace:
                raise BoardConflict('The workspace changed while exporting. Reopen the design board.')
            return Response(data, media_type='application/zip', headers={**headers,
                            'Content-Disposition': 'attachment; filename="dream-board.dreamboard"'})
        except BoardBusy as exc:
            return JSONResponse({'error': str(exc)}, status_code=503, headers={
                'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', 'Retry-After': '1'})
        except BoardConflict as exc:
            return JSONResponse({'error': str(exc)}, status_code=409, headers=headers)
        except (BoardError, ValueError, TypeError, UnicodeError, RecursionError) as exc:
            return JSONResponse({'error': str(exc)}, status_code=400, headers=headers)
        except OSError:
            return JSONResponse({'error': 'Portable board storage is unavailable; no export was confirmed.'}, status_code=400, headers=headers)

    async def endpoint(request):
        if not server._authorized(request):
            return JSONResponse({'error': 'unauthorized'}, status_code=401)
        origin = request.headers.get('origin')
        if ((origin is not None and origin.rstrip('/') != str(request.base_url).rstrip('/'))
                or request.headers.get('sec-fetch-site', 'same-origin').lower() not in ('same-origin', 'none')):
            return JSONResponse({'error': 'Origin does not match this session.'}, status_code=403)
        try:
            workspace = server._workspace()
            if workspace is None:
                raise BoardError('Choose a workspace first.')
            service = store_factory(workspace)
            if request.method != 'POST':
                result = await run_in_threadpool(service.state)
            else:
                raw = bytearray()
                async for chunk in request.stream():
                    raw.extend(chunk)
                    if len(raw) > MAX_REQUEST_BYTES:
                        return JSONResponse({'error': 'Design request exceeds the size limit.'}, status_code=413)
                payload = json.loads(raw, object_pairs_hook=_strict_object, parse_constant=_reject_constant)
                if not isinstance(payload, dict):
                    raise BoardError('Expected a design request object.')
                supplied_workspace = payload.get('workspace')
                if not isinstance(supplied_workspace, str) or not supplied_workspace.strip():
                    raise BoardError('Each edit requires its workspace.')
                if supplied_workspace != str(service.workspace):
                    raise BoardConflict('The workspace changed. Reopen the design board.')
                action = payload.get('action')
                allowed = {'create': {'template'}, 'save': {'document', 'label'}, 'patch': {'operations'},
                           'undo': set(), 'redo': set(),
                           'import': {'document'}, 'import_preview': {'document'},
                           'review': set(), 'review_keep': set(), 'review_revert': set(),
                           'template_save': {'name', 'target_ids', 'template_id'},
                           'template_insert': {'template_id', 'parent_id'},
                           'template_delete': {'template_id'},
                           'style_save': {'name', 'style', 'template_id'},
                           'style_apply': {'template_id', 'target_ids'},
                           'append_document': {'document'}, 'design_check': {'breakpoint'},
                           'version_save': {'name'}, 'version_compare': {'version_id'},
                           'version_restore': {'version_id'}, 'version_delete': {'version_id'},
                           'component_save': {'name', 'target_id', 'component_id', 'state'},
                           'component_insert': {'component_id', 'parent_id', 'state'},
                           'component_sync': {'target_ids', 'state'}, 'component_detach': {'target_ids'},
                           'source_bind': {'node_id', 'binding'}, 'source_proposal': {'node_id'},
                           'source_history': {'node_id'},
                           'source_restore_proposal': {'node_id', 'backup_sha256'},
                           'source_apply': {'node_id', 'source_sha256', 'confirmed'},
                           'source_restore': {'node_id', 'backup_sha256', 'source_sha256', 'confirmed'}}
                if not isinstance(action, str) or action not in allowed:
                    raise BoardError('Unknown design action.')
                if set(payload) - {'action', 'workspace', 'expected_revision'} - allowed[action]:
                    raise BoardError('Unknown design request field.')
                revision = payload.get('expected_revision')
                if type(revision) is not int:
                    raise BoardError('Each edit requires an integer expected_revision.')

                def mutate():
                    # Request bodies can stream while the user switches repositories.
                    if server._workspace() != workspace:
                        raise BoardConflict('The workspace changed. Reopen the design board.')
                    if action.startswith('source_'):
                        from .design_board_source import source_action
                        if action in ('source_apply', 'source_restore') and not getattr(server, '_design_source_apply', True):
                            raise BoardError('Source changes are disabled in this isolated preview. Open the board in Dream to apply.')
                        return source_action(service, action, payload)
                    if action == 'append_document':
                        return service.append_document(payload.get('document'), revision)
                    if action == 'design_check':
                        return service.design_check(revision, payload.get('breakpoint', 'base'))
                    if action == 'version_save':
                        return service.version_save(payload.get('name'), revision)
                    if action.startswith('version_'):
                        return getattr(service, action)(payload.get('version_id'), revision)
                    if action == 'component_save':
                        return service.component_save(payload.get('name'), payload.get('target_id'), revision,
                                                      payload.get('component_id'), payload.get('state', 'default'))
                    if action == 'component_insert':
                        return service.component_insert(payload.get('component_id'), payload.get('parent_id'), revision,
                                                        payload.get('state', 'default'))
                    if action == 'component_sync':
                        return service.component_sync(payload.get('target_ids'), revision, payload.get('state'))
                    if action == 'component_detach':
                        return service.component_detach(payload.get('target_ids'), revision)
                    if action == 'create':
                        return service.create(payload.get('template', 'lucid'), revision)
                    if action == 'save':
                        return service.save(payload.get('document'), revision, payload.get('label'))
                    if action == 'patch':
                        return service.patch(payload.get('operations'), revision)
                    if action in ('import', 'import_preview'):
                        method = service.import_document if action == 'import' else service.import_preview
                        return method(payload.get('document'), revision)
                    if action == 'template_save':
                        return service.template_save(payload.get('name'), revision,
                                                     payload.get('target_ids'), payload.get('template_id'))
                    if action == 'template_insert':
                        return service.template_insert(payload.get('template_id'), revision, payload.get('parent_id'))
                    if action == 'template_delete':
                        return service.template_delete(payload.get('template_id'), revision)
                    if action == 'style_save':
                        return service.style_save(payload.get('name'), payload.get('style'), revision,
                                                  payload.get('template_id'))
                    if action == 'style_apply':
                        return service.style_apply(payload.get('template_id'), payload.get('target_ids'), revision)
                    return getattr(service, action)(revision)
                result = await run_in_threadpool(mutate)
            result['capabilities'] = {'source_apply': bool(getattr(server, '_design_source_apply', True))}
            return JSONResponse(result, headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
        except BoardBusy as exc:
            return JSONResponse({'error': str(exc)}, status_code=503, headers={
                'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', 'Retry-After': '1'})
        except BoardConflict as exc:
            return JSONResponse({'error': str(exc)}, status_code=409)
        except (BoardError, ValueError, TypeError, UnicodeError, RecursionError) as exc:
            return JSONResponse({'error': str(exc)}, status_code=400)
        except OSError:
            return JSONResponse({'error': 'Design storage is unavailable; no edit was confirmed.'}, status_code=400)
    from .design_board_files import BoardFileStore, file_routes
    return [Route('/api/design-board', endpoint, methods=['GET', 'POST']),
            Route('/api/design-board/bundle', bundle_endpoint, methods=['GET']),
            *file_routes(server, store_factory=file_store_factory or BoardFileStore)]
