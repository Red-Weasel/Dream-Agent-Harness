"""Headless goals validate before App construction; fixture App makes no model calls."""
import sys
from types import ModuleType

import pytest

from dream.__main__ import _main


@pytest.fixture
def launch(monkeypatch,tmp_path):
    observed=[]
    outcome={'state':'achieved'}
    module=ModuleType('dream.tui.app')
    class FakeApp:
        def __init__(self,**kwargs):
            observed.append(('app',kwargs))
            self.mode='ask'
        async def run_goal(self,condition):
            observed.append(('goal',condition,self.mode))
            if outcome.get('interrupt'):
                raise KeyboardInterrupt
            return outcome
        async def run_autonomous(self,goal,iterations,**kwargs):
            observed.append(('durable',goal,iterations,self.mode,kwargs))
        async def run(self):
            observed.append(('interactive',self.mode))
    module.App=FakeApp
    monkeypatch.setitem(sys.modules,'dream.tui.app',module)
    def invoke(*flags):
        monkeypatch.setattr(sys,'argv',['dream','--provider','machx','--workspace',str(tmp_path),*flags])
        _main()
    return invoke,observed,outcome


@pytest.mark.parametrize('mode',['ask','accept-edits','auto','plan'])
def test_goal_preserves_explicit_permissions_and_returns_achieved(launch,mode):
    invoke,observed,_=launch
    with pytest.raises(SystemExit) as done:
        invoke('--goal',' Tests exit zero ', '--mode',mode)
    assert done.value.code==0
    assert observed[-1]==('goal','Tests exit zero',mode)
    assert len(observed)==2


@pytest.mark.parametrize('state',['paused','failed','impossible','active','cleared',None])
def test_nonachievement_is_unsuccessful_exit(launch,state):
    invoke,observed,outcome=launch
    outcome['state']=state
    with pytest.raises(SystemExit) as done:
        invoke('--goal','Check the result','--mode','ask')
    assert done.value.code==1
    assert observed[-1][0]=='goal'


@pytest.mark.parametrize('flags',[
    ('--loop','other'), ('--loop',''), ('--resume-run','run-1'),
    ('--phase-plan','plan.json'), ('--resume-schedule','schedule-1'),
    ('--iterations','2'), ('--bot','bot-home'),
])
def test_conflicting_modes_rejected_before_app(launch,flags):
    invoke,observed,_=launch
    with pytest.raises(SystemExit) as error:
        invoke('--goal','Tests pass','--mode','ask',*flags)
    assert error.value.code==2
    assert observed==[]


@pytest.mark.parametrize('condition',['','   ','x'*4001,'nul\x00condition'])
def test_invalid_goal_rejected_before_app(launch,condition):
    invoke,observed,_=launch
    with pytest.raises(SystemExit) as error:
        invoke('--goal',condition,'--mode','ask')
    assert error.value.code==2
    assert observed==[]


def test_mode_required_before_app(launch,capsys):
    invoke,observed,_=launch
    with pytest.raises(SystemExit) as error:
        invoke('--goal','Tests pass')
    assert error.value.code==2 and observed==[]
    assert '--goal requires --mode' in capsys.readouterr().err


def test_goal_limit_counts_characters_and_accepts_boundary(launch):
    invoke,observed,_=launch
    condition='é'*4000
    with pytest.raises(SystemExit) as done:
        invoke('--goal',condition,'--mode','plan')
    assert done.value.code==0
    assert observed[-1][1]==condition


def test_goal_interrupt_does_not_report_success(launch):
    invoke,observed,outcome=launch
    outcome['interrupt']=True
    with pytest.raises(SystemExit) as done:
        invoke('--goal','Check result','--mode','ask')
    assert done.value.code==1


def test_durable_loop_remains_auto_by_default_and_keeps_iterations(launch):
    invoke,observed,_=launch
    invoke('--loop','Durable work','--iterations','3')
    assert observed[-1]==('durable','Durable work',3,'auto',{})


def test_durable_loop_explicit_mode_stays_unchanged(launch):
    invoke,observed,_=launch
    invoke('--loop','Durable work','--mode','accept-edits')
    assert observed[-1]==('durable','Durable work',None,'accept-edits',{})


def test_interactive_mode_unchanged(launch):
    invoke,observed,_=launch
    invoke('--mode','plan')
    assert observed[-1]==('interactive','plan')


def test_help_describes_goal_and_tool_free_evaluation(launch,capsys):
    invoke,observed,_=launch
    with pytest.raises(SystemExit) as done:
        invoke('--help')
    assert done.value.code==0 and observed==[]
    output=capsys.readouterr().out
    assert '--goal CONDITION' in output and 'tool-free' in output
