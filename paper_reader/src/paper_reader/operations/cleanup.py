"""Explicit duplicate preservation and trashing through the existing executor."""
from dataclasses import dataclass
import json

from pydantic import TypeAdapter

from paper_reader.official.client import _item
from paper_reader.official.files import fingerprint_pdf
from paper_reader.official.models import AttachmentParentPatch, ItemTag, KeeperPatch, TrashPatch
from paper_reader.operations.contracts import (ChangePlan, CleanupOperation, CleanupPair,
    ItemPrecondition, MoveAttachment, TrashItem, UpdateKeeper, WorkflowError)
from paper_reader.storage import canonical_json_bytes, new_random_id, rfc3339_utc


@dataclass(frozen=True)
class CleanupBinding:
    operation: CleanupOperation
    pair: CleanupPair


def _items(pair):
    return {item.key: item for item in (pair.keeper, pair.discard,
                                       *pair.keeper_children, *pair.discard_children)}


def _steps(pair):
    """Derive only the three approved kinds of patch, retaining all other data."""
    items = _items(pair)
    if (len(items) != 2 + len(pair.keeper_children) + len(pair.discard_children)
            or pair.keeper.data.parent_key or pair.discard.data.parent_key
            or pair.keeper.data.item_type in ('note', 'attachment', 'annotation')
            or pair.discard.data.item_type in ('note', 'attachment', 'annotation')):
        raise WorkflowError('verification_failed', 'cleanup requires two distinct bibliography parents')
    for item in items.values():
        if _item(item.raw_json) != item or item.raw_json['data'].get('deleted', False):
            raise WorkflowError('verification_failed', 'cleanup snapshot is inconsistent or trashed')
    for parent, children in ((pair.keeper, pair.keeper_children), (pair.discard, pair.discard_children)):
        if any(child.data.parent_key != parent.key for child in children):
            raise WorkflowError('verification_failed', 'cleanup child belongs to another parent')
    if any(child.data.item_type != 'attachment' or child.data.content_type != 'application/pdf'
           for child in pair.discard_children):
        raise WorkflowError('duplicate_ambiguous', 'discard parent has a note or unsupported attachment')
    pdfs = {pdf.key: pdf for pdf in pair.pdfs}
    pdf_keys = {item.key for item in items.values() if item.data.item_type == 'attachment'
                and item.data.content_type == 'application/pdf'}
    if set(pdfs) != pdf_keys or len(pdfs) != len(pair.pdfs):
        raise WorkflowError('verification_failed', 'cleanup must bind every PDF source')
    if any(annotation.data.parent_key != pdf.key for pdf in pair.pdfs for annotation in pdf.annotations):
        raise WorkflowError('verification_failed', 'PDF annotation binding mismatch')
    collections = tuple(c.key for c in pair.collections)
    if (len(set(collections)) != len(collections)
            or not set(pair.keeper.data.collections) <= set(collections)
            or not set(collections) <= set(pair.keeper.data.collections) | set(pair.discard.data.collections)):
        raise WorkflowError('verification_failed', 'cleanup collection union would lose or invent membership')
    tags = list(pair.keeper.raw_json['data'].get('tags', []))
    for tag in pair.discard.raw_json['data'].get('tags', []):
        if tag['tag'] not in {t['tag'] for t in tags}:
            tags.append(tag)
    patch = KeeperPatch(collections=collections,
                        tags=TypeAdapter(tuple[ItemTag, ...]).validate_json(json.dumps(tags)))
    steps = []
    if (set(collections) != set(pair.keeper.data.collections)
            or tags != pair.keeper.raw_json['data'].get('tags', [])):
        steps.append((UpdateKeeper, pair.keeper, patch, '保留两项的有效分类与标签。'))
    hashes = {(pdfs[child.key].source.sha256, pdfs[child.key].source.size_bytes)
              for child in pair.keeper_children if child.key in pdfs}
    for child in pair.discard_children:
        pdf = pdfs[child.key]
        if (pdf.source.sha256, pdf.source.size_bytes) not in hashes or pdf.annotations:
            steps.append((MoveAttachment, child, AttachmentParentPatch(parent_key=pair.keeper.key),
                          '完整保留不同 PDF 或有批注的附件，移为保留条目的子附件。'))
    steps.append((TrashItem, pair.discard, TrashPatch(), '核验分类、标签、笔记与附件后，将重复条目移入回收站。'))
    return steps


