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


def test_same_pdf_does_not_create_extra_attachment_move(cleanup_case):
    c = cleanup_case
    c.files['PDFLOSE1'].write_bytes(c.files['PDFKEEP1'].read_bytes())
    pair = c.pair.model_copy(update={'pdfs': tuple(p.model_copy(update={
        'source': fingerprint_pdf(c.files[p.key])}) for p in c.pair.pdfs)})
    plan = services.plan_cleanup((pair,), run_id='same_pdf', gateway=c.gateway, store=c.store)
    assert [op.type for op in plan.operations] == ['update_keeper', 'trash_item']


def test_readback_detects_unapproved_child_even_after_parent_trashed(cleanup_case):
    c = cleanup_case
    def add_child(key, patch):
        if patch == {'deleted': True}:
            c.transport.items['NEWNOTE1'] = {'key': 'NEWNOTE1', 'version': 7,
                'data': {'itemType': 'note', 'parentItem': 'LOSE0001', 'note': 'unexpected new note', 'deleted': True}}
    c.transport.hook = add_child
    assert apply(c).local_status != 'local_verified'
    assert c.store.events(c.plan.operations[-1].operation_id)[-1].state == 'blocked'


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
