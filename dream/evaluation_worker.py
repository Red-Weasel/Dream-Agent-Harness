"""Model-free evaluation child: native fixtures and bounded JSON progress only."""
from __future__ import annotations

import asyncio
import json
import sys

from .harness_eval import run_self_test


async def serve(run_id):
    sequence = 0
    ready = asyncio.Event()
    ready.set()
    paused = False

    def emit(kind, data):
        nonlocal sequence
        sequence += 1
        print(json.dumps({'kind': kind, 'run_id': run_id, 'seq': sequence, 'data': data},
                         allow_nan=False), flush=True)

    async def progress(kind, data):
        if kind == 'case_started':
            if paused:
                emit('state', {'status': 'paused'})
            await ready.wait()
        emit(kind, data)
        await asyncio.sleep(0)

    task = asyncio.create_task(run_self_test(progress=progress))

    async def commands():
        nonlocal paused
        reader = asyncio.StreamReader(limit=65536)
        protocol = asyncio.StreamReaderProtocol(reader)
        transport, _ = await asyncio.get_running_loop().connect_read_pipe(lambda: protocol, sys.stdin)
        try:
            while line := await reader.readline():
                if len(line) > 65536:
                    raise ValueError('Oversized command')
                frame = json.loads(line)
                if frame.get('run_id') != run_id:
                    raise ValueError('Wrong run')
                action = frame.get('data', {}).get('action')
                if action == 'pause':
                    paused = True
                    ready.clear()
                elif action == 'resume':
                    paused = False
                    ready.set()
                    emit('state', {'status': 'running'})
                elif action == 'stop':
                    task.cancel()
                    return
                else:
                    raise ValueError('Unknown command')
            task.cancel()
        finally:
            transport.close()

    control = asyncio.create_task(commands())
    try:
        await task
        emit('result', {'status': 'completed'})
    except asyncio.CancelledError:
        emit('result', {'status': 'stopped'})
    finally:
        control.cancel()
        await asyncio.gather(control, return_exceptions=True)


if __name__ == '__main__':
    asyncio.run(serve(sys.argv[1]))
