"""Bounded background display checkpoints; model streaming never waits on fsync.

Command acceptance and drafts use WorkspaceState directly. This writer is only a
presentation cache: queued bytes are explicitly unsaved until checkpointed.
"""
from __future__ import annotations

from collections import deque
from copy import deepcopy
import threading
import time
from types import SimpleNamespace

# DREAM-593: the row a saved display shows in place of events that could not be kept.
GAP = '[Some of this conversation could not be saved to the display history here.]'
UNAVAILABLE = 'Display storage is unavailable; recent live text may not be saved.'
BEHIND = 'Display checkpoints are behind; live text is retained but not fully saved.'


class _Barrier(threading.Event):
    """One flush() waiting in the queue; `saved` says whether everything before it was written."""
    saved = False


class WorkspaceJournal:
    # DREAM-593: the wait before a failed write is tried again; it doubles after each failure, up to the limit.
    RETRY, RETRY_MAX = .25, 30

    def __init__(self, store, notify=None, *, interval=.05, max_events=4096):
        self.store, self.notify = store, notify
        self.interval, self.max_events = interval, max_events
        self._items = deque()
        self._condition = threading.Condition()
        self._closed = False
        self.error = None
        self.sequence = store.snapshot()['sequence']
        self.committed_event_sequence = 0
        self._pending = 0
        # DREAM-593: one failed write used to end saving for the rest of the conversation. Now the row is kept
        # and written again later, waiting longer after each failure so a dead disk is not hammered.
        self._wait = 0          # seconds between attempts while storage fails; 0 while it works
        self._retry_at = 0      # no attempt before this time
        self._dropping = False  # the queue filled up: events are dropped until half of it is written
        self._told = None       # the error the views were last told about
        self._writing = False   # DREAM-614: a row is at the store now (neither queued nor yet committed)
        self._thread = threading.Thread(target=self._run, name='dream-display-checkpoints', daemon=True)
        self._thread.start()

    def _queued(self, event):
        """The bounded display copy of one event. Raises when the event can never be saved."""
        # Store filtering removes tool bodies/reasoning. Bound queued inputs
        # too: the presentation writer never queues arbitrary tool payloads.
        from .workspace_state import _display, _json
        supported = event.kind in {'user', 'text_delta', 'system', 'error', 'assistant_done', 'result',
                              'turn_start', 'turn_end', 'turn_timing', 'tool_use', 'tool_result',
                              'agent_activity', 'council_activity', 'bench_activity', 'background_work', 'history'}
        if not supported:
            return SimpleNamespace(kind='_watermark', data=None)
        if event.kind == 'history':
            rows = []
            for row in (event.data.get('events', []) if isinstance(event.data, dict) else [])[:10000]:
                clean = _display(row)
                if clean:
                    rows.append({'kind': clean[0], 'data': clean[1]})
            queued = SimpleNamespace(kind='history', data={'events': rows, 'trimmed': bool(event.data.get('trimmed'))})
        else:
            clean = _display(event)
            if clean is None:
                return SimpleNamespace(kind='_watermark', data=None)
            queued = SimpleNamespace(kind=clean[0], data=deepcopy(clean[1]))
        if not isinstance(queued.data, str):
            # DREAM-593: a row the store cannot encode must fail here, once. In the queue it would fail at
            # every retry and hold back everything behind it.
            _json(queued.data)
        return queued

    def _gap(self, sequence):
        """Leave one visible row where events are dropped. Called with the lock held."""
        last = self._items[-1] if self._items else None
        if getattr(last, 'gap', False):
            last._bus_sequence = sequence
            return
        self._items.append(SimpleNamespace(kind='system', data=GAP, gap=True, _bus_sequence=sequence))
        self._pending += 1
        self._condition.notify_all()

    def append(self, event):
        from .conversation import Conversation
        kind = getattr(event, 'kind', None)
        if kind not in Conversation.KINDS and kind != 'history':
            return
        try:
            queued = self._queued(event)
        except Exception:
            queued = None
        sequence = getattr(event, '_bus_sequence', 0)
        with self._condition:
            if self._closed:
                return
            if queued is None:
                # DREAM-593: one event that cannot be saved is a marked gap, not the end of saving.
                self._gap(sequence)
                return
            if self._dropping and len(self._items) <= self.max_events // 2:
                self._dropping = False
            if self._dropping or len(self._items) >= self.max_events:
                if queued.kind == 'history':
                    # DREAM-593: a reset replaces everything saved before it, so nothing queued ahead of it
                    # still needs writing, and the reset itself is never the event that is dropped.
                    # DREAM-603: a flush waiting behind rows this reset discards is answered now, as not
                    # saved. Left queued ahead of the reset, it was answered "saved" before the reset was.
                    for item in self._items:
                        if isinstance(item, _Barrier):
                            item.set()
                    self._items = deque()
                    self._dropping = False
                else:
                    # DREAM-593: storage has been failing or slow for thousands of events. What is queued stays;
                    # newer events are dropped, with one visible row in the saved display where they are missing.
                    self._dropping = True
                    self.error = self.error or BEHIND
                    self._gap(sequence)
                    return
            queued._bus_sequence = sequence
            if (queued.kind == 'text_delta' and self._items
                    and getattr(self._items[-1], 'kind', None) == 'text_delta'
                    and len(self._items[-1].data) + len(queued.data) <= 32768):
                self._items[-1].data += queued.data
                self._items[-1]._bus_sequence = queued._bus_sequence
            else:
                self._items.append(queued)
            self._pending += 1
            self._condition.notify_all()

    def status(self):
        with self._condition:
            return {'sequence': self.sequence, 'pending': self._pending, 'error': self.error,
                    'event_sequence': self.committed_event_sequence,
                    'durable': not self.error and self._pending == 0}

    def flush(self, timeout=5):
        barrier = _Barrier()
        with self._condition:
            if self._closed:
                return False
            # DREAM-593: asked to save now, so try now whatever the wait after the last failure says.
            self._retry_at = 0
            self._items.append(barrier)
            self._condition.notify_all()
        if barrier.wait(timeout):
            return barrier.saved
        # DREAM-603: nobody waits for this one any more. Left queued, every timed-out flush (one per view that
        # reconnects while a write hangs) added another, outside the bound on queued events.
        with self._condition:
            try:
                self._items.remove(barrier)
            except ValueError:
                pass
            # DREAM-614: its rows may have been written while it waited. With nothing queued and nothing at
            # the store, nothing is unsaved; the marker itself was the only thing keeping that count.
            if not self._writing and not any(not isinstance(item, _Barrier) for item in self._items):
                self._pending = 0
        return False

    def close(self):
        self.flush()
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        self._thread.join(timeout=2)

    def _tell(self):
        """Report the status to the views: every saved step, but one failure only once, not at each retry."""
        status = self.status()
        if status['error'] is not None and status['error'] == self._told:
            return
        self._told = status['error']
        if self.notify:
            try:
                self.notify(status)
            except Exception:
                pass    # DREAM-593: a view that cannot be told must not stop the saving

    def _run(self):
        while True:
            with self._condition:
                while not self._closed and (not self._items or time.monotonic() < self._retry_at):
                    self._condition.wait(max(0, self._retry_at - time.monotonic()) if self._items else None)
                if not self._items:
                    return
                # Coalesce a burst without blocking the agent publishing it.
                if getattr(self._items[0], 'kind', None) == 'text_delta':
                    self._condition.wait(self.interval)
                item = self._items.popleft()
                self._writing = not isinstance(item, _Barrier)
            if isinstance(item, _Barrier):
                with self._condition:
                    if not self._items:
                        self._pending = 0
                    item.saved = self.error is None
                item.set()
                self._tell()
                continue
            try:
                sequence = self.store.append(item) if item.kind != '_watermark' else None
            except Exception:
                with self._condition:
                    # DREAM-593: keep the row at the front and try again after a wait that doubles each time.
                    # Saving goes on from here as soon as storage answers again.
                    self._items.appendleft(item)
                    self._writing = False
                    self.error = UNAVAILABLE
                    self._wait = min(self.RETRY_MAX, self._wait * 2 or self.RETRY)
                    self._retry_at = time.monotonic() + self._wait
                    # DREAM-593: a flush waiting behind this row has its answer now: not saved.
                    waiting = [queued for queued in self._items if isinstance(queued, _Barrier)]
                    if waiting:
                        self._items = deque(queued for queued in self._items if not isinstance(queued, _Barrier))
                    stop = self._closed
                for barrier in waiting:
                    barrier.set()
                self._tell()
                if stop:
                    return      # DREAM-593: closing with storage still failing, nothing more can be written
                continue
            with self._condition:
                if sequence is not None:
                    self.sequence = sequence
                self.committed_event_sequence = item._bus_sequence
                self._writing = False
                self._wait = self._retry_at = 0
                if self._dropping and len(self._items) <= self.max_events // 2:
                    self._dropping = False
                if not self._dropping:
                    self.error = None
                # A coalesced row may represent many published deltas. The
                # counter is a dirty indicator, not a count of disk rows.
                if not self._items:
                    self._pending = 0
            self._tell()
