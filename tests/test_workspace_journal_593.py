"""DREAM-593: one failed display checkpoint must not end saving for the rest of the conversation.

The journal used to store an error at the first failed write and then refuse every later event and flush, even when
storage answered again a moment later: the chat went on for hours with nothing of its display saved. Now the row
that could not be written is kept and tried again (waiting longer each time), saving goes on once a write succeeds,
and events that had to be dropped leave one visible row in the saved display.

The real WorkspaceState, with writes that can be made to fail the way a missing or full disk does.
"""
import time
from types import SimpleNamespace as Event

import pytest

from dream.gui.workspace_journal import WorkspaceJournal
from dream.gui.workspace_state import WorkspaceState


GAP = '[Some of this conversation could not be saved to the display history here.]'


@pytest.fixture(autouse=True)
def quick_retries(monkeypatch):
    # the wait after a first failed write: a quarter of a second outside tests
    monkeypatch.setattr(WorkspaceJournal, 'RETRY', .01, raising=False)


class Disk:
    """The real store; while `down`, every write fails."""
    def __init__(self, state):
        self.state, self.down, self.attempts = state, False, 0

    def snapshot(self, *args):
        return self.state.snapshot(*args)

    def append(self, event):
        self.attempts += 1
        if self.down:
            raise OSError('No space left on device')
        return self.state.append(event)


@pytest.fixture
def disk(tmp_path):
    workspace = tmp_path / 'repo'
    workspace.mkdir()
    state = WorkspaceState(tmp_path / 'state', 'conversation', workspace)
    yield Disk(state)
    state.close()


def said(text):
    return Event(kind='user', data=text)


def saved(disk):
    return [row['data'] for row in disk.state.snapshot()['events']]


def wait_for(check, seconds=1):
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, 'timed out waiting for the journal'
        time.sleep(.005)


def test_saving_goes_on_after_a_failed_write(disk):
    journal = WorkspaceJournal(disk)
    try:
        disk.down = True
        journal.append(said('one'))
        assert not journal.flush()
        assert journal.status()['error'] and not journal.status()['durable']
        journal.append(said('two'))                 # arrives while storage is still down: kept, not refused
        disk.down = False
        journal.append(said('three'))
        assert journal.flush()
        assert saved(disk) == ['one', 'two', 'three']   # nothing lost, nothing written twice, in order
        status = journal.status()
        assert status['error'] is None and status['durable']
    finally:
        journal.close()


def test_storage_that_answers_again_is_used_without_waiting_for_a_new_event(disk):
    journal = WorkspaceJournal(disk)
    try:
        disk.down = True
        journal.append(said('the last words of the turn'))
        assert not journal.flush()
        disk.down = False
        wait_for(lambda: journal.status()['durable'])       # no append, no flush: the journal tries again itself
        assert saved(disk) == ['the last words of the turn']
    finally:
        journal.close()


def test_a_dead_disk_is_tried_with_growing_waits_and_reported_once(disk):
    told = []
    journal = WorkspaceJournal(disk, told.append)
    disk.down = True
    journal.append(said('unsaved'))
    time.sleep(.2)
    # waits of .01, .02, .04, .08 ... seconds between attempts: a handful in this time, never a busy loop
    assert 2 <= disk.attempts < 20
    errors = [status['error'] for status in told if status['error']]
    assert len(errors) == 1                         # one notice in the chat, not one per attempt
    assert 'No space left' not in errors[0]
    journal.close()
    assert not journal._thread.is_alive()           # closing with storage still down does not hang


def test_events_dropped_for_good_leave_one_visible_row(disk):
    journal = WorkspaceJournal(disk, max_events=4)
    try:
        disk.down = True
        for number in range(10):                    # more than the journal keeps while storage is down
            journal.append(said(str(number)))
        assert not journal.flush()
        disk.down = False
        assert journal.flush()
        journal.append(said('after'))
        assert journal.flush()
        rows = saved(disk)
        assert rows.count(GAP) == 1
        kept = rows[:rows.index(GAP)]
        assert 4 <= len(kept) < 10 and kept == [str(number) for number in range(len(kept))]
        assert rows[rows.index(GAP) + 1:] == ['after']
        assert journal.status()['error'] is None
    finally:
        journal.close()


def test_one_event_that_cannot_be_saved_is_a_gap_not_the_end(disk):
    journal = WorkspaceJournal(disk)
    try:
        journal.append(Event(kind='turn_timing', data={'elapsed': float('nan')}))   # the store cannot encode it
        journal.append(said('still saved'))
        assert journal.flush()
        assert saved(disk) == [GAP, 'still saved']
        assert journal.status()['error'] is None
    finally:
        journal.close()


def test_a_reset_is_never_the_event_that_is_dropped(disk):
    journal = WorkspaceJournal(disk, max_events=4)
    try:
        disk.down = True
        for number in range(10):
            journal.append(said(str(number)))
        journal.append(Event(kind='history', data={'events': [{'kind': 'user', 'data': 'a new chat'}],
                                                   'trimmed': False}))
        disk.down = False
        assert journal.flush()
        assert saved(disk) == ['a new chat']        # the display of the chat before the reset is not kept under it
    finally:
        journal.close()
