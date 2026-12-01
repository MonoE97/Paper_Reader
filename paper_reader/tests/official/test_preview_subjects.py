"""Public selection comes from immutable plan evidence, including zero-operation imports."""
import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from paper_reader import official_cli, services
from paper_reader.official.client import _item
from paper_reader.operations.contracts import CleanupPair
from paper_reader.operations.store import artifact_ref
from test_cleanup import cleanup_case
from test_duplicates import attachment, parent


def public_subjects(plan, store):
    result = CliRunner().invoke(official_cli.app, ['plan', 'preview', '--run-root', str(store.root),
        '--coordination-root', str(store.coordination_root), '--plan', artifact_ref(plan).path])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)['data']['subjects']


@pytest.mark.parametrize('status,missing_title', [('blocked', False), ('blocked', True), ('skipped', False)])
def test_empty_import_displays_its_own_title_state_and_reason(import_case, status, missing_title):
    w = import_case
    proposal = w.proposal
    if status == 'skipped':
        w.gateway.inventory = (parent(),)
        w.gateway.children = {'PARENT01': (attachment(),)}
        w.gateway.files = {'ATTACH01': w.path}
    else:
        proposal = proposal.model_copy(update={'title': None} if missing_title else {'collections': ()})
    plan = services.plan_import(w.evidence.source, proposal, gateway=w.gateway, store=w.store)
    subject, = public_subjects(plan, w.store)
    assert subject['subject_id'] == proposal.run_id and subject['status'] == status
    if missing_title:
        assert w.path.name in subject['title'] and subject['title'] != w.path.name
    else:
        assert subject['title'] == proposal.title
    assert subject['operation_ids'] == []
    if status == 'blocked':
        assert subject['reasons'] == list(plan.import_details.blockers)
    else:
        assert any('相同' in reason for reason in subject['reasons'])


def test_unknown_title_displays_the_source_pdf_even_when_attachment_name_was_rejected(import_case):
    w = import_case
    proposal = w.proposal.model_copy(update={'title': None, 'attachment_filename': 'unapproved replacement.pdf'})
    plan = services.plan_import(w.evidence.source, proposal, gateway=w.gateway, store=w.store)
    subject, = public_subjects(plan, w.store)
    assert subject['status'] == 'blocked' and plan.import_details.filename == proposal.attachment_filename
    assert w.path.name in subject['title'] and proposal.attachment_filename not in subject['title']


def two_pair_plan(case):
    parents = []
    for key in ('KEEP0002', 'LOSE0002'):
        raw = {'key': key, 'version': 7, 'data': {'key': key, 'version': 7, 'itemType': 'journalArticle',
            'title': case.pair.keeper.data.title, 'collections': [], 'tags': []}}
        case.transport.items[key] = raw
        parents.append(_item(raw))
    other = CleanupPair(keeper=parents[0], discard=parents[1], keeper_children=(), discard_children=(),
                        collections=(), pdfs=())
    return services.plan_cleanup((case.pair, other), run_id='two_pair_cleanup', gateway=case.gateway, store=case.store)


def test_stored_cleanup_with_one_run_id_and_identical_titles_has_two_independent_selections(cleanup_case):
    case = cleanup_case
    plan = two_pair_plan(case)
    ref = artifact_ref(plan)
    original = case.store.read_bytes(ref)
    assert {op.subject_id for op in plan.operations} == {plan.run_id}
    first, second = public_subjects(case.store.load(ref), case.store)
    assert first['subject_id'] != second['subject_id']
    assert first['title'] == second['title'] == case.pair.keeper.data.title
    assert first['status'] == second['status'] == 'ready' and first['reasons'] and second['reasons']
    assert first['operation_ids'] == [op.operation_id for op in plan.operations[:3]]
    assert second['operation_ids'] == [plan.operations[-1].operation_id]
    approval = services.approve_plan(plan, selected_operation_ids=tuple(second['operation_ids']),
        expected_plan_sha256=ref.sha256, confirmation_ref='second pair only', store=case.store)
    case.transport.plan = plan
    services.apply_plan(plan, approval, gateway=case.gateway, credentials=case.credentials, store=case.store)
    assert case.transport.writes == [('LOSE0002', {'deleted': True})]
    assert case.store.read_bytes(ref) == original


def test_export_batch_selection_fixture(cleanup_case, import_case, tmp_path):
    """Used by the non-sibling batch package to exercise its CLI against this real core."""
    w, c = import_case, cleanup_case
    blocked = services.plan_import(w.evidence.source, w.proposal.model_copy(update={
        'run_id': 'blocked_import', 'collections': ()}), gateway=w.gateway, store=w.store)
    w.gateway.inventory = (parent(),)
    w.gateway.children = {'PARENT01': (attachment(),)}
    w.gateway.files = {'ATTACH01': w.path}
    skipped = services.plan_import(w.evidence.source, w.proposal.model_copy(update={'run_id': 'existing_pdf'}),
                                   gateway=w.gateway, store=w.store)
    cleanup = two_pair_plan(c)
    cases = [dict(run_id=p.run_id, run_root=str(c.store.root), plan=artifact_ref(p).model_dump(mode='json'))
             for p in (blocked, skipped, cleanup)]
    cases[-1].update(items=c.transport.items, files={key: str(path) for key, path in c.files.items()}, writes=[])
    target = Path(os.environ.get('PAPER_READER_BATCH_FIXTURE', tmp_path / 'selection-fixture.json'))
    target.write_text(json.dumps(cases))
    assert not blocked.operations and not skipped.operations and len(cleanup.operations) == 4
