"""Explicit, authenticated edits to private project documents and memory notes."""
import json
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.exceptions import HTTPException
from ..projects.documents import ProjectDocuments, _context
from ..projects.workspace import StaleRevision
from ..projects.sources import ProjectSources, MAX_SOURCE_BYTES


def routes(server):
    async def endpoint(request):
        if not server._authorized(request):
            return JSONResponse({'error':'unauthorized'},status_code=401)
        origin=request.headers.get('origin')
        if request.method=='POST' and origin and origin.rstrip('/')!=str(request.base_url).rstrip('/'):
            return JSONResponse({'error':'Origin does not match this session.'},status_code=403)
        try:
            from ..projects.library import ProjectLibrary
            project_id=request.path_params['project_id']
            # Saved project identity is authoritative; never accept a client path.
            await run_in_threadpool(ProjectLibrary().get,project_id)
            service=ProjectDocuments(project_id)
            identifier=request.path_params.get('document_id')
            if request.method=='POST':
                raw=bytearray()
                async for chunk in request.stream():
                    raw.extend(chunk)
                    if len(raw)>160_000:return JSONResponse({'error':'Document request exceeds 160 KB.'},status_code=413)
                payload=json.loads(raw)
                if not isinstance(payload,dict):raise ValueError('Expected a document object.')
                result=await run_in_threadpool(service.save,payload,identifier)
            elif identifier:
                result=await run_in_threadpool(service.get,identifier)
            else:
                documents=await run_in_threadpool(service.list)
                result={'documents':[{k:v for k,v in d.items() if k!='content'} for d in documents],
                        'context_chars':len(_context(documents)),
                        'max_context_chars':6000}
            return JSONResponse(result,headers={'Cache-Control':'no-store'})
        except StaleRevision as exc:
            return JSONResponse({'error':str(exc)},status_code=409)
        except (KeyError,FileNotFoundError):
            return JSONResponse({'error':'Project or document was not found.'},status_code=404)
        except RecursionError:
            return JSONResponse({'error':'Document structure is too deeply nested.'},status_code=400)
        except (ValueError,TypeError,OSError) as exc:
            return JSONResponse({'error':str(exc)},status_code=400)
    async def source_endpoint(request):
        if not server._authorized(request):
            return JSONResponse({'error': 'unauthorized'}, status_code=401)
        origin = request.headers.get('origin')
        if request.method == 'POST' and origin and origin.rstrip('/') != str(request.base_url).rstrip('/'):
            return JSONResponse({'error': 'Origin does not match this session.'}, status_code=403)
        try:
            from ..projects.library import ProjectLibrary
            project_id = request.path_params['project_id']
            await run_in_threadpool(ProjectLibrary().get, project_id)
            service = ProjectSources(project_id)
            if request.method != 'POST':
                result = {'sources': await run_in_threadpool(service.list)}
            else:
                from starlette.requests import Request
                from starlette.datastructures import UploadFile
                # Bound bytes before multipart parsing (which otherwise spools the upload).
                multipart = request.headers.get('content-type', '').startswith('multipart/form-data')
                limit = MAX_SOURCE_BYTES + (65536 if multipart else 0)
                body = bytearray()
                async for chunk in request.stream():
                    body.extend(chunk)
                    if len(body) > limit:
                        return JSONResponse({'error':'Each project source must be at most 2 MiB.'}, status_code=413)
                if multipart:
                    async def receive():
                        return {'type':'http.request', 'body':bytes(body), 'more_body':False}
                    bounded = Request(request.scope, receive)
                    async with bounded.form(max_files=1, max_fields=1, max_part_size=MAX_SOURCE_BYTES) as form:
                        files = [value for _, value in form.multi_items() if isinstance(value, UploadFile)]
                        if len(files) != 1:
                            raise ValueError('Choose exactly one project source file.')
                        name = files[0].filename
                        data = await files[0].read(MAX_SOURCE_BYTES + 1)
                else:
                    name = request.query_params.get('name')
                    data = bytes(body)
                if len(data) > MAX_SOURCE_BYTES:
                    return JSONResponse({'error':'Each project source must be at most 2 MiB.'}, status_code=413)
                result = await run_in_threadpool(service.import_file, name, data)
            return JSONResponse(result, headers={'Cache-Control':'no-store'})
        except StaleRevision as exc:
            return JSONResponse({'error':str(exc)}, status_code=409)
        except (ValueError, TypeError, OSError, KeyError, RecursionError) as exc:
            return JSONResponse({'error':str(exc)}, status_code=400)
        except HTTPException as exc:
            return JSONResponse({'error':str(exc.detail)}, status_code=400)

    return [Route('/api/projects/{project_id}/sources',source_endpoint,methods=['GET','POST']),
            Route('/api/projects/{project_id}/documents',endpoint,methods=['GET','POST']),
            Route('/api/projects/{project_id}/documents/{document_id}',endpoint,methods=['GET','POST'])]
