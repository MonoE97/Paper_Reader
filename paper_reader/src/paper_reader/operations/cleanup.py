"""Explicit duplicate preservation and trashing through the existing executor."""
import json

from pydantic import TypeAdapter

from paper_reader.official.client import _item
from paper_reader.official.files import attachment_fingerprint, fingerprint_pdf
from paper_reader.official.models import AttachmentParentPatch, ItemTag, KeeperPatch, TrashPatch, stored_item_fields
from paper_reader.operations.contracts import (ChangePlan, CleanupOperation, CleanupPair,
    ItemPrecondition, MoveAttachment, TrashItem, UpdateKeeper, WorkflowError)
from paper_reader.operations.execution_state import CleanupBinding, histories
from paper_reader.storage import canonical_json_bytes, new_random_id, rfc3339_utc


def _items(pair):
    return {item.key: item for item in (pair.keeper, pair.discard,
                                       *pair.keeper_children, *pair.discard_children)}


def _active_collections(pair, catalog):
    keys = set(pair.keeper.data.collections) | set(pair.discard.data.collections)
    return tuple(c for c in catalog if c.key in keys)


def _annotations(pair, pdf, gateway):
    # Keep the same view as evidence capture even after a PDF moves to the keeper.
    from_discard = any(child.key == pdf.key for child in pair.discard_children)
    return {a.key: a for a in gateway.get_children(pdf.key, include_trashed=from_discard)}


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
    catalog = gateway.get_collections()
    pairs = tuple(pair.model_copy(update={'collections': _active_collections(pair, catalog)}) for pair in pairs)
    steps = [_steps(pair) for pair in pairs]
    for pair in pairs:
        _check_pair(pair, _items(pair), gateway, catalog)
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
    items = _items(binding.pair)
    operations = [op for op in plan.operations if isinstance(op, CleanupOperation)
                  and op.evidence == binding.operation.evidence]
    journals = histories(plan, (op.operation_id for op in operations), store)
    for op in operations:
        verified = next((e for e in reversed(journals[op.operation_id]) if e.state == 'verified'), None)
        if verified:
            items[op.target_key] = _item(json.loads(store.read_bytes(verified.readback))['item'])
    return items


def _same_item(actual, expected, *, check_version=True):
    return (actual.key == expected.key and (not check_version or actual.version == expected.version)
            and stored_item_fields(actual.raw_json['data']) == stored_item_fields(expected.raw_json['data']))


def _patched_item(before, payload):
    data = {**before.raw_json['data'], **payload.model_dump(mode='json', by_alias=True, exclude_none=True)}
    return _item({**before.raw_json, 'data': data})


def _check_pair(pair, expected, gateway, catalog):
    for key in (pair.keeper.key, pair.discard.key):
        if not _same_item(gateway.get_item(key), expected[key]):
            raise WorkflowError('plan_stale', 'cleanup parent changed')
    for parent in (pair.keeper, pair.discard):
        children = {child.key: child for child in gateway.get_children(
            parent.key, include_trashed=parent.key == pair.discard.key)}
        want = {key: item for key, item in expected.items() if item.data.parent_key == parent.key}
        if children.keys() != want.keys() or any(not _same_item(children[key], item) for key, item in want.items()):
            raise WorkflowError('plan_stale', 'cleanup children or notes changed')
    if set(_active_collections(pair, catalog)) != set(pair.collections):
        raise WorkflowError('plan_stale', 'approved live collection changed or was deleted')
    for pdf in pair.pdfs:
        if fingerprint_pdf(gateway.get_file_path(pdf.key)) != pdf.source:
            raise WorkflowError('source_changed', 'cleanup PDF changed')
        if _annotations(pair, pdf, gateway) != {a.key: a for a in pdf.annotations}:
            raise WorkflowError('plan_stale', 'PDF annotations changed')


