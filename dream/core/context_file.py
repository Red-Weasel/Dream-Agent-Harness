"""A model-editable projection of live messages, never a source of message authority.

The normal shell edits text here. Roles, calls and locked records come only from
the live conversation. Versions undo context edits, never tool side effects.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
from datetime import datetime, timezone

MAX_BYTES = 32 * 1024 * 1024
HEADER = '# Dream context-file v1\n'
END, EOF = '<<<end>>>', '<<<eof>>>'


class _ProjectionWriteError(OSError):
    """An attempted replacement, including its identity before any rename."""

    def __init__(self, identity):
        super().__init__('Context file storage could not be committed.')
        self.identity = identity


class ContextFileError(ValueError):
    """An edit or storage path was refused; the live conversation stays intact."""


@dataclass
class SyncResult:
    messages: list[dict]
    record: dict | None = None
    notice: str = ''


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _pinned(message):
    return message.get('role') in {'system', 'developer', 'user'} or message.get('name') == 'dream_council_context'


def _mirror_content(content):
    """Readable JSON projection only; original images remain in the live registry.

    Never decode images, resolve URLs or read sidecars. The fingerprint binds the
    marker to the complete original URL, including its MIME header. Every other
    content field stays visible and must still match exactly on import.
    """
    if isinstance(content, list):
        return [_mirror_content(item) for item in content]
    if not isinstance(content, dict):
        return content
    projected = {key: _mirror_content(value) for key, value in content.items()}
    if content.get('type') != 'image_url':
        return projected
    image = content.get('image_url')
    url = image.get('url') if isinstance(image, dict) else image
    match = re.match(r'data:(image/[a-z0-9.+-]+);base64,', url, re.IGNORECASE) if isinstance(url, str) else None
    if match is not None:
        marker = (f'[Image retained: {match.group(1)}; base64 chars={len(url) - match.end()}; '
                  f'sha256={_digest(url.encode("utf-8"))}]')
        projected['image_url'] = {**projected['image_url'], 'url': marker} if isinstance(image, dict) else marker
    return projected


def _body(message):
    content = message.get('content')
    return content if isinstance(content, str) else json.dumps(_mirror_content(content), ensure_ascii=False, separators=(',', ':'))


def _escape(text):
    return '\n'.join('\\' + line if line.startswith(('<<<', '\\')) else line for line in text.split('\n'))


def _unescape(text):
    return '\n'.join(line[1:] if line.startswith(('\\<<<', '\\\\')) else line for line in text.split('\n'))


def _paired(messages, groups=None, identify=id):
    """Only trusted call metadata is used. Keep each call and result group atomic."""
    out, index = [], 0
    while index < len(messages):
        message = messages[index]
        index += 1
        if message.get('role') == 'tool':
            continue
        out.append(message)
        if not message.get('tool_calls'):
            continue
        # Tool IDs can be reused in different rounds. Match only this assistant's
        # adjacent result group, never a conversation-wide ID dictionary.
        results, notes = [], []
        while index < len(messages):
            following = messages[index]
            if following.get('role') == 'tool': results.append(following)
            elif following.get('name') == 'dream_context_notes': notes.append(following)
            else: break
            index += 1
        for call in message.get('tool_calls') or []:
            identifier = call['id']
            result = next((m for m in results if m.get('tool_call_id') == identifier
                           and (groups is None or groups.get(identify(m)) == identify(message))), None)
            if result is not None: results.remove(result)
            out.append(result or {
                'role': 'tool', 'tool_call_id': identifier,
                'content': '[Result removed by a context edit; this call was not replayed.]'})
        out.extend(notes)
    return out


class ContextFile:
    def __init__(self, workspace: Path, session_id: str, *, size=None):
        self.workspace = Path(workspace).resolve()
        self.session_id = session_id
        session = (session_id if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,95}', session_id)
                   else _digest(session_id.encode())[:24])
        self.path = self.workspace / '.dream' / 'context' / (session + '.md')
        self.log_path = self.path.with_name(session + '-edits.jsonl')
        self.versions_path = self.path.with_name(session + '-versions')
        self.files_path = self.path.with_name(session + '-files')
        self._size = size or (lambda rows: (len(json.dumps(rows, ensure_ascii=False)) + 3) // 4)
        self._refs, self._records, self._headers = {}, {}, {}
        self._seq = 0
        self._canonical = None
        self._history = {}
        self.revision = 0
        self._maint_offset = 0   # DREAM-497 (Astra #6): rotating start of the review window
        self.events = []
        self._publication = None

    @contextmanager
    def _directory(self, *, create=True):
        """Pin each parent directory, refusing links even during concurrent swaps."""
        fd = os.open(self.workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name in ('.dream', 'context'):
                if create:
                    try: os.mkdir(name, 0o700, dir_fd=fd)
                    except FileExistsError: pass
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd); fd = child
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _snapshot(fd, name):
        leaf = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            info = os.fstat(leaf)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
                raise ContextFileError('Context storage must be one bounded regular file, without links.')
            with os.fdopen(os.dup(leaf), 'rb') as stream:
                data = stream.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ContextFileError('Context file exceeds the size limit.')
            return data, (info.st_dev, info.st_ino)
        finally:
            os.close(leaf)

    @staticmethod
    def _read(fd, name):
        return ContextFile._snapshot(fd, name)[0]

    @staticmethod
    def _write(fd, name, data, *, expected=None, on_replace=None):
        if len(data) > MAX_BYTES:
            raise ContextFileError('Context file exceeds the size limit.')
        # Existing destination links/special files are refused, not silently replaced.
        try: ContextFile._read(fd, name)
        except FileNotFoundError: pass
        temporary = '.tmp-' + secrets.token_hex(12)
        leaf = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        identity = None
        failure = None
        try:
            with os.fdopen(leaf, 'wb') as stream:
                info = os.fstat(stream.fileno())
                identity = (info.st_dev, info.st_ino)
                stream.write(data); stream.flush(); os.fsync(stream.fileno())
            if expected is not None:
                try:
                    current = ContextFile._snapshot(fd, name)
                except FileNotFoundError:
                    current = (None, None)
                if current != expected:
                    raise ContextFileError('Context recovery paused because the projection changed externally. '
                                           'Recovery checkpoints were preserved.')
            # Notify the transaction before rename: cleanup failures and process
            # interrupts must not hide ownership of an installed candidate.
            if on_replace is not None:
                on_replace(identity)
            os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
            return identity
        except OSError as exc:
            failure = exc
            raise _ProjectionWriteError(identity) from exc
        except BaseException as exc:
            failure = exc
            raise
        finally:
            try:
                os.unlink(temporary, dir_fd=fd)
            except FileNotFoundError:
                pass
            except BaseException as cleanup_error:
                if failure is not None and not isinstance(failure, Exception):
                    raise failure from cleanup_error
                raise

    def _checkpoint(self, fd, name, data):
        if data is None:
            return
        versions = os.open(self.versions_path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            try:
                if self._read(versions, name) == data:
                    os.fsync(versions)
                    return
            except FileNotFoundError:
                pass
            self._write(versions, name, data)
        finally:
            os.close(versions)

    def _restore_log(self, fd, entry):
        log = os.open(self.log_path.name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            current, identity = self._snapshot(fd, self.log_path.name)
            info = os.fstat(log)
            if (identity != entry['identity'] or identity != (info.st_dev, info.st_ino)
                    or not current.startswith(entry['before'])
                    or not entry['line'].startswith(current[len(entry['before']):])):
                raise ContextFileError('Context recovery paused because the edit log changed externally. '
                                       'An incomplete publication attempt may remain in the raw log; it was not applied. '
                                       'The pre-publication log checkpoint is preserved in the versions folder.')
            # Only our complete or partial append may be removed. External suffixes
            # and replacement files are retained, never silently truncated.
            os.ftruncate(log, len(entry['before']))
            os.fsync(log)
        finally:
            os.close(log)

    def _recover_publication(self, fd):
        transaction = self._publication
        if transaction is None:
            return
        errors = []
        if transaction['log_pending']:
            try:
                self._restore_log(fd, transaction['log'])
                transaction['log_pending'] = False
            except (OSError, ContextFileError) as exc:
                errors.append(exc)
        if transaction['projection_pending']:
            try:
                try:
                    actual, identity = self._snapshot(fd, self.path.name)
                except FileNotFoundError:
                    actual, identity = None, None
                if actual == transaction['before']:
                    # A previous rollback may have installed the right bytes but
                    # failed its durability barrier. Retry the barrier explicitly.
                    os.fsync(fd)
                elif identity == transaction['identity'] and actual == transaction['installed']:
                    if transaction['before'] is None:
                        os.unlink(self.path.name, dir_fd=fd)
                        os.fsync(fd)
                    else:
                        self._write(fd, self.path.name, transaction['before'], expected=(actual, identity))
                else:
                    recovery = ('remove the projection to restore its previous absence'
                                if transaction['before'] is None else 'restore the pending checkpoint')
                    raise ContextFileError('Context recovery paused because the projection changed externally. '
                                           'Recovery checkpoints were preserved in the versions folder; '
                                           f'{recovery} before retrying.')
                transaction['projection_pending'] = False
            except (OSError, ContextFileError) as exc:
                errors.append(exc)
        if errors:
            if any(isinstance(error, ContextFileError) for error in errors):
                raise next(error for error in errors if isinstance(error, ContextFileError))
            raise OSError('Context publication recovery is incomplete. Live conversation was retained; '
                          'recovery checkpoints were preserved. Retry when storage is available.') from errors[0]
        self._publication = None

    def _project(self, fd, data, actual, *, log=None, record=None):
        """Commit projection and optional audit append before granting authority.

        One bounded recovery fence survives a failed rollback. It is resolved
        before any subsequent parse, publication or rebase can use file bytes.
        """
        self._checkpoint(fd, 'publication-accepted.md', self._canonical)
        self._checkpoint(fd, 'publication-pending.md', actual)
        log_entry = None
        if log is not None:
            before, identity = self._snapshot(fd, self.log_path.name)
            info = os.fstat(log)
            if identity != (info.st_dev, info.st_ino):
                raise ContextFileError('Context edit log changed during publication.')
            line = (json.dumps(record) + '\n').encode()
            if len(before) + len(line) > MAX_BYTES:
                raise ContextFileError('Context edit log exceeds the size limit.')
            self._checkpoint(fd, 'publication-log.jsonl', before)
            log_entry = {'before': before, 'identity': identity, 'line': line}
        try:
            current, identity = self._snapshot(fd, self.path.name)
        except FileNotFoundError:
            current, identity = None, None
        if current != actual:
            raise ContextFileError('Context projection changed during publication; retry after reviewing the pending edit.')
        transaction = self._publication = {
            'before': actual, 'installed': data, 'identity': identity if data == actual else None,
            'projection_pending': True, 'log': log_entry, 'log_pending': False,
        }
        try:
            if data != actual:
                try:
                    transaction['identity'] = self._write(
                        fd, self.path.name, data, expected=(current, identity),
                        on_replace=lambda owned: transaction.update(identity=owned))
                except _ProjectionWriteError as exc:
                    transaction['identity'] = exc.identity
                    raise
            if log_entry is not None:
                current, identity = self._snapshot(fd, self.log_path.name)
                if current != log_entry['before'] or identity != log_entry['identity']:
                    raise ContextFileError('Context edit log changed during publication.')
                transaction['log_pending'] = True
                remaining = memoryview(log_entry['line'])
                while remaining:
                    written = os.write(log, remaining)
                    if written <= 0:
                        raise OSError('Context edit log write made no progress.')
                    remaining = remaining[written:]
                os.fsync(log)
                os.fsync(fd)
            self._publication = None
        except BaseException as failure:
            if transaction['identity'] is None and not transaction['log_pending']:
                # Validation/CAS refused before any candidate could be installed.
                # The intervening external edit remains an ordinary pending edit.
                self._publication = None
            else:
                try:
                    self._recover_publication(fd)
                except BaseException as recovery_error:
                    if not isinstance(failure, Exception):
                        raise failure from recovery_error
                    raise
            raise

    def _prune_refs(self, messages):
        """Drop obsolete identity-cache owners only after a successful commit.

        Undo maps retain their exact message objects and stable labels. Include
        the accepted system head too, although it is omitted from the projection.
        """
        retained = {id(message) for message in messages}
        retained.update(id(message) for message in self._records.values())
        for records, _ in self._history.values():
            retained.update(id(message) for message in records.values())
        self._refs = {key: value for key, value in self._refs.items() if key in retained}

    def _identifier(self, message):
        # Keep the original object alongside its ID so Python cannot reuse its id().
        record = self._refs.get(id(message))
        if record is None:
            self._seq += 1
            record = self._refs[id(message)] = (message, f'm{self._seq:06d}')
        return record[1]

    def _render(self, messages):
        if not messages or messages[0].get('role') != 'system' or any(m.get('role') == 'system' for m in messages[1:]):
            raise ContextFileError('Context editing requires one system head; live conversation retained.')
        records, headers, chunks = {}, {}, [HEADER]
        for message in messages:
            identifier = self._identifier(message)
            if message.get('role') == 'system':
                continue
            notes = message.get('name') == 'dream_context_notes' and message.get('role') == 'assistant'
            if notes:
                identifier, header = 'notes', '<<<notes>>>'
            else:
                role = message.get('role')
                header = f'<<<{identifier} {role}'
                if message.get('tool_calls'):
                    calls = ','.join(c['id'] + ':' + c['function']['name'] for c in message['tool_calls'])
                    # Header characters supplied by tools cannot create file delimiters.
                    header += ' calls=' + re.sub(r'[^A-Za-z0-9_:,.-]', '_', calls)
                if role == 'tool':
                    header += ' ' + re.sub(r'[^A-Za-z0-9_.:-]', '_', message['tool_call_id'])
                if not isinstance(message.get('content'), str): header += ' format=json'
                if _pinned(message): header += ' PINNED'
                header += '>>>'
            records[identifier] = message
            headers[identifier] = header
            chunks.append(header + '\n' + _escape(_body(message)) + '\n' + END + '\n')
        chunks.append(EOF + '\n')
        return ''.join(chunks).encode('utf-8'), records, headers

    def _parse(self, data, records, headers):
        try: text = data.decode('utf-8')
        except UnicodeError: raise ContextFileError('Context edit is not valid UTF-8.') from None
        if not text.startswith(HEADER) or not text.rstrip('\n').endswith(EOF):
            raise ContextFileError('Incomplete context file; retain the version header and final <<<eof>>>.')
        lines = text[len(HEADER):].splitlines(keepends=True)
        parsed, index, last = {}, 0, -1
        positions = {identifier: i for i, identifier in enumerate(records)}
        while index < len(lines):
            header = lines[index].rstrip('\n'); index += 1
            if not header: continue
            if header == EOF:
                if any(line.strip() for line in lines[index:]):
                    raise ContextFileError('Unexpected text after context end marker.')
                break
            match = re.fullmatch(r'<<<(m\d+)(?: [^\n]*)?>>>', header)
            identifier = 'notes' if header == '<<<notes>>>' else match.group(1) if match else None
            if identifier is None or identifier in parsed or (identifier != 'notes' and identifier not in records):
                raise ContextFileError('Unknown or duplicate context block; message authority cannot be added.')
            if identifier != 'notes':
                position = positions[identifier]
                if position <= last:
                    raise ContextFileError('Keep message labels in their original order.')
                last = position
                if header != headers[identifier] and not _pinned(records[identifier]):
                    raise ContextFileError('Context edits cannot change roles, call IDs or tool metadata.')
            body = []
            while index < len(lines) and lines[index].rstrip('\n') != END:
                if lines[index].startswith('<<<'):
                    raise ContextFileError('Incomplete context block; escape literal marker lines with a backslash.')
                body.append(lines[index]); index += 1
            if index == len(lines): raise ContextFileError('Missing context block end marker.')
            index += 1
            value = ''.join(body)
            if not value.endswith('\n'): raise ContextFileError('Incomplete context block body.')
            value = _unescape(value[:-1])
            if identifier != 'notes' and not isinstance(records[identifier].get('content'), str):
                try: value = json.loads(value)
                except (ValueError, TypeError): raise ContextFileError('Invalid structured message content.') from None
                # Both the readable mirror and older full-JSON mirrors are
                # accepted only as exact projections of trusted live content.
                # Never promote an image marker or arbitrary file JSON to authority.
                original = records[identifier].get('content')
                if value != original and value != _mirror_content(original):
                    raise ContextFileError('Structured message content is retained; edit text-only blocks instead.')
                value = original
            parsed[identifier] = (header, value)
        return parsed

    def publish(self, messages):
        """Append new authoritative records, but never overwrite a pending shell edit."""
        with self._directory() as fd:
            self._recover_publication(fd)
            for folder in (self.files_path.name, self.versions_path.name):
                try: os.mkdir(folder, 0o700, dir_fd=fd)
                except FileExistsError: pass
                sub = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(sub)
            try: actual = self._read(fd, self.path.name)
            except FileNotFoundError: actual = None
            if self._canonical is not None and actual is not None and actual != self._canonical:
                return False
            data, records, headers = self._render(messages)
            if data != actual:
                self._project(fd, data, actual)
            self._canonical, self._records, self._headers = data, records, headers
            self._prune_refs(messages)
            return True

    def rebase(self, messages):
        """Resume from live messages, preserving paused projections as recovery files.

        Paused shell edits and pre-pause undo registries cannot become authority
        after ordinary compaction has changed the conversation. Archive both the
        last accepted projection and any pending bytes before replacing the file.
        A failed archive or publication leaves the trusted registry unchanged.
        """
        with self._directory() as fd:
            self._recover_publication(fd)
            data, records, headers = self._render(messages)
            try:
                actual = self._read(fd, self.path.name)
            except FileNotFoundError:
                actual = None
            versions = os.open(self.versions_path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                nonce = secrets.token_hex(12)
                for label, previous in (('accepted', self._canonical), ('pending', actual)):
                    if previous is not None and (label != 'pending' or previous != self._canonical):
                        self._write(versions, f'resume-{nonce}-{label}.md', previous)
            finally:
                os.close(versions)
            self._project(fd, data, actual)
        self._canonical, self._records, self._headers = data, records, headers
        self._history.clear()
        self._prune_refs(messages)
        return SyncResult(messages, notice='CLM resumed from the current conversation. Previous context files were preserved for recovery.')

    def reconcile(self, messages, *, defer=False, _proposal=None):
        if defer:
            return SyncResult(messages)
        if self._canonical is None:
            self.publish(messages)
            return SyncResult(messages)
        with self._directory() as fd:
            self._recover_publication(fd)
            try: data = self._read(fd, self.path.name)
            except FileNotFoundError:
                raise ContextFileError('Context file was deleted; live conversation retained.') from None
            actual = data
            if _proposal is not None:
                if actual != self._canonical:
                    raise ContextFileError('A pending context edit must be reviewed before maintenance.')
                data = _proposal
            if data == self._canonical:
                return SyncResult(messages)
            undo = _digest(data) in self._history
            records, headers = self._history[_digest(data)] if undo else (self._records, self._headers)
            parsed = self._parse(data, records, headers)
            current = {self._identifier(m): m for m in messages}
            restored, edited, deleted, imported = [], [], [], []
            for identifier, original in records.items():
                trusted = current.get(identifier, original)
                entry = parsed.get(identifier)
                if _pinned(trusted):
                    if entry is None or entry != (headers[identifier], trusted.get('content')):
                        restored.append(identifier)
                    imported.append(trusted)
                elif entry is None:
                    deleted.append(identifier)
                elif entry[1] == trusted.get('content'):
                    imported.append(trusted)
                else:
                    replacement = {**trusted, 'content': entry[1]}
                    self._refs[id(replacement)] = (replacement, self._identifier(trusted))
                    imported.append(replacement); edited.append(identifier)
            added = []
            if 'notes' in parsed and 'notes' not in records:
                imported.append({'role': 'assistant', 'name': 'dream_context_notes', 'content': parsed['notes'][1]})
                added.append('notes')
            # New tool results and owner messages were never in the edited revision.
            imported += [m for m in messages if m.get('role') != 'system' and self._identifier(m) not in records
                         and not (m.get('name') == 'dream_context_notes' and 'notes' in records)]
            def groups(rows):
                out, parent = {}, None
                for message in rows:
                    if message.get('role') == 'tool':
                        out[self._identifier(message)] = parent
                    else:
                        parent = self._identifier(message) if message.get('tool_calls') else None
                return out
            association = {**groups(records.values()), **groups(messages)}
            candidate = [messages[0], *_paired(imported, association, self._identifier)]
            first = next((i for i, (a, b) in enumerate(zip(messages, candidate)) if a != b),
                         min(len(messages), len(candidate)))
            record = {'event': 'context_edit', 'time': datetime.now(timezone.utc).isoformat(),
                      'revision': self.revision + 1, 'tokens_before': self._size(messages),
                      'tokens_after': self._size(candidate), 'token_source': 'estimate',
                      'first_changed_message': first, 'deleted': deleted, 'edited': edited,
                      'added': added, 'pinned_restored': restored, 'undo': undo,
                      'changes': [{'id': identifier,
                                   'before': _body(records[identifier])[:2000],
                                   'after': str(parsed[identifier][1])[:2000],
                                   'truncated': len(_body(records[identifier])) > 2000 or len(str(parsed[identifier][1])) > 2000}
                                  for identifier in edited[:16]]}
            new_data, new_records, new_headers = self._render(candidate)
            # Keep the previous exported projection and its trusted registry for shell-copy undo.
            versions = os.open(self.versions_path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                self._write(versions, f'{self.revision:06d}-{_digest(self._canonical)[:12]}.md', self._canonical)
            finally: os.close(versions)
            log = os.open(self.log_path.name, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                          0o600, dir_fd=fd)
            try:
                info = os.fstat(log)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ContextFileError('Context edit log must be an unlinked regular file.')
                # Publication and audit append share one failure boundary.
                self._project(fd, new_data, actual, log=log, record=record)
            finally: os.close(log)
            self._history[_digest(self._canonical)] = (dict(self._records), dict(self._headers))
            self._canonical, self._records, self._headers = new_data, new_records, new_headers
            self.revision += 1
            self.events = (self.events + [record])[-100:]
            self._prune_refs(candidate)
            notice = ('Context edit applied.' + (' Restored PINNED blocks: ' + ', '.join(restored) + '.' if restored else ''))
            return SyncResult(candidate, record, notice)

    def record_maintenance(self, record):
        """Journal reviews (including no-op/failure) without changing live authority."""
        with self._directory() as fd:
            self._recover_publication(fd)
            actual = self._read(fd, self.path.name)
            if self._canonical is None or actual != self._canonical:
                return False
            log = os.open(self.log_path.name, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                          0o600, dir_fd=fd)
            try:
                info = os.fstat(log)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ContextFileError('Context maintenance log must be an unlinked regular file.')
                self._project(fd, actual, actual, log=log, record=record)
            finally:
                os.close(log)
        return True

    @staticmethod
    def _messages_digest(messages):
        return _digest(json.dumps(messages, sort_keys=True, ensure_ascii=False,
                                  separators=(',', ':')).encode())

    def maintenance_snapshot(self, messages, *, limit=48_000):
        """Bounded text-only proposal input; authoritative metadata stays in this registry."""
        if not self.publish(messages):
            raise ContextFileError('A pending context edit must be reviewed before maintenance.')
        latest = max((i for i, m in enumerate(messages) if m.get('role') == 'assistant'), default=-1)
        eligible = [i for i, message in enumerate(messages)
                    if not (_pinned(message) or i == latest or message.get('tool_calls')
                            or message.get('_provider') or not isinstance(message.get('content'), str)
                            or not message.get('content'))]
        blocks, used, tails = [], 0, {}
        # DREAM-497 (Astra #6): advance a forward review window through the eligible blocks across passes, so a large
        # EARLY block cannot starve later material of review forever (apply_proposal only allows SHRINKING, so an
        # un-shrinkable early block used to be re-selected every pass while later blocks were never reviewed). Start
        # where the last pass stopped and wrap at the end; the first pass still begins at the oldest block.
        start = self._maint_offset if 0 <= self._maint_offset < len(eligible) else 0
        stop = len(eligible)
        for pos in range(start, len(eligible)):
            i = eligible[pos]
            message = messages[i]
            content = message['content']
            remaining = limit - used
            if remaining <= 0 or len(blocks) >= 128:
                stop = pos
                break
            identifier = 'notes' if message.get('name') == 'dream_context_notes' else self._identifier(message)
            excerpt = content[:remaining]
            blocks.append({'id': identifier, 'text': excerpt})
            if len(excerpt) < len(content):
                tails[identifier] = content[len(excerpt):]
            used += len(excerpt)
        self._maint_offset = stop % len(eligible) if eligible else 0
        return {'revision': self.revision, 'digest': self._messages_digest(messages),
                'count': len(messages), 'blocks': blocks, '_tails': tails, 'tokens': self._size(messages)}

    def apply_proposal(self, messages, snapshot, proposal):
        """Compare-and-swap a bounded proposal; appended live records remain untouched."""
        if (snapshot['revision'] != self.revision or len(messages) < snapshot['count']
                or self._messages_digest(messages[:snapshot['count']]) != snapshot['digest']):
            raise ContextFileError('Maintenance snapshot is stale; live context was retained.')
        if not isinstance(proposal, dict) or set(proposal) - {'edits'}:
            raise ContextFileError('Maintenance must return only an edits list.')
        edits = proposal.get('edits')
        if not isinstance(edits, list) or len(edits) > 128:
            raise ContextFileError('Maintenance edits must be a bounded list.')
        allowed = {block['id']: block['text'] for block in snapshot['blocks']}
        replacements = {}
        for edit in edits:
            if (not isinstance(edit, dict) or set(edit) != {'id', 'text'}
                    or not isinstance(edit['id'], str) or edit['id'] not in allowed
                    or edit['id'] in replacements or not isinstance(edit['text'], str)
                    or len(edit['text']) > len(allowed[edit['id']])):
                raise ContextFileError('Maintenance attempted an invalid or protected block edit.')
            replacements[edit['id']] = edit['text'] + snapshot.get('_tails', {}).get(edit['id'], '')
        if not self.publish(messages):
            raise ContextFileError('A pending context edit must be reviewed before maintenance.')
        chunks = [HEADER]
        for identifier, message in self._records.items():
            text = replacements.get(identifier, _body(message))
            chunks.append(self._headers[identifier] + '\n' + _escape(text) + '\n' + END + '\n')
        chunks.append(EOF + '\n')
        return self.reconcile(messages, _proposal=''.join(chunks).encode())

    def view(self, *, limit=160_000):
        """A bounded, read-only view. No path is accepted from an HTTP caller."""
        with self._directory(create=False) as fd:
            actual = self._read(fd, self.path.name)
        # The accepted live projection and an unaccepted shell edit are different.
        text = (self._canonical or b'').decode('utf-8')
        return {'path': str(self.path), 'files_path': str(self.files_path),
                'versions_path': str(self.versions_path), 'revision': self.revision,
                'text': text[:limit], 'truncated': len(text) > limit,
                'pending': actual != self._canonical or self._publication is not None, 'history': list(self.events),
                'message_count': len(self._records), 'session_id': self.session_id}

    def guidance(self):
        return (f'\n\n## Live context file\nYour conversation context is mirrored at {self.path}. '
                f'Edit it with normal shell commands: cut finished work, shorten old outputs, maintain a '
                f'<<<notes>>> block, or move large outputs into {self.files_path} and read/search them later. '
                'Keep the version header, message labels, block ends and final <<<eof>>> intact. '
                'Edit text bodies or remove whole blocks. PINNED blocks are restored; roles and tool metadata '
                'stay authoritative. Notes become your own assistant words. Edits apply before the next request. '
                'Editing early context makes the server re-read everything after it, which can take minutes: '
                'batch edits and prefer late blocks. Copy a prior file from '
                f'{self.versions_path} over the context file to undo an edit in this running session. '
                'Undo changes context only, never tool effects. Existing overflow handling remains the safety net.')
