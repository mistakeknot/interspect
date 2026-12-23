#!/usr/bin/env python3
"""Decides which kernel, review and interlab records to store next, and how far each
source's position may move afterwards. It reads stdin and prints; it opens no file.

The rules, which hooks/lib-interspect.sh relies on:
- A position is checked as the bytes `ic` printed. The shell drops NUL bytes, so
  after `$(...)` a damaged position can look sound.
- Records are taken in id order within each source, whatever order they arrive in,
  so a position never passes a record that was not read.
- A position moves only past records reported as done.
- Each record has a key that stays the same when it is read again, so storing it
  twice can be refused.
"""
import hashlib
import json
import math
import os
import re
import sys

import interspect_gate as gate

MAX_ID = 2**63 - 1
SOURCES = ('phase', 'dispatch', 'interspect', 'discovery', 'review', 'coordination')
BATCH = 100
# The fields that say which record this is. Ids alone start again when a database is
# recreated, and other fields may change between two reads.
IDENTITY = {
    'events': ('id', 'timestamp', 'source', 'type', 'run_id', 'from_state', 'to_state'),
    'review': ('id', 'timestamp', 'event_type', 'finding_id', 'session_id'),
    'interlab': ('id', 'created_at', 'campaign_id', 'task_type'),
}


class Pairs(list):
    """A JSON object with its repeated names still visible."""


def _refuse_constant(value):
    raise ValueError(value)


def parse_event_position(raw):
    """Returns {source: id}. ic starts every source again from 0 when any part of a
    position is invalid. It matches names without regard to case and the last one
    wins, so repeated names and a source's name in another case are refused. A source
    missing from an older position counts as 0, but phase and dispatch have always
    been there."""
    pairs = json.loads(raw.decode('utf-8'), object_pairs_hook=Pairs, parse_constant=_refuse_constant)
    if not isinstance(pairs, Pairs):
        raise ValueError('position is not an object')
    folded = [key.casefold() for key, _ in pairs]
    if len(set(folded)) != len(folded):
        raise ValueError('repeated name')
    if any(fold in SOURCES and key != fold for fold, (key, _) in zip(folded, pairs)):
        raise ValueError('source name in another case')
    found = {key: value for key, value in pairs if key in SOURCES}
    if not {'phase', 'dispatch'} <= found.keys():
        raise ValueError('source missing')
    if any(type(value) is not int or not 0 <= value <= MAX_ID for value in found.values()):
        raise ValueError('invalid id')
    return {source: found.get(source, 0) for source in SOURCES}


def parse_position(kind, raw):
    # `ic state get` adds one newline to what was saved.
    raw = raw.removesuffix(b'\n')
    if kind == 'events':
        return parse_event_position(raw)
    if re.fullmatch(rb'0|[1-9][0-9]{0,18}', raw) is None or int(raw) > MAX_ID:
        raise ValueError('invalid id')
    return {kind: int(raw)}


def format_position(kind, position):
    # Fixed names in a fixed order: the shell reads the numbers back by place.
    return json.dumps(position, separators=(',', ':')) if kind == 'events' else str(position[kind])


def record_id(value):
    if type(value) is str and re.fullmatch(r'[1-9][0-9]{0,18}', value):
        value = int(value)
    if type(value) is not int or not 0 < value <= MAX_ID:
        raise ValueError('record without a usable id')
    return value


def read_records(kind, raw):
    """Fails unless every record can be read: one that cannot be placed could be
    passed over unseen."""
    text = raw.decode('utf-8', 'replace')
    if kind == 'interlab':
        records = json.loads(text) if text.strip() else []
    else:
        records = [gate.parse_object(line) for line in text.split('\n') if line.strip()]
    if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
        raise ValueError('unexpected output')
    return records


def interlab_request(row, session):
    """A winning mutation is a PATTERN, not an agent's accuracy: rows carry no agent,
    so naming one would invent a link the data does not have."""
    task = row.get('task_type')
    if task is None or task == '':
        return []
    quality = row.get('quality_signal')
    quality = 0 if quality is None else quality
    if type(task) is not str or type(quality) not in (int, float) or not math.isfinite(quality):
        raise ValueError('invalid mutation')
    text = {key: row.get(key) or '' for key in ('hypothesis', 'campaign_id', 'created_at')}
    if any(type(value) is not str for value in text.values()):
        raise ValueError('invalid mutation')
    task.encode()  # a lone surrogate would stop the whole batch when it is printed
    context = dict(mutation_id=row['id'], hypothesis=text['hypothesis'], quality_signal=quality,
                   campaign_id=text['campaign_id'], created_at=text['created_at'])
    return [dict(session_id=session, source='interlab:' + re.sub(r'[\x00-\x1f\x7f]', ' ', task),
                 event='mutation_best', override_reason='', context=json.dumps(context),
                 source_kind='pattern', source_event_id=str(row['id']), source_table='mutations')]


