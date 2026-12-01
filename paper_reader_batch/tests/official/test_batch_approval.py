from uuid import uuid4
import json

import pytest

from paper_reader_batch.v2_errors import BatchRuntimeError


def approve(batch, selected=('A', 'C'), **overrides):
    preview = batch.driver.preview(batch.refs)
    options = dict(selected_subject_ids=selected, expected_preview_sha256=preview.sha256,
                   confirmation_ref='explicit-test-confirmation', request_id=str(uuid4()))
    options.update(overrides)
    return batch.driver.approve(preview, **options)


def test_excluding_b_produces_no_approval_or_write_for_b(batch):
    refs = approve(batch)
    assert tuple(r.run_id for r in refs) == ('A', 'C')
    report = batch.driver.apply(refs, request_id=str(uuid4()))
    assert batch.core.sends == ['A', 'C']
    assert [(s.subject_id, s.status) for s in report.subjects] == [('A', 'verified'), ('B', 'skipped'), ('C', 'uncertain')]
    assert all(s.sync_status == 'sync_unobserved' for s in report.subjects)
    assert not tuple(batch.refs[1].run_root.glob('approval-*.json'))


def test_all_excluded_is_pure_and_needs_no_confirmation(batch):
    assert approve(batch, (), confirmation_ref='') == ()
    assert not list(batch.root.iterdir())


@pytest.mark.parametrize('kind', ['digest', 'content', 'selection', 'duplicate'])
def test_changed_preview_or_selection_is_rejected_before_approve(batch, kind):
    preview = batch.driver.preview(batch.refs)
    digest = preview.sha256
    selected = ('A',)
    if kind == 'digest': digest = '0' * 64
    if kind == 'content': preview.plans[0].preview['operations'][0]['reason'] = 'Changed text'
    if kind == 'selection': selected = ('unknown',)
    if kind == 'duplicate': selected = ('A', 'A')
    with pytest.raises(BatchRuntimeError):
        batch.driver.approve(preview, selected_subject_ids=selected, expected_preview_sha256=digest,
            confirmation_ref='test', request_id=str(uuid4()))
    assert not any(a[1] == 'approve' for a in batch.core.calls)


def test_parent_excluded_does_not_implicitly_expand_selection(batch):
    batch.previews['A']['operations'].insert(0, dict(operation_id='parent', subject_id='parent_subject',
        subject_title='Parent', type='create_parent', reason='test', blockers=[], depends_on=[], payload={}))
    batch.previews['A']['operations'][1]['depends_on'] = ['parent']
    batch.previews['A']['subjects'].insert(0, dict(subject_id='parent_subject', title='Parent', status='ready',
        reasons=['test'], operation_ids=['parent']))
    with pytest.raises(BatchRuntimeError, match='dependency_excluded'):
        approve(batch, ('A',))
    assert batch.core.sends == []


def test_request_replay_binds_selection_and_confirmation(batch):
    request_id = str(uuid4())
    refs = approve(batch, request_id=request_id)
    count = sum(a[1] == 'approve' for a in batch.core.calls)
    assert approve(batch, request_id=request_id) == refs
    assert sum(a[1] == 'approve' for a in batch.core.calls) == count
    with pytest.raises(BatchRuntimeError, match='idempotency_conflict'):
        approve(batch, ('A',), request_id=request_id)


def test_mixed_preview_and_report_preserve_unselected_import_outcomes(batch):
    for name, status, reason in [('B', 'blocked', '缺少可核对的题名。'), ('C', 'skipped', '已有相同 PDF。')]:
        batch.previews[name].update(operations=[], subjects=[dict(subject_id=name, title=f'Paper {name}',
            status=status, reasons=[reason], operation_ids=[])])
    preview = batch.driver.preview(batch.refs)
    for name in ('B', 'C'):
        with pytest.raises(BatchRuntimeError) as error:
            batch.driver.approve(preview, selected_subject_ids=('A', name), expected_preview_sha256=preview.sha256,
                confirmation_ref='bad selection', request_id=str(uuid4()))
        assert error.value.code == 'selection_invalid'
    assert not any(call[1] == 'approve' for call in batch.core.calls)
    result = batch.driver.apply(approve(batch, ('A',)), request_id=str(uuid4()))
    assert [(s.subject_id, s.status) for s in result.subjects] == [('A', 'verified'), ('B', 'blocked'), ('C', 'skipped')]
    assert result.subjects[1].blockers == ('缺少可核对的题名。',) and not result.subjects[1].next_steps
    assert result.subjects[2].next_steps == ('已有相同 PDF。',) and not result.subjects[2].blockers
    assert all('reasons' not in s.model_dump() for s in result.subjects)
    assert batch.core.sends == ['A']


def test_verified_pair_retains_its_result_when_another_pair_in_the_plan_fails(batch):
    plan = batch.previews['A']
    plan['operations'].append({**plan['operations'][0], 'operation_id': 'op_second'})
    plan['subjects'] = [dict(subject_id=subject, title='Same title', status='ready', reasons=['保留该对附件'],
        operation_ids=[operation]) for subject, operation in [('first', 'op_A'), ('second', 'op_second')]]
    refs = approve(batch, ('first', 'second'))
    invoke = batch.core.invoke
    def partially_executed(args):
        result = invoke(args)
        if args[1] in ('status', 'apply'):
            entry, = result.data['entries']
            entry['selected_operation_ids'] = ['op_A', 'op_second']
            entry['report']['operations'].append({'operation_id': 'op_second', 'state': 'planned',
                                                 'blockers': [], 'next_steps': []})
            if args[1] == 'apply':
                entry['code'] = 'plan_stale'
                entry['report']['local_status'] = 'incomplete'
        return result
    batch.core.invoke = partially_executed
    first, second, *_ = batch.driver.apply(refs, request_id=str(uuid4())).subjects
    assert first.subject_id == 'first' and first.status == 'verified' and not first.blockers
    assert second.subject_id == 'second' and second.status == 'blocked' and second.blockers == ('plan_stale',)


def test_completed_approval_replays_exact_pre_projection_request_without_resending(batch):
    refs = approve(batch, ('A',))
    original = batch.driver.preview(batch.refs)
    for entry in original.plans:
        entry.preview.pop('subjects', None)
    request_id = str(uuid4())
    request = batch.api.contracts.ApproveRequest(command='approve', preview=original, selected_subject_ids=('A',),
                                                confirmation_ref='historical selection')
    event = batch.driver._event(request_id, request)
    with batch.driver.store.request(event):
        batch.driver.store.record_approval(event, 0, refs[0])
        batch.driver.store.complete(event, approvals=refs)
    # Fresh previews expose a different selection contract. The exact completed event already owns its receipt.
    batch.previews['A']['subjects'] = [dict(subject_id='new-a', title='Paper A', status='ready',
        reasons=['已核对论文证据。'], operation_ids=['op_A'])]
    batch.core.calls.clear()
    replay = batch.driver.approve(original, selected_subject_ids=('A',), expected_preview_sha256=original.sha256,
        confirmation_ref=request.confirmation_ref, request_id=request_id)
    assert replay == refs and not batch.core.calls
    result_path = batch.root / 'requests' / request_id / 'result.json'
    result_path.write_text(json.dumps(json.loads(result_path.read_text()), indent=2))
    with pytest.raises(BatchRuntimeError) as error:
        batch.driver.approve(original, selected_subject_ids=('A',), expected_preview_sha256=original.sha256,
            confirmation_ref=request.confirmation_ref, request_id=request_id)
    assert error.value.code == 'batch_record_invalid'
