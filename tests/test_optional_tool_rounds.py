"""Useful work may continue beyond100requests; explicit round caps still apply."""
import asyncio
import pytest
from dream.core.backends import openai_compat
from test_cache_friendly_head import FakeEngine, backend, tool, turn

@pytest.mark.parametrize('key',['machx','openai'])
async def test_default_main_loop_can_complete_more_than100_tool_rounds(key):
    seen=[]
    def write(args):
        seen.append(args['path']);return 'written '+args['path']
    script=[{'calls':[('write_file',{'path':f'piece-{i}'})]} for i in range(105)]
    engine=FakeEngine(lead=script+[{'text':'All105pieces checked.'}],side=[{'text':'Partial'}])
    b=backend(engine,tools=[tool('write_file',write)],key=key,base_url='http://fixture/v1')
    events=await turn(b)
    result=next(e.data for e in events if e.kind=='result')
    assert result['subtype']=='success'
    assert len(seen)==105
    assert not any(e.kind=='system' and 'tool-round limit' in str(e.data) for e in events)
    assert not any(m.get('role')=='tool' and 'tool rounds left' in str(m.get('content')) for m in b.messages)

async def test_unlimited_main_loop_still_honors_cancellation(monkeypatch):
    monkeypatch.setattr(openai_compat,'_MAX_TOOL_ROUNDS',None)
    engine=FakeEngine(lead=[{'calls':[('write_file',{'path':'one'})]},{'text':'Should not run'}])
    b=None
    async def write(args):
        await b.interrupt();return 'written'
    write_tool=tool('write_file')
    write_tool.handler=write
    b=backend(engine,tools=[write_tool])
    with pytest.raises(asyncio.CancelledError,match='interrupted'):
        await turn(b)
    assert len([r for r in engine.requests if r['kind']=='lead'])==1
