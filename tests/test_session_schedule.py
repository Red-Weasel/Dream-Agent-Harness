"""Session scheduling uses simulated time and temporary prompt files, never models."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from dream.core.session_schedule import SessionScheduler, parse_loop


class Clock:
    def __init__(self, now=1_800_000_000):
        self.now = float(now)

    def __call__(self):
        return self.now


@pytest.fixture
def scheduler(tmp_path):
    clock = Clock()
    obj = SessionScheduler('session-a', tmp_path/'project', tmp_path/'user', clock=clock)
    obj.workspace.mkdir()
    obj.user_dir.mkdir()
    return obj, clock


@pytest.mark.parametrize('text,seconds,prompt', [
    ('7m review changes',420,'review changes'), ('90m /review-pr 4',5400,'/review-pr 4'),
    ('check every 2 hours',7200,'check'), ('30s check',60,'check'),
    ('61s check',120,'check'), ('1d',86400,''), ('',None,''), ('check',None,'check'),
])
def test_parse(text, seconds, prompt):
    assert parse_loop(text) == (seconds, prompt)


@pytest.mark.parametrize('text', ['0m work','-2m work','1.5m work','work every 0 hours'])
def test_invalid_interval(text):
    with pytest.raises(ValueError):
        parse_loop(text)


def test_exact_interval_no_catchup_and_serial_claim(scheduler):
    obj, clock = scheduler
    job = obj.create_loop('7m check')
    assert len(job['id']) == 8 and job['next_at'] == clock.now + 420
    assert obj.claim_due() is None
    clock.now += 1800
    fire = obj.claim_due()
    assert fire.prompt == 'check' and fire.mode == 'fixed'
    assert obj.claim_due() is None
    obj.finish(fire.id)
    assert obj.claim_due() is None
    assert obj.next_due() == job['created_at'] + 2100


def test_dynamic_wakeup_bound_to_running_iteration(scheduler):
    obj, clock = scheduler
    job = obj.create_loop('check')
    with pytest.raises(ValueError, match='running'):
        obj.schedule_wakeup(job['id'], 60, 'active')
    fire = obj.claim_due()
    for delay in [0,59,3601,True,float('nan')]:
        with pytest.raises(ValueError):
            obj.schedule_wakeup(fire.id,delay,'active')
    with pytest.raises(ValueError):
        obj.schedule_wakeup(fire.id,60,'')
    obj.schedule_wakeup(fire.id,90,'Build still running')
    clock.now += 40
    obj.finish(fire.id)
    assert obj.next_due() == clock.now + 90
    assert obj.listing()[0]['reason'] == 'Build still running'
    clock.now += 90
    obj.claim_due()
    obj.schedule_wakeup(fire.id,stop=True,reason='Work complete')
    assert obj.finish(fire.id)['state'] == 'stopped'
    assert obj.next_due() is None


def test_fallback_once_then_stop_and_escape_only_pending_dynamic(scheduler):
    obj, clock = scheduler
    dynamic = obj.create_loop('check')
    fixed = obj.create_loop('1m check')
    obj.claim_due()
    obj.finish(dynamic['id'])
    assert obj.listing()[0]['next_at'] == clock.now+1200
    clock.now += 1200
    fire = obj.claim_due()
    assert fire.id == fixed['id']  # earlier due work goes first
    obj.finish(fire.id)
    fire = obj.claim_due()
    assert fire.id == dynamic['id']
    assert obj.finish(fire.id)['state'] == 'stopped'
    other = obj.create_loop('another')
    assert obj.cancel_pending_dynamic() == 1
    assert next(j for j in obj.listing() if j['id']==other['id'])['state'] == 'cancelled'
    assert next(j for j in obj.listing() if j['id']==fixed['id'])['state'] == 'pending'


def test_delete_running_job_invalidates_callback(scheduler):
    obj, clock = scheduler
    job=obj.create_loop('check')
    obj.claim_due()
    obj.delete(job['id'])
    with pytest.raises(ValueError):
        obj.schedule_wakeup(job['id'],60,'work')
    assert obj.finish(job['id'])['state']=='cancelled'
    assert obj.finish(job['id'])['state']=='cancelled'
    assert obj.claim_due() is None


def test_failure_pauses_without_busy_retry(scheduler):
    obj, clock=scheduler
    job=obj.create_loop('1m check')
    clock.now+=60
    obj.claim_due()
    assert obj.finish(job['id'],success=False)['state']=='paused'
    clock.now+=900000
    assert obj.claim_due() is None


def test_defaults_reload_precedence_cap_and_symlink_refusal(scheduler):
    obj,clock=scheduler
    (obj.workspace/'.dream').mkdir()
    project=obj.workspace/'.dream/loop.md'
    user=obj.user_dir/'loop.md'
    user.write_text('user task')
    project.write_text('project task')
    job=obj.create_loop('1m')
    clock.now+=60
    assert obj.claim_due().prompt=='project task'
    obj.finish(job['id'])
    project.write_text('changed task')
    clock.now+=60
    assert obj.claim_due().prompt=='changed task'
    obj.finish(job['id'])
    project.unlink()
    project.symlink_to(user)
    clock.now+=60
    assert obj.claim_due().prompt=='user task'
    obj.finish(job['id'])
    user.write_text('x'*30000)
    clock.now+=60
    fire=obj.claim_due()
    assert len(fire.prompt.encode())==25000 and fire.truncated


def test_parent_symlink_never_followed(scheduler,tmp_path):
    obj,clock=scheduler
    outside=tmp_path/'outside'
    outside.mkdir()
    (outside/'loop.md').write_text('untrusted redirected task')
    (obj.workspace/'.dream').symlink_to(outside, target_is_directory=True)
    obj.create_loop('')
    assert obj.claim_due().source=='maintenance'


def test_capacity_disabled_and_expiry_final_once(scheduler):
    obj,clock=scheduler
    for i in range(50):
        obj.create_loop(f'1d work {i}')
    with pytest.raises(ValueError,match='50'):
        obj.create_loop('1m extra')
    job=obj.listing()[0]
    clock.now=job['expires_at']+100
    fire=obj.claim_due()
    assert fire.final
    assert obj.finish(fire.id)['state']=='expired'
    obj.delete(obj.listing()[1]['id'])
    obj.create_loop('1m replacement')
    disabled=SessionScheduler('disabled',obj.workspace,obj.user_dir,clock=clock,disabled=True)
    with pytest.raises(ValueError,match='disabled'):
        disabled.create_loop('check')
    assert disabled.claim_due() is None


@pytest.mark.parametrize('expr', ['* * * *','* * * * * *','0 25 * * *','0 0 L * *','0 0 * JAN *','*/0 * * * *','1,,2 * * * *','5-2 * * * *'])
def test_cron_invalid(scheduler,expr):
    with pytest.raises(ValueError):
        scheduler[0].create_cron(expr,'check')


def test_cron_dom_dow_or_one_shot_and_local_timezone(tmp_path):
    tz=ZoneInfo('America/Chicago')
    clock=Clock(datetime(2026,10,18,8,0,tzinfo=tz).timestamp())  # Sunday
    obj=SessionScheduler('cron',tmp_path,tmp_path,clock=clock,timezone=tz)
    job=obj.create_cron('30 8 19 * 0','check',recurring=False)
    assert datetime.fromtimestamp(job['next_at'],tz).day==18
    clock.now=job['next_at']
    assert obj.claim_due().id==job['id']
    assert obj.finish(job['id'])['state']=='completed'
    assert obj.next_due() is None


def test_dst_fold_does_not_fire_same_wall_minute_twice(tmp_path):
    tz=ZoneInfo('America/Chicago')
    clock=Clock(datetime(2026,11,1,0,59,tzinfo=tz).timestamp())
    obj=SessionScheduler('dst',tmp_path,tmp_path,clock=clock,timezone=tz)
    job=obj.create_cron('30 1 * * *','check')
    clock.now=job['next_at']
    obj.claim_due()
    obj.finish(job['id'])
    assert datetime.fromtimestamp(obj.next_due(),tz).day==2
    clock.now=datetime(2026,11,1,1,30,tzinfo=tz,fold=1).timestamp()
    assert obj.claim_due() is None


def test_dst_spring_skips_nonexistent_time(tmp_path):
    tz=ZoneInfo('America/Chicago')
    clock=Clock(datetime(2026,3,8,0,0,tzinfo=tz).timestamp())
    obj=SessionScheduler('dst',tmp_path,tmp_path,clock=clock,timezone=tz)
    job=obj.create_cron('30 2 * * *','check')
    assert datetime.fromtimestamp(job['next_at'],tz).day==9


def test_restore_only_fixed_same_session_no_running_replay(scheduler):
    obj,clock=scheduler
    fixed=obj.create_loop('1m check')
    obj.create_loop('dynamic')
    obj.claim_due()  # dynamic active
    clone=SessionScheduler('session-a',obj.workspace,obj.user_dir,clock=clock)
    clone.restore(obj.snapshot())
    assert [j['id'] for j in clone.listing()]==[fixed['id']]
    clock.now+=60
    clone.claim_due()
    again=SessionScheduler('session-a',obj.workspace,obj.user_dir,clock=clock)
    again.restore(clone.snapshot())
    assert again.listing()[0]['state']=='paused'
    assert again.claim_due() is None
    with pytest.raises(ValueError,match='stale'):
        clone.restore(obj.snapshot())
    foreign=SessionScheduler('other',obj.workspace,obj.user_dir,clock=clock)
    with pytest.raises(ValueError,match='session'):
        foreign.restore(obj.snapshot())
    other=SessionScheduler('session-a',obj.workspace/'elsewhere',obj.user_dir,clock=clock)
    with pytest.raises(ValueError,match='workspace'):
        other.restore(obj.snapshot())


@pytest.mark.parametrize('change', [lambda s:s.update(schema=99), lambda s:s['jobs'][0].update(next_at=float('nan')),
    lambda s:s['jobs'][0].update(interval_seconds=0), lambda s:s['jobs'][0].update(id='invalid'),
    lambda s:s['jobs'].append(dict(s['jobs'][0]))])
def test_malformed_restore_atomic(scheduler,change):
    obj,clock=scheduler
    obj.create_loop('1m check')
    saved=obj.snapshot()
    change(saved)
    clone=SessionScheduler('session-a',obj.workspace,obj.user_dir,clock=clock)
    with pytest.raises(ValueError):
        clone.restore(saved)
    assert clone.listing()==[]


def test_fixed_clock_moves_back_during_execution_no_replay(scheduler):
    obj,clock=scheduler
    job=obj.create_loop('1m check')
    clock.now+=60
    obj.claim_due()
    clock.now-=60
    obj.finish(job['id'])
    assert obj.next_due()==job['created_at']+120
    clock.now+=60
    assert obj.claim_due() is None


@pytest.mark.parametrize('field,value', [('mode',[]),('state',{}),('created_at',10**1000),
    ('last_started_at',float('inf')),('recurring',1),('wakeup_delay',True)])
def test_corrupt_snapshot_types_refused(scheduler,field,value):
    obj,clock=scheduler
    obj.create_loop('1m check')
    saved=obj.snapshot()
    saved['jobs'][0][field]=value
    clone=SessionScheduler('session-a',obj.workspace,obj.user_dir,clock=clock)
    with pytest.raises(ValueError):
        clone.restore(saved)
    assert clone.listing()==[]


def test_snapshot_is_detached_and_expired_never_restored(scheduler):
    obj,clock=scheduler
    obj.create_loop('1m check')
    saved=obj.snapshot()
    saved['jobs'][0]['prompt']='mutated'
    assert obj.listing()[0]['prompt']=='check'
    clock.now+=7*24*3600
    clone=SessionScheduler('session-a',obj.workspace,obj.user_dir,clock=clock)
    clone.restore(saved)
    assert clone.listing()==[]


def test_stop_and_failure_do_not_schedule_another_turn(scheduler):
    obj,clock=scheduler
    job=obj.create_loop('check')
    obj.claim_due()
    obj.schedule_wakeup(job['id'],60,'continue')
    assert obj.finish(job['id'],interrupted=True)['state']=='paused'
    assert obj.next_due() is None


def test_cron_lists_ranges_steps_and_sunday_alias(tmp_path):
    tz=ZoneInfo('UTC')
    clock=Clock(datetime(2026,10,18,8,1,tzinfo=tz).timestamp())
    obj=SessionScheduler('cron',tmp_path,tmp_path,clock=clock,timezone=tz)
    job=obj.create_cron('5,15-25/5 8-10 * 10 7','check')
    assert datetime.fromtimestamp(job['next_at'],tz).minute==5
    clock.now=job['next_at']
    obj.claim_due()
    obj.finish(job['id'])
    assert datetime.fromtimestamp(obj.next_due(),tz).minute==15


def test_fifo_default_does_not_block(scheduler):
    import os
    obj,clock=scheduler
    (obj.workspace/'.dream').mkdir()
    os.mkfifo(obj.workspace/'.dream/loop.md')
    obj.create_loop('')
    assert obj.claim_due().source=='maintenance'


def test_deleted_running_job_blocks_next_fire_until_acknowledged(scheduler):
    obj,clock=scheduler
    first=obj.create_loop('first')
    second=obj.create_loop('second')
    obj.claim_due()
    obj.delete(first['id'])
    assert obj.claim_due() is None
    assert obj.next_due() is None
    assert obj.finish(first['id'],success=False)['state']=='cancelled'
    assert obj.claim_due().id==second['id']


def test_deleted_running_job_not_evicted_at_capacity(scheduler):
    obj,clock=scheduler
    first=obj.create_loop('first')
    obj.claim_due()
    obj.delete(first['id'])
    for index in range(49):
        obj.create_loop(f'1m work {index}')
    with pytest.raises(ValueError,match='50'):
        obj.create_loop('extra')
    obj.finish(first['id'])
    obj.create_loop('replacement')
    assert len(obj.snapshot()['jobs'])==50


def test_prompt_resolution_error_pauses_and_can_be_persisted(scheduler,monkeypatch):
    obj,clock=scheduler
    job=obj.create_loop('')
    revision=obj.revision
    def broken_prompt(job):
        raise OSError('private path must not leak')
    monkeypatch.setattr(obj,'_prompt',broken_prompt)
    assert obj.claim_due() is None
    assert obj.revision>revision
    saved=obj.snapshot()
    assert saved['jobs'][0]['state']=='paused'
    assert 'private path' not in saved['jobs'][0]['reason']
    clone=SessionScheduler('session-a',obj.workspace,obj.user_dir,clock=clock)
    clone.restore(saved)
    assert clone.claim_due() is None
