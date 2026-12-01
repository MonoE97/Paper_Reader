"""Public v3 batch registration, without connecting to a real core or library."""
import importlib
import json
import tomllib
from pathlib import Path
from uuid import uuid4
import pytest
from typer.testing import CliRunner

from paper_reader_batch.v2_errors import BatchRuntimeError
from paper_reader_batch.v2_json import canonical_json_bytes, canonical_sha256


def public_app():
    root = Path(__file__).parents[2]
    entry = tomllib.loads((root / 'pyproject.toml').read_text())['project']['scripts']['paper_reader_batch']
    module, name = entry.split(':')
    return getattr(importlib.import_module(module), name)


def test_public_batch_version_help_and_legacy_rejection():
    runner = CliRunner()
    assert runner.invoke(public_app(), ['--version']).stdout.strip() == '3.0.0'
    help_result = runner.invoke(public_app(), ['--help'])
    assert help_result.exit_code == 0
    for name in ('preview', 'approve', 'apply'):
        assert name in help_result.stdout
    for name in ('worker', 'write', 'local-prepare', 'run'):
        result = runner.invoke(public_app(), [name])
        assert result.exit_code != 0
        assert json.loads(result.stdout)['schema_version'] == 'paper_reader_batch.command-result.v3'


def test_legacy_manifest_is_rejected_without_allocating_a_batch(tmp_path):
    manifest = tmp_path / 'manifest.json'
    manifest.write_text('{"schema_version":"paper_reader_batch.manifest.v2"}')
    root = tmp_path / 'run'
    root.mkdir()
    result = CliRunner().invoke(public_app(), ['preview', '--manifest', str(manifest), '--run-root', str(root)])
    assert result.exit_code != 0
    assert json.loads(result.stdout)['code'] == 'invalid_artifact'
    assert list(root.iterdir()) == []


def test_public_cli_binds_formatted_manifest_by_content_and_preserves_the_input(batch, monkeypatch):
    cli = importlib.import_module('paper_reader_batch.official_workflow.cli')
    monkeypatch.setattr(cli, 'CoreProcessClient', lambda root: batch.core)
    manifest = batch.root / 'manifest.json'
    original = json.dumps(batch.manifest.model_dump(mode='json'), indent=2) + '\n'
    manifest.write_text(original)
    args = ['--manifest', str(manifest), '--run-root', str(batch.root)]
    runner = CliRunner()
    preview = runner.invoke(public_app(), ['preview', *args])
    assert preview.exit_code == 0, preview.output
    digest_path = batch.root / 'manifest.sha256'
    assert not digest_path.exists()
    data = json.loads(preview.stdout)['data']
    document = batch.root.parent / 'preview.json'
    document.write_text(json.dumps(data))
    approval_args = ['approve', *args, '--preview', str(document), '--expected-preview-sha256',
        data['preview_sha256'], '--confirmation-ref', 'A only', '--request-id', str(uuid4()), '--subject-id', 'A']
    approved = runner.invoke(public_app(), approval_args)
    assert approved.exit_code == 0, approved.output
    assert manifest.read_text() == original
    receipt = digest_path.read_bytes()
    assert receipt == (canonical_sha256(batch.manifest) + '\n').encode('ascii')
    mtime = digest_path.stat().st_mtime_ns
    store = importlib.import_module('paper_reader_batch.official_workflow.store')
    monkeypatch.setattr(store, 'list_directory', lambda path: pytest.fail('bound manifest enumerated old intents'))
    reformatted = json.dumps(json.loads(original), sort_keys=True, indent=4) + '\n\n'
    manifest.write_text(reformatted)
    assert runner.invoke(public_app(), approval_args).stdout == approved.stdout
    ref, = json.loads(approved.stdout)['data']['approval_refs']
    applied = runner.invoke(public_app(), ['apply', *args, '--request-id', str(uuid4()), '--approval', json.dumps(ref)])
    assert applied.exit_code == 0, applied.output
    assert manifest.read_text() == reformatted
    assert digest_path.read_bytes() == receipt and digest_path.stat().st_mtime_ns == mtime
    manifest.write_text(json.dumps({**json.loads(original), 'batch_id': 'replaced'}))
    attempts = list(batch.core.sends)
    changed = runner.invoke(public_app(), ['preview', *args])
    assert changed.exit_code and json.loads(changed.stdout)['code'] == 'manifest_changed'
    assert batch.core.sends == attempts


def legacy_intents(batch, preview, digests):
    old_preview = preview.model_copy(deep=True)
    for entry in old_preview.plans:
        entry.preview.pop('subjects')
    (batch.root / 'manifest.json').write_text(batch.manifest.model_dump_json(indent=2) + '\n')
    previous = {}
    request_ids = sorted(str(uuid4()) for _ in digests)
    for request_id, digest in zip(request_ids, digests, strict=True):
        document = old_preview.model_copy(update={'manifest_sha256': digest})
        request = batch.api.contracts.ApproveRequest(command='approve', preview=document,
            selected_subject_ids=('A',), confirmation_ref='historical request')
        event = batch.driver._event(request_id, request).model_copy(update={'manifest_sha256': digest})
        path = batch.root / 'requests' / request_id / 'intent.json'
        path.parent.mkdir(parents=True)
        previous[path] = canonical_json_bytes(event)
        path.write_bytes(previous[path])
    return previous


@pytest.mark.parametrize('conflict_first', [False, True])
def test_mixed_legacy_manifest_digests_block_new_approvals_in_either_uuid_order(batch, conflict_first):
    original = batch.driver.preview(batch.refs)
    digest = canonical_sha256(batch.manifest)
    changed = canonical_sha256(batch.manifest.model_copy(update={'batch_id': 'different'}))
    previous = legacy_intents(batch, original, (changed, digest) if conflict_first else (digest, changed))
    batch.core.calls.clear()
    with pytest.raises(BatchRuntimeError) as error:
        batch.driver.approve(original, selected_subject_ids=('A',), expected_preview_sha256=original.sha256,
                            confirmation_ref='new request', request_id=str(uuid4()))
    assert error.value.code == 'manifest_changed'
    assert not batch.core.calls and not (batch.root / 'manifest.sha256').exists()
    assert {p: p.read_bytes() for p in batch.root.glob('requests/*/intent.json')} == previous


def test_agreeing_legacy_intents_keep_original_bytes_on_first_new_request(batch):
    original = batch.driver.preview(batch.refs)
    digest = canonical_sha256(batch.manifest)
    previous = legacy_intents(batch, original, (digest, digest))
    marker = batch.root / 'manifest.sha256'
    assert batch.driver.preview(batch.refs) == original and not marker.exists()
    approved = batch.driver.approve(original, selected_subject_ids=('C',), expected_preview_sha256=original.sha256,
                                   confirmation_ref='new request', request_id=str(uuid4()))
    assert [r.run_id for r in approved] == ['C']
    assert marker.read_bytes() == (digest + '\n').encode('ascii')
    assert all(path.read_bytes() == contents for path, contents in previous.items())
