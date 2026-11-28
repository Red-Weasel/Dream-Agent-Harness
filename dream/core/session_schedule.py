"""Session-local scheduling state. Claiming a fire never runs tools or a model.

The App owns admission, serialization, persistence and permission enforcement.
Clock values are epoch seconds; cron matches the local timezone at each instant.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, tzinfo
import math
import os
from pathlib import Path
import re
import secrets
import stat
import time
from typing import Callable

MAX_JOBS = 50
LIFETIME = 7 * 24 * 3600
PROMPT_BYTES = 25_000
MAINTENANCE_PROMPT = """Continue only work already requested in this conversation. First finish
unfinished authorized work. Then tend the current branch's existing pull request,
if that work is already authorized. Finally check relevant work for bugs or safe
simplifications. Start no new project. Do not infer authorization to push, publish,
delete, spend, or change permissions. If nothing remains, report that and stop a
self-paced loop using schedule_wakeup(stop=true)."""
_UNITS = {'s':1, 'second':1, 'seconds':1, 'm':60, 'minute':60, 'minutes':60,
          'h':3600, 'hour':3600, 'hours':3600, 'd':86400, 'day':86400, 'days':86400}
_LEADING = re.compile(r'^([+-]?\d+(?:\.\d+)?)([smhd])(?:\s+|$)', re.I)
_TRAILING = re.compile(r'(?:^|\s+)every\s+([+-]?\d+(?:\.\d+)?)\s*(seconds?|minutes?|hours?|days?|[smhd])$', re.I)
_ID = re.compile(r'^[0-9a-f]{8}$')
_TERMINAL = {'cancelled','stopped','expired','completed'}


def _text(value: object, label: str, *, empty: bool = False, limit: int = PROMPT_BYTES) -> str:
    if not isinstance(value, str) or '\x00' in value:
        raise ValueError(f'{label} must be text without NUL characters')
    value = value.strip()
    if not empty and not value:
        raise ValueError(f'{label} is required')
    if len(value.encode('utf-8')) > limit:
        raise ValueError(f'{label} exceeds {limit} bytes')
    return value


def _number(value: object, label: str, minimum: float = 0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int,float)):
        raise ValueError(f'Invalid {label}')
    try:
        converted = float(value)
    except (OverflowError, ValueError) as error:
        raise ValueError(f'Invalid {label}') from error
    if not math.isfinite(converted) or converted < minimum:
        raise ValueError(f'Invalid {label}')
    return converted


def parse_loop(arguments: str) -> tuple[int | None, str]:
    """Extract a leading short interval or trailing 'every N units' clause."""
    text = _text(arguments, 'Loop arguments', empty=True)
    leading, trailing = _LEADING.match(text), _TRAILING.search(text)
    match = leading or trailing
    if not match:
        return None, text
    number, unit = match.group(1), match.group(2).lower()
    if unit not in _UNITS:
        raise ValueError('Loop interval unit must be s, m, h, d, seconds, minutes, hours or days')
    if not number.isdigit() or int(number) <= 0:
        raise ValueError('Loop intervals must be positive whole numbers')
    seconds = int(number) * _UNITS[unit]
    # Exact elapsed intervals avoid the uneven spacing of */7 or */90 cron.
    seconds = ((seconds + 59) // 60) * 60
    if seconds > LIFETIME:
        raise ValueError('Loop interval exceeds the seven-day session job lifetime')
    prompt = text[match.end():].strip() if leading else text[:match.start()].strip()
    if leading and _TRAILING.search(prompt):
        raise ValueError('Supply only one loop interval')
    return seconds, prompt


class _Cron:
    """Five numeric fields, matching local civil time; Unix DOM/DOW semantics."""
    def __init__(self, expression: str):
        self.expression = _text(expression, 'Cron expression', limit=256)
        fields = self.expression.split()
        if len(fields) != 5:
            raise ValueError('Cron requires five fields: minute hour day month weekday')
        bounds = [(0,59),(0,23),(1,31),(1,12),(0,7)]
        self.values = [self._field(field,*bound) for field,bound in zip(fields,bounds)]
        self.day_wildcard = fields[2].startswith('*')
        self.weekday_wildcard = fields[4].startswith('*')
        self.values[4] = {v % 7 for v in self.values[4]}

    @staticmethod
    def _field(field: str, low: int, high: int) -> set[int]:
        if not re.fullmatch(r'[0-9*,/\-]+',field):
            raise ValueError('Cron supports only numbers and *, - / syntax')
        values: set[int] = set()
        for part in field.split(','):
            pieces = part.split('/')
            if len(pieces)>2 or not pieces[0]:
                raise ValueError('Invalid cron field')
            base = pieces[0]
            step = int(pieces[1]) if len(pieces)==2 and pieces[1].isdigit() else 1
            if len(pieces)==2 and (not pieces[1].isdigit() or step<=0):
                raise ValueError('Invalid cron step')
            if base == '*':
                start,end = low,high
            elif re.fullmatch(r'\d+-\d+',base):
                start,end = map(int,base.split('-'))
            elif base.isdigit():
                start = int(base)
                end = high if len(pieces)==2 else start
            else:
                raise ValueError('Invalid cron range')
            if not low<=start<=end<=high or step>high-low+1:
                raise ValueError('Cron field is outside its allowed range')
            values.update(range(start,end+1,step))
        return values

    def matches(self, local: datetime) -> bool:
        minute,hour,day,month,weekday = self.values
        dow = (local.weekday()+1)%7
        day_matches, week_matches = local.day in day, dow in weekday
        date_matches = day_matches and week_matches if self.day_wildcard or self.weekday_wildcard else day_matches or week_matches
        return local.minute in minute and local.hour in hour and local.month in month and date_matches

    def next(self, after: float, until: float, timezone: tzinfo | None, last_wall: str | None) -> float:
        candidate = (math.floor(after/60)+1)*60
        while candidate < until:
            local = datetime.fromtimestamp(candidate,timezone)
            wall = local.strftime('%Y%m%d%H%M')
            if (not last_wall or wall>last_wall) and self.matches(local):
                return float(candidate)
            candidate += 60
        # The lifetime boundary is a final fire even when no cron date precedes it.
        return until


@dataclass(frozen=True)
class ScheduledFire:
    id: str
    prompt: str
    raw_prompt: str
    mode: str
    source: str
    final: bool = False
    truncated: bool = False


@dataclass
class _Job:
    id: str
    mode: str
    prompt: str
    created_at: float
    expires_at: float
    next_at: float | None
    interval_seconds: int | None = None
    cron: str | None = None
    recurring: bool = True
    state: str = 'pending'
    reason: str = ''
    runs: int = 0
    fallback_used: bool = False
    last_wall: str | None = None
    last_started_at: float | None = None
    final: bool = False
    wakeup_delay: float | None = None
    wakeup_stop: bool = False
    wakeup_decided: bool = False


class SessionScheduler:
    def __init__(self, session_id: str, workspace: str | Path, user_dir: str | Path,
                 *, clock: Callable[[],float] = time.time, disabled: bool = False,
                 timezone: tzinfo | None = None):
        self.session_id = _text(session_id,'Session ID',limit=256)
        self.workspace = Path(workspace).resolve()
        # The user location is passed by the App; this module never reads Claude config.
        self.user_dir = Path(user_dir).absolute()
        self.clock, self.disabled, self.timezone = clock, bool(disabled), timezone
        self._jobs: dict[str,_Job] = {}
        self._cancelled_running: set[str] = set()
        self.revision = 0

    def _now(self) -> float:
        return _number(self.clock(),'clock')

    def _capacity(self) -> None:
        if self.disabled:
            raise ValueError('Session scheduling is disabled')
        if sum(job.state not in _TERMINAL or job.id in self._cancelled_running
               for job in self._jobs.values()) >= MAX_JOBS:
            raise ValueError('A session can hold at most 50 active jobs')
        # Bound retained history too, without evicting any active job.
        if len(self._jobs)>=MAX_JOBS:
            for key,job in list(self._jobs.items()):
                if job.state in _TERMINAL and key not in self._cancelled_running:
                    del self._jobs[key]
                    break

    def _add(self, mode: str, prompt: str, *, interval: int | None = None,
             cron: str | None = None, recurring: bool = True) -> dict:
        self._capacity()
        now = self._now()
        identifier = secrets.token_hex(4)
        while identifier in self._jobs:
            identifier = secrets.token_hex(4)
        next_at = now if mode=='dynamic' else now+interval if interval else _Cron(cron).next(now,now+LIFETIME,self.timezone,None)
        job = _Job(identifier,mode,prompt,now,now+LIFETIME,next_at,interval,cron,recurring)
        self._jobs[identifier] = job
        self.revision += 1
        return asdict(job)

    def create_loop(self, arguments: str = '') -> dict:
        interval,prompt = parse_loop(arguments)
        return self._add('fixed' if interval else 'dynamic',prompt,interval=interval)

    def create_cron(self, cron: str, prompt: str, recurring: bool = True) -> dict:
        expression = _Cron(cron).expression
        prompt = _text(prompt,'Cron prompt')
        if not isinstance(recurring,bool):
            raise ValueError('recurring must be a boolean')
        return self._add('cron',prompt,cron=expression,recurring=recurring)

    def listing(self) -> list[dict]:
        return [asdict(job) for job in self._jobs.values()]

    def _job(self, identifier: str, *, running: bool = False) -> _Job:
        if not isinstance(identifier,str) or identifier not in self._jobs:
            raise ValueError('Unknown scheduled job')
        job = self._jobs[identifier]
        if running and job.state != 'running':
            raise ValueError('Wakeup or completion requires the matching running job')
        return job

    def delete(self, identifier: str) -> dict:
        job = self._job(identifier)
        if job.state=='running':
            self._cancelled_running.add(identifier)
        job.state,job.next_at,job.reason = 'cancelled',None,'Future runs cancelled'
        job.wakeup_delay,job.wakeup_stop,job.wakeup_decided = None,False,False
        self.revision += 1
        return asdict(job)

    @staticmethod
    def _read_prompt(root: Path, parts: tuple[str,...]) -> tuple[str,bool] | None:
        """Open each path component without following links; never block on FIFOs."""
        descriptors: list[int] = []
        try:
            directory = os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            descriptors.append(directory)
            for part in parts[:-1]:
                directory = os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=directory)
                descriptors.append(directory)
            file = os.open(parts[-1],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
            descriptors.append(file)
            if not stat.S_ISREG(os.fstat(file).st_mode):
                return None
            data = os.read(file,PROMPT_BYTES+1)
            truncated = len(data)>PROMPT_BYTES
            text = data[:PROMPT_BYTES].decode('utf-8',errors='ignore').strip()
            return (text,truncated) if text else None
        except OSError:
            return None
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)

    def _prompt(self, job: _Job) -> tuple[str,str,bool]:
        if job.prompt:
            return job.prompt,'argument',False
        for root,parts,source in [(self.workspace,('.dream','loop.md'),'project loop.md'),
                                  (self.user_dir,('loop.md',),'user loop.md')]:
            found = self._read_prompt(root,parts)
            if found:
                return found[0],source,found[1]
        return MAINTENANCE_PROMPT,'maintenance',False

    def claim_due(self) -> ScheduledFire | None:
        if self.disabled or self._cancelled_running or any(job.state=='running' for job in self._jobs.values()):
            return None
        now = self._now()
        for job in self._jobs.values():
            if job.mode=='dynamic' and job.state=='pending' and now>=job.expires_at:
                job.state,job.next_at,job.reason = 'expired',None,'Seven-day lifetime elapsed'
                self.revision += 1
        due = [job for job in self._jobs.values() if job.state=='pending' and job.next_at is not None and job.next_at<=now]
        if not due:
            return None
        job = min(due,key=lambda j:(j.next_at,j.created_at))
        job.state,job.final = 'running',now>=job.expires_at
        job.next_at = None
        job.last_started_at = now
        job.runs += 1
        job.wakeup_delay,job.wakeup_stop,job.wakeup_decided = None,False,False
        if job.cron:
            wall = datetime.fromtimestamp(now,self.timezone).strftime('%Y%m%d%H%M')
            job.last_wall = max(wall,job.last_wall or '')
        self.revision += 1
        try:
            prompt,source,truncated = self._prompt(job)
        except Exception:
            job.state,job.reason = 'paused','Prompt could not be read; explicit restart required'
            self.revision += 1
            return None
        return ScheduledFire(job.id,prompt,job.prompt,job.mode,source,job.final,truncated)

    def schedule_wakeup(self, identifier: str, delay_seconds: float | None = None,
                        reason: str = '', stop: bool = False) -> dict:
        job = self._job(identifier,running=True)
        if job.mode!='dynamic':
            raise ValueError('Wakeup is only available to a running self-paced loop')
        if not isinstance(stop,bool):
            raise ValueError('stop must be a boolean')
        reason = _text(reason,'Wakeup reason',empty=stop,limit=1000)
        if stop:
            if delay_seconds is not None:
                raise ValueError('A stopped loop cannot also schedule a delay')
            delay = None
        else:
            delay = _number(delay_seconds,'wakeup delay',60)
            if delay>3600:
                raise ValueError('Wakeup delay must be between 60 and 3600 seconds')
        job.wakeup_delay,job.wakeup_stop,job.wakeup_decided = delay,stop,True
        job.reason = reason or 'Stopped by this iteration'
        self.revision += 1
        return asdict(job)

    def finish(self, identifier: str, success: bool = True, interrupted: bool = False) -> dict:
        job = self._job(identifier)
        if not isinstance(success,bool) or not isinstance(interrupted,bool):
            raise ValueError('Completion flags must be booleans')
        if job.state=='cancelled':
            if identifier in self._cancelled_running:
                self._cancelled_running.remove(identifier)
                self.revision += 1
            return asdict(job)
        if job.state!='running':
            raise ValueError('Completion requires the matching running job')
        now = self._now()
        if not success or interrupted:
            job.state,job.reason = 'paused','Iteration interrupted' if interrupted else 'Iteration failed; explicit restart required'
        elif job.final or now>=job.expires_at:
            job.state,job.reason = 'expired','Seven-day lifetime elapsed'
        elif not job.recurring:
            job.state = 'completed'
        elif job.mode=='dynamic':
            if job.wakeup_decided and job.wakeup_stop:
                job.state = 'stopped'
            elif job.wakeup_decided:
                job.state,job.next_at = 'pending',min(now+job.wakeup_delay,job.expires_at)
            elif not job.fallback_used:
                job.state,job.next_at,job.fallback_used = 'pending',min(now+1200,job.expires_at),True
                job.reason = 'No wakeup decision; one fallback in 20 minutes'
            else:
                job.state,job.reason = 'stopped','No wakeup decision after the one fallback'
        else:
            job.state = 'pending'
            if job.interval_seconds:
                elapsed = max(0,now-job.created_at,(job.last_started_at or now)-job.created_at)
                job.next_at = min(job.created_at+(math.floor(elapsed/job.interval_seconds)+1)*job.interval_seconds,job.expires_at)
            else:
                job.next_at = _Cron(job.cron).next(now,job.expires_at,self.timezone,job.last_wall)
        if job.state!='pending':
            job.next_at = None
        self.revision += 1
        return asdict(job)

    def next_due(self) -> float | None:
        if self.disabled or self._cancelled_running or any(job.state=='running' for job in self._jobs.values()):
            return None
        dates = [job.next_at for job in self._jobs.values() if job.state=='pending' and job.next_at is not None]
        return min(dates) if dates else None

    def cancel_pending_dynamic(self) -> int:
        count = 0
        for job in self._jobs.values():
            if job.mode=='dynamic' and job.state=='pending':
                job.state,job.next_at,job.reason = 'cancelled',None,'Pending self-paced wakeup cancelled'
                count += 1
        if count:
            self.revision += 1
        return count

    def snapshot(self) -> dict:
        return {'schema':1,'session_id':self.session_id,'workspace':str(self.workspace),
                'revision':self.revision,'jobs':self.listing()}

    def restore(self, snapshot: dict) -> None:
        """Validate everything before replacing state. Running fires resume paused."""
        if not isinstance(snapshot,dict) or snapshot.get('schema')!=1:
            raise ValueError('Unsupported schedule snapshot')
        if snapshot.get('session_id')!=self.session_id:
            raise ValueError('Schedule snapshot belongs to another session')
        if snapshot.get('workspace')!=str(self.workspace):
            raise ValueError('Schedule snapshot belongs to another workspace')
        revision = snapshot.get('revision')
        if isinstance(revision,bool) or not isinstance(revision,int) or revision<0:
            raise ValueError('Invalid schedule revision')
        if self.revision and revision<=self.revision:
            raise ValueError('Schedule snapshot is stale')
        rows = snapshot.get('jobs')
        if not isinstance(rows,list) or len(rows)>MAX_JOBS:
            raise ValueError('Invalid schedule job list')
        jobs: dict[str,_Job] = {}
        seen: set[str] = set()
        now = self._now()
        for row in rows:
            if not isinstance(row,dict):
                raise ValueError('Invalid scheduled job')
            try:
                job = _Job(**row)
            except TypeError as error:
                raise ValueError('Invalid scheduled job fields') from error
            if not isinstance(job.id,str) or not _ID.fullmatch(job.id) or job.id in seen:
                raise ValueError('Invalid or duplicate job ID')
            seen.add(job.id)
            if (not isinstance(job.mode,str) or not isinstance(job.state,str)
                    or job.mode not in {'fixed','cron','dynamic'}
                    or job.state not in {'pending','running','paused',*_TERMINAL}):
                raise ValueError('Invalid scheduled job state')
            _text(job.prompt,'Saved prompt',empty=True)
            _text(job.reason,'Saved reason',empty=True,limit=1000)
            created = _number(job.created_at,'creation time')
            expires = _number(job.expires_at,'expiry')
            if created>253370764800 or expires-created!=LIFETIME:
                raise ValueError('Invalid job lifetime')
            if job.next_at is not None:
                due = _number(job.next_at,'next fire')
                if not created<=due<=expires:
                    raise ValueError('Invalid next fire')
            if (job.state=='pending') != (job.next_at is not None):
                raise ValueError('Next fire does not match job state')
            if job.mode=='fixed':
                interval = _number(job.interval_seconds,'interval',60)
                if interval>LIFETIME or interval%60 or job.cron is not None:
                    raise ValueError('Invalid fixed interval')
            elif job.interval_seconds is not None:
                raise ValueError('Unexpected interval')
            if job.mode=='cron':
                _Cron(job.cron)
            elif job.cron is not None:
                raise ValueError('Unexpected cron expression')
            if isinstance(job.runs,bool) or not isinstance(job.runs,int) or job.runs<0:
                raise ValueError('Invalid run count')
            for flag in [job.recurring,job.fallback_used,job.final,job.wakeup_stop,job.wakeup_decided]:
                if not isinstance(flag,bool):
                    raise ValueError('Invalid job flag')
            if job.last_started_at is not None:
                _number(job.last_started_at,'last start')
            if job.last_wall is not None and (not isinstance(job.last_wall,str) or not re.fullmatch(r'\d{12}',job.last_wall)):
                raise ValueError('Invalid wall-clock marker')
            if job.wakeup_delay is not None and not 60<=_number(job.wakeup_delay,'wakeup delay')<=3600:
                raise ValueError('Invalid wakeup delay')
            if job.mode=='dynamic' or expires<=now or job.state in _TERMINAL:
                continue
            if job.state=='running':
                job.state,job.reason = 'paused','Prior fire started; effects are uncertain. Explicit restart required'
                job.next_at = None
            job.wakeup_delay,job.wakeup_stop,job.wakeup_decided = None,False,False
            jobs[job.id] = job
        if self.disabled:
            jobs = {}
        self._jobs,self.revision = jobs,revision+1
        self._cancelled_running.clear()