def plan_cleanup(pairs, *, run_id, gateway, store, inputs=()):
    """Read-only planning; keeper choices are supplied explicitly by the caller."""
    pairs = TypeAdapter(tuple[CleanupPair, ...]).validate_json(canonical_json_bytes(
        [pair.model_dump(mode='json') for pair in pairs]))
    if not pairs or len(pairs) > 50 or len({key for p in pairs for key in (p.keeper.key, p.discard.key)}) != len(pairs) * 2:
        raise WorkflowError('duplicate_ambiguous', 'cleanup pairs must be non-overlapping and bounded')
    version = gateway.get_library_version()
    steps = [_steps(pair) for pair in pairs]
    for pair in pairs:
        _check_pair(pair, _items(pair), gateway)
    if gateway.get_library_version() != version:
        raise WorkflowError('plan_stale', 'library changed during cleanup planning')
    refs, operations = list(inputs), []
    for pair, pair_steps in zip(pairs, steps, strict=True):
        evidence = store.publish_bytes(canonical_json_bytes(pair), role='source')
        refs.append(evidence)
        preceding = []
        for cls, before, payload, reason in pair_steps:
            snapshot = store.publish_bytes(canonical_json_bytes(before.raw_json), role='source')
            refs.append(snapshot)
            op = cls(type={UpdateKeeper: 'update_keeper', MoveAttachment: 'move_attachment', TrashItem: 'trash_item'}[cls],
                operation_id=new_random_id('operation'), subject_id=run_id, subject_title=pair.keeper.data.title,
                target_key=before.key, before=ItemPrecondition(kind='existing', key=before.key,
                    version=before.version, snapshot=snapshot), evidence=evidence,
                depends_on=tuple(preceding), reason=reason, blockers=(), payload=payload)
            operations.append(op)
            preceding.append(op.operation_id)
    plan = ChangePlan(schema_version='paper_reader.zotero-plan.v3', plan_id=new_random_id('plan'),
        run_id=run_id, context=gateway.context, library_version=version, created_at=rfc3339_utc(),
        operations=tuple(operations), inputs=tuple({ref.path: ref for ref in refs}.values()), content=tuple(inputs))
    store.publish(plan)
    return plan


def bind_cleanup(plan, store):
    groups = {}
    for op in plan.operations:
        if not isinstance(op, CleanupOperation) or plan.import_details is not None:
            raise WorkflowError('verification_failed', 'cleanup cannot be mixed with creation/import')
        groups.setdefault(op.evidence.path, []).append(op)
    bindings, parent_keys = [], set()
    for ops in groups.values():
        pair = CleanupPair.model_validate_json(store.read_bytes(ops[0].evidence))
        keys = {pair.keeper.key, pair.discard.key}
        if parent_keys & keys:
            raise WorkflowError('duplicate_ambiguous', 'cleanup pairs overlap')
        parent_keys |= keys
        steps = _steps(pair)
        if len(steps) != len(ops):
            raise WorkflowError('verification_failed', 'cleanup preservation graph is incomplete')
        preceding = []
        for op, (cls, before, payload, _) in zip(ops, steps, strict=True):
            if (type(op) is not cls or op.target_key != before.key or op.payload != payload
                    or op.subject_id != plan.run_id or op.subject_title != pair.keeper.data.title
                    or op.depends_on != tuple(preceding) or op.before.key != before.key
                    or op.before.version != before.version
                    or store.read_bytes(op.before.snapshot) != canonical_json_bytes(before.raw_json)):
                raise WorkflowError('verification_failed', 'cleanup differs from bound preservation evidence')
            bindings.append(CleanupBinding(op, pair))
            preceding.append(op.operation_id)
    return tuple(bindings)