def requests_for(kind, record, session):
    if kind == 'interlab':
        return interlab_request(record, session)
    raw = json.dumps(record)
    if kind == 'events':
        return [gate.kernel_event_request(raw, session)]
    if record.get('event_type') == 'execution_defect':
        return [gate.execution_defect_request(raw)]
    return gate.disagreement_requests(raw)


def plan(kind, saved, session, raw):
    """Yields tab-separated steps for the shell:
    store <source> <id> <key> <request> <diagnostic> <sanitize-as-source>
    refuse <source> <id> <key>      the record can never become evidence
    done <source> <id>              every earlier step for this record is settled
    """
    position = parse_position(kind, saved.encode())
    waiting = {source: [] for source in position}
    unknown = 0
    for record in read_records(kind, raw):
        source = record.get('source') if kind == 'events' else kind
        if type(source) is not str or source not in waiting:
            unknown += 1  # ic keeps no position for it, so it cannot be marked as read
            continue
        record['id'] = record_id(record.get('id'))
        if record['id'] > position[source]:
            waiting[source].append(record)
    if unknown:
        print(f'interspect: {unknown} kernel event(s) from an unknown source were not read', file=sys.stderr)
    ranked = []
    for order, source in enumerate(waiting):
        records = sorted(waiting[source], key=lambda r: r['id'])
        ranked += [((rank, order), source, record) for rank, record in enumerate(records)]
    # Taking turns, so that a long queue in one source does not hold up the others.
    ranked.sort(key=lambda item: item[0])
    for _, source, record in ranked[:BATCH]:
        number = record['id']

        def key(part):
            identity = [kind, *(record.get(name) for name in IDENTITY[kind]), part]
            return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

        try:
            requests = requests_for(kind, record, session)
            for request in requests:
                gate.classify(request)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            yield 'refuse', source, number, key('')
        else:
            for request in requests:
                encoded = json.dumps(request)
                part = json.dumps(request['source'])
                if kind == 'interlab':
                    yield 'store', source, number, key(part), encoded, request['context'], request['source']
                else:
                    yield 'store', source, number, key(part), encoded, encoded, '-'
        yield 'done', source, number


def advance(kind, saved, done):
    """The position after the records in `done`, never lower than the saved one.
    None if it does not change."""
    position = parse_position(kind, saved.encode())
    moved = dict(position)
    for line in done.splitlines():
        source, number = line.split()
        moved[source] = max(moved[source], record_id(number))
    return None if moved == position else format_position(kind, moved)


def run_project(root, raw):
    """How the newest active run in this folder spells the project path. `ic` compares
    paths as text, so a run started through a link is not found through the folder."""
    runs = json.loads(raw)
    if not isinstance(runs, list):
        raise ValueError('invalid run list')
    for run in runs:  # newest first
        project = run.get('project_dir') if isinstance(run, dict) else None
        if type(project) is not str or not os.path.isabs(project) or '\n' in project:
            continue
        try:
            if os.path.samefile(project, root):
                return project
        except (OSError, ValueError):
            continue
    return None


def main():
    operation, kind, *rest = sys.argv[1:]
    raw = sys.stdin.buffer.read()
    try:
        if operation == 'position':
            print(format_position(kind, parse_position(kind, raw)))
        elif operation == 'plan':
            # Nothing is printed unless the whole batch could be read.
            for step in list(plan(kind, rest[0], rest[1], raw)):
                print('\t'.join(str(part) for part in step))
        elif operation == 'run-project':
            project = run_project(kind, raw)
            if project is None:
                return 1
            print(project)
        elif operation == 'advance':
            moved = advance(kind, rest[0], raw.decode('ascii'))
            if moved is not None:
                print(moved)
        else:
            raise ValueError('unknown operation')
    except (ValueError, RecursionError) as error:
        # Never print the values themselves.
        print(f'interspect intake: {operation} failed ({type(error).__name__})', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