def fresh_cleanup(plan, binding, gateway, store):
    if gateway.context != plan.context:
        raise WorkflowError('instance_changed', 'cleanup belongs to another instance')
    version = gateway.get_library_version()
    _check_pair(binding.pair, expected_items(plan, binding, store), gateway, gateway.get_collections())
    if gateway.get_library_version() != version:
        raise WorkflowError('plan_stale', 'library changed during cleanup preflight')
    return version


def observe_cleanup(plan, binding, gateway, store):
    op = binding.operation
    version = gateway.get_library_version()
    expected = expected_items(plan, binding, store)
    before = expected[op.target_key]
    item = gateway.get_item(op.target_key)
    checks = [_same_item(item, _patched_item(before, op.payload), check_version=False)]
    state, code = 'blocked', 'verification_failed'
    matches = [item.key]
    if checks[0]:
        expected[op.target_key] = item
        try:
            _check_pair(binding.pair, expected, gateway, gateway.get_collections())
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


def observe_peer_cleanup(plan: ChangePlan, binding: CleanupBinding, gateway):
    """Verify the selected patch; trash also attests to preservation of the entire pair."""
    op, pair = binding.operation, binding.pair
    expected = _items(pair)
    approved_ids = {*op.depends_on, op.operation_id}
    for step in plan.operations:
        if step.operation_id in approved_ids:
            expected[step.target_key] = _patched_item(expected[step.target_key], step.payload)
    if isinstance(op, TrashItem):
        # Each preservation step is an approval dependency of trash.
        parents = (pair.keeper.key, pair.discard.key)
        pdfs = pair.pdfs
    else:
        expected = {key: expected[key] for key in (pair.keeper.key, op.target_key)}
        parents = ()
        pdfs = tuple(pdf for pdf in pair.pdfs if pdf.key == op.target_key)

    actual = {key: gateway.get_item(key) for key in expected if gateway.item_exists(key)}
    missing = set(expected) - actual.keys()
    changed = {key for key, item in actual.items() if not _same_item(item, expected[key], check_version=False)}
    unavailable, files, annotations_seen = [], {}, {}
    proof = {'items': {key: item.raw_json for key, item in actual.items()},
             'files': files, 'annotations': annotations_seen}
    for key in parents:
        if key in actual:
            children = gateway.get_children(key, include_trashed=bool(expected[key].raw_json['data'].get('deleted')))
            found = {item.key for item in children}
            wanted = {item.key for item in expected.values() if item.data.parent_key == key}
            changed.update((found ^ wanted) - missing)
    if isinstance(op, (UpdateKeeper, TrashItem)):
        live = {c.key: (c.parent_key, c.name) for c in _active_collections(pair, gateway.get_collections())}
        proof['collections'] = live
        approved = {c.key: (c.parent_key, c.name) for c in pair.collections}
        missing.update(approved.keys() - live.keys())
        changed.update(key for key in live if live[key] != approved.get(key))
    for pdf in pdfs:
        if pdf.key not in actual:
            continue
        annotations = _annotations(pair, pdf, gateway)
        annotations_seen[pdf.key] = {key: a.raw_json for key, a in annotations.items()}
        wanted = {a.key: a for a in pdf.annotations}
        missing.update(wanted.keys() - annotations.keys())
        changed.update(key for key, a in annotations.items()
                       if key not in wanted or not _same_item(a, wanted[key], check_version=False))
        content = attachment_fingerprint(gateway, pdf.key)
        if content is None:
            unavailable.append(pdf.key)
        else:
            files[pdf.key] = {'sha256': content.sha256, 'size_bytes': content.size_bytes}
            if (content.sha256, content.size_bytes) != (pdf.source.sha256, pdf.source.size_bytes):
                changed.add(pdf.key)
    proof.update(missing_keys=sorted(missing), conflicting_keys=sorted(changed), unavailable_files=unavailable)
    if op.target_key in files:
        proof['pdf_sha256'] = files[op.target_key]['sha256']
    if changed:
        return proof, 'conflict'
    if unavailable:
        return proof, 'unavailable'
    return proof, 'missing' if missing else 'verified'