def expected_items(plan, binding, store):
    from paper_reader.operations.execution_state import history
    items = _items(binding.pair)
    for op in plan.operations:
        if isinstance(op, CleanupOperation) and op.evidence == binding.operation.evidence:
            verified = [e for e in history(plan, op.operation_id, store) if e.state == 'verified']
            if verified:
                raw = json.loads(store.read_bytes(verified[-1].readback))['item']
                items[op.target_key] = _item(raw)
    return items


def _stored_fields(data):
    result = {k: v for k, v in data.items() if k not in ('version', 'dateModified')}
    if 'collections' in result:
        result['collections'] = sorted(result['collections'])
    if 'tags' in result:
        result['tags'] = sorted((tag['tag'], tag.get('type', 0)) for tag in result['tags'])
    if not result.get('deleted'):
        result.pop('deleted', None)
    return result


def _same_item(actual, expected, *, check_version=True):
    return (actual.key == expected.key and (not check_version or actual.version == expected.version)
            and _stored_fields(actual.raw_json['data']) == _stored_fields(expected.raw_json['data']))


def _check_pair(pair, expected, gateway, *, changed_key=None):
    for key in (pair.keeper.key, pair.discard.key):
        if not _same_item(gateway.get_item(key), expected[key], check_version=key != changed_key):
            raise WorkflowError('plan_stale', 'cleanup parent changed')
    for parent in (pair.keeper, pair.discard):
        trashed = bool(expected[parent.key].raw_json['data'].get('deleted'))
        children = {child.key: child for child in gateway.get_children(parent.key, include_trashed=trashed)}
        want = {key: item for key, item in expected.items() if item.data.parent_key == parent.key}
        if children.keys() != want.keys() or any(not _same_item(children[key], item,
                check_version=key != changed_key) for key, item in want.items()):
            raise WorkflowError('plan_stale', 'cleanup children or notes changed')
    active = {collection.key: collection for collection in gateway.get_collections()}
    if any(active.get(c.key) != c for c in pair.collections):
        raise WorkflowError('plan_stale', 'approved live collection changed or was deleted')
    for pdf in pair.pdfs:
        if fingerprint_pdf(gateway.get_file_path(pdf.key)) != pdf.source:
            raise WorkflowError('source_changed', 'cleanup PDF changed')
        if expected[expected[pdf.key].data.parent_key].raw_json['data'].get('deleted'):
            continue
        annotations = gateway.get_children(pdf.key)
        if {a.key: a for a in annotations} != {a.key: a for a in pdf.annotations}:
            raise WorkflowError('plan_stale', 'PDF annotations changed')


def fresh_cleanup(plan, binding, gateway, store):
    if gateway.context != plan.context:
        raise WorkflowError('instance_changed', 'cleanup belongs to another instance')
    version = gateway.get_library_version()
    _check_pair(binding.pair, expected_items(plan, binding, store), gateway)
    if gateway.get_library_version() != version:
        raise WorkflowError('plan_stale', 'library changed during cleanup preflight')
    return version


def observe_cleanup(plan, binding, gateway, store):
    op = binding.operation
    version = gateway.get_library_version()
    before = expected_items(plan, binding, store)[op.target_key]
    item = gateway.get_item(op.target_key)
    after_data = {**before.raw_json['data'], **op.payload.model_dump(mode='json', by_alias=True, exclude_none=True)}
    after = _item({**before.raw_json, 'data': after_data})
    checks = [_same_item(item, after, check_version=False)]
    state, code = 'blocked', 'verification_failed'
    matches = [item.key]
    if checks[0]:
        expected = expected_items(plan, binding, store)
        expected[op.target_key] = item
        try:
            _check_pair(binding.pair, expected, gateway)
            checks.append(True)
            state, code = 'verified', None
        except WorkflowError as exc:
            checks.append(False)
            code = exc.code
    elif _same_item(item, before):
        matches, state, code = [], 'uncertain', 'write_uncertain'
    if gateway.get_library_version() != version:
        raise WorkflowError('plan_stale', 'library changed during cleanup readback')
    return {'matches': matches, 'checks': checks, 'item': item.raw_json, 'library_version': version}, state, code
