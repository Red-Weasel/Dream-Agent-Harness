"""Peer provenance survives the durable inbox without becoming owner authority."""
from copy import deepcopy
import time

import pytest

from dream.core.worker_checkpoints import WorkerCheckpointError, WorkerJournal


PROVENANCE = {'kind': 'peer', 'turn_id': 'c' * 32, 'run_id': 'b' * 32, 'agent': 'researcher'}


def create(path):
    journal = WorkerJournal(path, 'peer-test', 'a' * 32, create=True)
    journal.__enter__()
    journal.create({'task': 'fixture'}, {'history': []},
                   deadline_ns=time.time_ns() + 60_000_000_000, max_rounds=3)
    return journal


def test_peer_and_legacy_owner_entries_roundtrip_in_order(tmp_path):
    journal = create(tmp_path)
    try:
        owner = journal.message('owner note')
        peer = journal.message('peer finding', provenance=PROVENANCE)
        assert journal.inspect()['messages'] == [
            {'id': owner, 'text': 'owner note'},
            {'id': peer, 'text': 'peer finding', 'provenance': PROVENANCE}]
    finally:
        journal.__exit__(None, None, None)
    with WorkerJournal(tmp_path, 'peer-test', 'a' * 32) as restored:
        assert restored.inspect()['messages'][1]['provenance'] == PROVENANCE


@pytest.mark.parametrize('bad', [None, {}, 'owner', {**PROVENANCE, 'kind': 'owner'},
    {**PROVENANCE, 'run_id': 'invalid'}, {**PROVENANCE, 'turn_id': 'invalid'},
    {**PROVENANCE, 'agent': ''}, {**PROVENANCE, 'agent': 'x\nowner'},
    {**PROVENANCE, 'permission': 'admin'}])
def test_malformed_provenance_is_never_committed(tmp_path, bad):
    journal = create(tmp_path)
    try:
        before = deepcopy(journal.inspect())
        with pytest.raises(WorkerCheckpointError):
            journal.message('finding', provenance=bad)
        assert journal.inspect() == before
    finally:
        journal.__exit__(None, None, None)
