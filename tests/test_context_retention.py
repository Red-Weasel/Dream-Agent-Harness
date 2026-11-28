"""Context identity caches retain current and undoable messages, not obsolete ones."""
import gc
import os
import weakref

import pytest

from dream.core.context_file import ContextFile


class Message(dict):
    """Weak-referenceable message for observable ownership tests."""


def live_messages():
    return [Message(role='system', content='Rules'),
            Message(role='user', content='Keep owner request'),
            Message(role='assistant', content='Original assistant response')]


def edit_assistant(mirror, value):
    identifier = next(key for key, value in mirror._records.items() if value['role'] == 'assistant')
    header = mirror._headers[identifier]
    source = mirror.path.read_text()
    start = source.index(header) + len(header) + 1
    stop = source.index('\n<<<end>>>', start)
    mirror.path.write_text(source[:start] + value + source[stop:])


def test_successive_publication_releases_superseded_messages_and_preserves_labels(tmp_path):
    mirror = ContextFile(tmp_path, 's')
    base = live_messages()[:2]
    probes = []
    previous_sequence = 0
    fixed_ids = None
    for index in range(100):
        candidate = Message(role='assistant', content=f'{index}: ' + 'x' * 32768)
        probes.append(weakref.ref(candidate))
        live = [*base, candidate]
        assert mirror.publish(live)
        identifiers = tuple(mirror._identifier(message) for message in base)
        if fixed_ids is None:
            fixed_ids = identifiers
        assert identifiers == fixed_ids
        assert mirror._seq > previous_sequence
        previous_sequence = mirror._seq
    del candidate
    gc.collect()
    assert sum(probe() is not None for probe in probes) == 1
    assert len(mirror._refs) == len(live) == 3
    assert not mirror._history
    assert mirror.reconcile(live).messages == live
    mirror.rebase(base)
    del live
    gc.collect()
    assert all(probe() is None for probe in probes)
    assert len(mirror._refs) == 2 and mirror._seq == previous_sequence
    assert tuple(mirror._identifier(message) for message in base) == fixed_ids


def test_undo_history_keeps_old_objects_and_all_labels_until_existing_rebase_boundary(tmp_path):
    mirror = ContextFile(tmp_path, 's')
    live = live_messages()
    original = weakref.ref(live[-1])
    mirror.publish(live)
    initial = mirror.path.read_bytes()
    assistant_id = mirror._identifier(live[-1])
    edit_assistant(mirror, 'First edited response')
    live = mirror.reconcile(live).messages
    first_edit = mirror.path.read_bytes()
    assert mirror._identifier(live[-1]) == assistant_id
    edit_assistant(mirror, 'Second edited response')
    live = mirror.reconcile(live).messages
    mirror.publish(live)
    gc.collect()
    assert original() is not None
    assert len(mirror._history) == 2
    mirror.path.write_bytes(initial)
    live = mirror.reconcile(live).messages
    assert live[-1]['content'] == 'Original assistant response'
    assert mirror._identifier(live[-1]) == assistant_id
    mirror.path.write_bytes(first_edit)
    live = mirror.reconcile(live).messages
    assert live[-1]['content'] == 'First edited response'
    assert mirror._identifier(live[-1]) == assistant_id
    # Existing rebase policy clears history; only then may those originals die.
    live = live[:2]
    sequence = mirror._seq
    mirror.rebase(live)
    gc.collect()
    assert original() is None
    assert not mirror._history and len(mirror._refs) == 2
    assert mirror._seq == sequence


def test_failed_publication_preserves_accepted_and_history_refs_until_success(tmp_path, monkeypatch):
    mirror = ContextFile(tmp_path, 's')
    live = live_messages()
    original = weakref.ref(live[-1])
    mirror.publish(live)
    edit_assistant(mirror, 'Accepted edited response')
    live = mirror.reconcile(live).messages
    records_before = dict(mirror._records)
    history_before = dict(mirror._history)
    accepted_ids = set(mirror._refs)
    replacement = [*live[:2], Message(role='assistant', content='New candidate')]
    real_replace = os.replace

    def fail(source, destination, **kwargs):
        if destination == mirror.path.name:
            raise OSError('Publication failed')
        return real_replace(source, destination, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'replace', fail)
        with pytest.raises(OSError):
            mirror.publish(replacement)
    assert accepted_ids <= mirror._refs.keys()
    assert mirror._records == records_before and mirror._history == history_before
    gc.collect()
    assert original() is not None
    assert mirror.publish(replacement)
    assert all(id(message) in mirror._refs for records, _ in mirror._history.values() for message in records.values())
    assert all(id(message) in mirror._refs for message in replacement)


def test_failed_candidate_is_collectible_after_next_successful_commit(tmp_path, monkeypatch):
    mirror = ContextFile(tmp_path, 's')
    live = live_messages()
    mirror.publish(live)
    candidate = Message(role='assistant', content='Failed candidate payload' * 2000)
    probe = weakref.ref(candidate)
    replacement = [*live[:2], candidate]
    real_replace = os.replace

    def fail(source, destination, **kwargs):
        if destination == mirror.path.name:
            raise OSError('Publication failed before rename')
        return real_replace(source, destination, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'replace', fail)
        with pytest.raises(OSError):
            mirror.publish(replacement)
    del candidate, replacement
    gc.collect()
    assert probe() is not None
    sequence = mirror._seq
    assert mirror.publish(live)
    gc.collect()
    assert probe() is None and len(mirror._refs) == 3
    assert mirror._seq == sequence
    assert mirror.reconcile(live).messages == live
