"""Cleanup uses the real adapter/executor/store against a synthetic HTTP service."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import SecretStr

from paper_reader import services
from paper_reader.official.client import OfficialZoteroClient, _item
from paper_reader.official.files import fingerprint_pdf
from paper_reader.official.models import HttpResponse, LibraryContext
from paper_reader.operations.contracts import WorkflowError
from paper_reader.operations.store import artifact_ref
from paper_reader.storage import canonical_json_bytes


class CleanupTransport:
    def __init__(self, context, items, files, store):
        self.context, self.items, self.files, self.store = context, items, files, store
        self.version, self.writes, self.fault, self.hook = 42, [], None, None
        self.collections = [{'key': k, 'version': 1, 'data': {'name': k, 'parentCollection': False}}
                            for k in ('KEEPCL01', 'OLDCL001')]

    def response(self, status=200, data=None, **headers):
        return HttpResponse(status=status, headers={'Zotero-Server-ID': self.context.server_id,
            'Zotero-API-Version': '3', 'Last-Modified-Version': str(self.version), **headers},
            body=json.dumps(data).encode())

    def request(self, method, url, *, headers, body):
        path = urlsplit(url).path.removeprefix('/api/users/0/')
        query = parse_qs(urlsplit(url).query)
        if method == 'GET':
            if path == 'collections':
                rows = self.collections
            elif path == 'items':
                rows = list(self.items.values())
            elif path.endswith('/children'):
                parent = path.split('/')[1]
                rows = [r for r in self.items.values() if r['data'].get('parentItem') == parent
                        and (query.get('includeTrashed') == ['1'] or not r['data'].get('deleted'))]
            elif path.endswith('/file/view/url'):
                return self.response().model_copy(update={'body': self.files[path.split('/')[1]].as_uri().encode()})
            else:
                key = path.split('/')[1]
                return self.response(data=self.items[key]) if key in self.items else self.response(404)
            start, limit = int(query.get('start', ['0'])[0]), int(query.get('limit', ['100'])[0])
            return self.response(data=rows[start:start + limit], **{'Total-Results': str(len(rows))})
        assert method == 'PATCH', 'No creation or permanent deletion is allowed'
        key = path.split('/')[1]
        op = next(op for op in self.plan.operations if op.target_key == key)
        assert self.store.events(op.operation_id)[-1].state == 'started'
        assert int(headers['If-Unmodified-Since-Version']) == self.items[key]['version']
        patch = json.loads(body)
        self.writes.append((key, patch))
        fault, self.fault = self.fault, None
        if fault == 'before':
            raise TimeoutError('synthetic secret')
        if isinstance(fault, int):
            return self.response(fault)
        self.version += 1
        data = {**self.items[key]['data'], **patch, 'version': self.version}
        self.items[key] = {'key': key, 'version': self.version, 'data': data}
        if self.hook:
            self.hook(key, patch)
        if fault == 'after':
            raise TimeoutError('synthetic secret')
        return self.response(204)


@pytest.fixture
def cleanup_case(store, context_data, tmp_path):
    assert hasattr(services, 'plan_cleanup'), 'cleanup service is missing'
    from paper_reader.operations.contracts import CleanupPair, CleanupPdf
    context = LibraryContext(**context_data)
    def raw(key, **data):
        return {'key': key, 'version': 7, 'data': {'key': key, 'version': 7,
            'itemType': 'journalArticle', 'title': 'Example', 'tags': [], 'collections': [], **data}}
    items = {'KEEP0001': raw('KEEP0001', collections=['KEEPCL01'], tags=[{'tag': 'existing'}], extra='https://example.org/intro'),
             'LOSE0001': raw('LOSE0001', collections=['OLDCL001'], tags=[{'tag': 'incoming', 'type': 1}]),
             'PDFKEEP1': raw('PDFKEEP1', itemType='attachment', parentItem='KEEP0001', filename='keep.pdf', contentType='application/pdf'),
             'PDFLOSE1': raw('PDFLOSE1', itemType='attachment', parentItem='LOSE0001', filename='old.pdf', contentType='application/pdf'),
             'NOTE0001': raw('NOTE0001', itemType='note', parentItem='KEEP0001', note='<h1>[Codex Summary] Example</h1><p>保留原文</p>')}
    files = {}
    for key, suffix in [('PDFKEEP1', b''), ('PDFLOSE1', b'\n% old draft\n')]:
        files[key] = tmp_path / (key + '.pdf')
        files[key].write_bytes((Path(__file__).parents[1] / 'fixtures/minimal.pdf').read_bytes() + suffix)
    transport = CleanupTransport(context, items, files, store)
    gateway = OfficialZoteroClient(context, transport)
    pair = CleanupPair(keeper=_item(items['KEEP0001']), discard=_item(items['LOSE0001']),
        keeper_children=tuple(_item(items[k]) for k in ('PDFKEEP1', 'NOTE0001')),
        discard_children=(_item(items['PDFLOSE1']),), collections=gateway.get_collections(),
        pdfs=tuple(CleanupPdf(key=k, source=fingerprint_pdf(path), annotations=()) for k, path in files.items()))
    plan = services.plan_cleanup((pair,), run_id='cleanup_run', gateway=gateway, store=store)
    transport.plan = plan
    approval = services.approve_plan(plan, selected_operation_ids=tuple(o.operation_id for o in plan.operations),
        expected_plan_sha256=artifact_ref(plan).sha256, confirmation_ref='synthetic preview approval', store=store)
    class Credentials:
        calls = 0
        def get_key(self, context):
            self.calls += 1
            return SecretStr('synthetic-key')
        def invalidate(self, context):
            pass
    return SimpleNamespace(store=store, pair=pair, plan=plan, approval=approval, gateway=gateway,
                           transport=transport, credentials=Credentials(), files=files,
                           initial=copy.deepcopy(items))


def apply(case):
    return services.apply_plan(case.plan, case.approval, gateway=case.gateway,
                               credentials=case.credentials, store=case.store)


def test_preserves_notes_distinct_pdfs_links_collections_and_tags_before_trash(cleanup_case):
    c = cleanup_case
    assert apply(c).local_status == 'local_verified'
    assert c.transport.writes == [('KEEP0001', {'collections': ['KEEPCL01', 'OLDCL001'],
        'tags': [{'tag': 'existing'}, {'tag': 'incoming', 'type': 1}]}),
        ('PDFLOSE1', {'parentItem': 'KEEP0001'}), ('LOSE0001', {'deleted': True})]
    assert c.transport.items['NOTE0001'] == c.initial['NOTE0001']
    assert c.transport.items['KEEP0001']['data']['extra'] == 'https://example.org/intro'
    assert c.transport.items['PDFLOSE1']['data']['parentItem'] == 'KEEP0001'
    assert c.transport.items['LOSE0001']['data']['deleted'] is True
    for pdf in c.pair.pdfs:
        assert fingerprint_pdf(c.files[pdf.key]) == pdf.source
    count = len(c.transport.writes)
    assert apply(c).local_status == 'local_verified' and len(c.transport.writes) == count


@pytest.mark.parametrize('fault', ['before', 'after', 403, 412])
def test_uncertain_or_rejected_write_stops_before_moving_or_trashing(cleanup_case, fault):
    c = cleanup_case
    c.transport.fault = fault
    assert apply(c).local_status != 'local_verified'
    assert len(c.transport.writes) == 1
    assert not c.transport.items['LOSE0001']['data'].get('deleted')
    if fault in ('before', 'after', 412):
        apply(c)
        assert len(c.transport.writes) == (3 if fault == 'after' else 1)
        if fault == 'after':
            assert c.transport.writes[1:] == [('PDFLOSE1', {'parentItem': 'KEEP0001'}), ('LOSE0001', {'deleted': True})]


@pytest.mark.parametrize('drift', ['parent', 'note', 'pdf', 'new_child', 'instance'])
def test_drift_blocks_all_writes_before_authorization(cleanup_case, drift):
    c = cleanup_case
    if drift == 'parent':
        c.transport.items['LOSE0001']['data']['title'] = 'another paper'
    elif drift == 'note':
        c.transport.items['NOTE0001']['data']['note'] += '<p>changed</p>'
    elif drift == 'pdf':
        c.files['PDFLOSE1'].write_bytes(c.files['PDFLOSE1'].read_bytes() + b'changed')
    elif drift == 'new_child':
        c.transport.items['NEWNOTE1'] = {'key': 'NEWNOTE1', 'version': 7,
            'data': {'itemType': 'note', 'parentItem': 'LOSE0001', 'note': 'new'}}
    else:
        c.gateway.context = c.gateway.context.model_copy(update={'server_id': 'another-instance'})
    with pytest.raises(WorkflowError):
        apply(c)
    assert not c.transport.writes and c.credentials.calls == 0


def test_note_changed_by_external_edit_after_patch_prevents_trash(cleanup_case):
    c = cleanup_case
    c.transport.hook = lambda key, patch: c.transport.items['NOTE0001']['data'].update(note='unexpected edit')
    assert apply(c).local_status != 'local_verified'
    assert len(c.transport.writes) == 1
    assert not c.transport.items['LOSE0001']['data'].get('deleted')


def test_trash_requires_all_preservation_operations_in_selection(cleanup_case):
    c = cleanup_case
    with pytest.raises(WorkflowError) as error:
        services.approve_plan(c.plan, selected_operation_ids=(c.plan.operations[-1].operation_id,),
            expected_plan_sha256=artifact_ref(c.plan).sha256, confirmation_ref='only trash', store=c.store)
    assert error.value.code == 'dependency_excluded'


def identical_pdf_plan(c):
    c.files['PDFLOSE1'].write_bytes(c.files['PDFKEEP1'].read_bytes())
    pair = c.pair.model_copy(update={'pdfs': tuple(p.model_copy(update={
        'source': fingerprint_pdf(c.files[p.key])}) for p in c.pair.pdfs)})
    return services.plan_cleanup((pair,), run_id='same_pdf', gateway=c.gateway, store=c.store)


def test_same_pdf_does_not_create_extra_attachment_move(cleanup_case):
    plan = identical_pdf_plan(cleanup_case)
    assert [op.type for op in plan.operations] == ['update_keeper', 'trash_item']


def test_final_readback_finds_annotation_added_to_identical_trashed_pdf(cleanup_case):
    c = cleanup_case
    c.plan = c.transport.plan = identical_pdf_plan(c)
    c.approval = services.approve_plan(c.plan, selected_operation_ids=tuple(op.operation_id for op in c.plan.operations),
        expected_plan_sha256=artifact_ref(c.plan).sha256, confirmation_ref='identical files', store=c.store)
    def add_annotation(key, patch):
        if patch.get('deleted'):
            c.transport.items['NEWANN01'] = {'key': 'NEWANN01', 'version': 7,
                'data': {'itemType': 'annotation', 'parentItem': 'PDFLOSE1', 'deleted': True}}
    c.transport.hook = add_annotation
    assert apply(c).operations[-1].state == 'blocked'


def test_moving_pdf_keeps_its_bound_trashed_annotations_visible_to_both_readbacks(cleanup_case):
    from paper_reader.official.sync_report import observe_remote
    c = cleanup_case
    raw = {'key': 'OLDANN01', 'version': 7, 'data': {
        'itemType': 'annotation', 'parentItem': 'PDFLOSE1', 'deleted': True, 'annotationComment': 'original'}}
    c.transport.items[raw['key']] = raw
    pair = c.pair.model_copy(update={'pdfs': tuple(
        pdf.model_copy(update={'annotations': (_item(raw),)}) if pdf.key == 'PDFLOSE1' else pdf
        for pdf in c.pair.pdfs)})
    c.plan = c.transport.plan = services.plan_cleanup((pair,), run_id='annotated', gateway=c.gateway, store=c.store)
    c.approval = services.approve_plan(c.plan, selected_operation_ids=tuple(op.operation_id for op in c.plan.operations),
        expected_plan_sha256=artifact_ref(c.plan).sha256, confirmation_ref='annotated file', store=c.store)
    local = apply(c)
    assert local.local_status == 'local_verified'
    peer = copy.copy(c.transport)
    peer.context = peer.context.model_copy(update={'server_id': 'second-instance'})
    observed = observe_remote(local, gateway=OfficialZoteroClient(peer.context, peer), store=c.store)
    assert all(op.status == 'verified' for op in observed.operations)


def test_readback_detects_unapproved_child_even_after_parent_trashed(cleanup_case):
    c = cleanup_case
    def add_child(key, patch):
        if patch == {'deleted': True}:
            c.transport.items['NEWNOTE1'] = {'key': 'NEWNOTE1', 'version': 7,
                'data': {'itemType': 'note', 'parentItem': 'LOSE0001', 'note': 'unexpected new note', 'deleted': True}}
    c.transport.hook = add_child
    assert apply(c).local_status != 'local_verified'
    assert c.store.events(c.plan.operations[-1].operation_id)[-1].state == 'blocked'


def test_unbound_trashed_child_is_seen_before_cleanup_writes(cleanup_case):
    c = cleanup_case
    c.transport.items['OLDNOTE1'] = {'key': 'OLDNOTE1', 'version': 7,
        'data': {'itemType': 'note', 'parentItem': 'LOSE0001', 'deleted': True}}
    with pytest.raises(WorkflowError, match='plan_stale'):
        apply(c)
    assert c.credentials.calls == 0 and c.transport.writes == []


def test_tampered_payload_rejected_locally_before_any_api_or_auth(cleanup_case):
    c = cleanup_case
    op = c.plan.operations[0]
    c.plan = c.plan.model_copy(update={'operations': (op.model_copy(update={'payload': op.payload.model_copy(
        update={'collections': ('BADCOL01',)})}), *c.plan.operations[1:])})
    c.store.publish(c.plan)
    c.approval = services.approve_plan(c.plan, selected_operation_ids=tuple(o.operation_id for o in c.plan.operations),
        expected_plan_sha256=artifact_ref(c.plan).sha256, confirmation_ref='tampered', store=c.store)
    with pytest.raises(WorkflowError):
        apply(c)
    assert not c.transport.writes and c.credentials.calls == 0


def test_restored_discard_collection_invalidates_approval_and_appears_in_new_preview(cleanup_case):
    c = cleanup_case
    restored = c.transport.collections.pop()
    pair = c.pair.model_copy(update={'collections': c.gateway.get_collections()})
    def plan():
        return services.plan_cleanup((pair,), run_id='restored_category', gateway=c.gateway, store=c.store)
    c.plan = c.transport.plan = plan()
    c.approval = services.approve_plan(c.plan, selected_operation_ids=tuple(o.operation_id for o in c.plan.operations),
        expected_plan_sha256=artifact_ref(c.plan).sha256, confirmation_ref='before restoration', store=c.store)
    c.transport.collections.append(restored)
    with pytest.raises(WorkflowError, match='plan_stale'):
        apply(c)
    assert c.credentials.calls == 0 and not c.transport.writes
    assert not c.transport.items[c.pair.discard.key]['data'].get('deleted')
    assert plan().operations[0].payload.collections == ('KEEPCL01', 'OLDCL001')


@pytest.mark.parametrize('change,expected', [
    ('none', 'verified'), ('partial', 'verified'), ('later_selection', 'verified'), ('note', 'conflict'),
    ('file_changed', 'conflict'), ('file_unavailable', 'unavailable'),
    ('missing_child', 'missing'), ('not_trashed', 'conflict'), ('moved_back', 'conflict'),
    ('annotation', 'conflict'),
])
def test_peer_checks_only_approved_cleanup_with_independent_versions_and_files(cleanup_case, tmp_path, change, expected):
    from paper_reader.official.sync_report import build_sync_report, observe_remote
    c = cleanup_case
    all_operations = c.approval
    if change in ('partial', 'later_selection'):
        c.approval = services.approve_plan(c.plan, selected_operation_ids=(c.plan.operations[0].operation_id,),
            expected_plan_sha256=artifact_ref(c.plan).sha256, confirmation_ref='keeper only', store=c.store)
    local = apply(c)
    if change == 'later_selection':
        services.apply_plan(c.plan, all_operations, gateway=c.gateway, credentials=c.credentials, store=c.store)
    peer = copy.copy(c.transport)
    peer.context = peer.context.model_copy(update={'server_id': 'second-instance'})
    peer.items, peer.files, peer.writes = copy.deepcopy(peer.items), {}, []
    for row in peer.items.values():
        row['version'] = row['data']['version'] = 3
    peer.collections = [{**entry, 'version': 2} for entry in peer.collections]
    for key, path in c.files.items():
        peer.files[key] = tmp_path / ('peer-' + key + '.pdf')
        peer.files[key].write_bytes(path.read_bytes())
    if change == 'note':
        peer.items['NOTE0001']['data']['note'] += '<p>edited</p>'
    elif change == 'file_changed':
        peer.files['PDFLOSE1'].write_bytes(b'different bytes')
    elif change == 'file_unavailable':
        peer.files['PDFKEEP1'] = tmp_path / 'not-downloaded.pdf'
    elif change == 'missing_child':
        peer.items.pop('NOTE0001')
    elif change == 'not_trashed':
        peer.items['LOSE0001']['data'].pop('deleted')
    elif change == 'moved_back':
        peer.items['PDFLOSE1']['data']['parentItem'] = 'LOSE0001'
    elif change == 'annotation':
        peer.items['NEWANN01'] = {'key': 'NEWANN01', 'version': 3,
            'data': {'itemType': 'annotation', 'parentItem': 'PDFLOSE1', 'annotationComment': 'edited'}}
    gateway = OfficialZoteroClient(peer.context, peer)
    observation = observe_remote(local, gateway=gateway, store=c.store)
    report = build_sync_report(local, observation)
    assert report.observation_status == expected
    assert (report.sync_status == 'remote_observed') == (expected == 'verified')
    assert {op.operation_id for op in observation.operations} == set(c.approval.selected_operation_ids)
    if change == 'not_trashed':
        assert [op.status for op in observation.operations] == ['verified', 'verified', 'conflict']
    assert peer.writes == []


def test_status_reads_three_operation_histories_in_one_scan(cleanup_case, monkeypatch):
    c = cleanup_case
    scans = []
    snapshot = c.store._snapshot
    def count(anchor):
        scans.append(None)
        return snapshot(anchor)
    monkeypatch.setattr(c.store, '_snapshot', count)
    assert apply(c).local_status == 'local_verified'
    # Each synthetic PATCH separately inspects the durable started event.
    apply_scans = len(scans) - len(c.transport.writes)
    scans.clear()
    assert services.plan_status(c.plan, store=c.store).local_status == 'local_verified'
    print(f'cleanup scans: apply={apply_scans}, status={len(scans)}')
    assert len(scans) == 1
