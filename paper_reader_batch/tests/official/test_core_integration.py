"""Real installed core process; only its external Zotero service is synthetic."""
import json
import os
from pathlib import Path
import subprocess
from uuid import uuid4
from typer.testing import CliRunner


def core_fixture(api, tmp_path, monkeypatch, test_name):
    core_root = Path(os.environ.get('PAPER_READER_TEST_ROOT', str(Path(__file__).parents[3] / 'paper_reader'))).absolute()
    fixture = tmp_path / 'cases.json'
    env = {**os.environ, 'PAPER_READER_BATCH_FIXTURE': str(fixture)}
    built = subprocess.run(['uv', 'run', '--offline', '--locked', 'pytest',
        test_name, '-q', '--basetemp', str(tmp_path / 'core-fixture')], cwd=core_root,
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    assert built.returncode == 0, built.stdout.decode() + built.stderr.decode()
    cases = json.loads(fixture.read_text())
    c = api.contracts
    refs = tuple(c.BoundArtifactRef.model_validate_json(json.dumps(
        dict(run_root=case['run_root'], run_id=case['run_id'], artifact=case['plan']))) for case in cases)
    client = api.client.CoreProcessClient(core_root)
    actual_popen = subprocess.Popen
    monkeypatch.setenv('PAPER_READER_BATCH_FIXTURE', str(fixture))
    def synthetic_service(argv, **kwargs):
        argv = list(argv)
        index = argv.index('-m')
        assert argv[index + 1] == 'paper_reader.official_cli'
        argv[index:index + 2] = [str(core_root / 'tests/official/batch_cli_fixture.py')]
        return actual_popen(argv, **kwargs)
    monkeypatch.setattr(api.client.subprocess, 'Popen', synthetic_service)
    return client, refs, fixture


def test_non_sibling_real_core_approval_apply_and_lost_response_recovery(api, tmp_path, monkeypatch):
    client, refs, fixture = core_fixture(api, tmp_path, monkeypatch,
        'tests/official/test_batch_apply.py::test_export_batch_fixture')
    cases = json.loads(fixture.read_text())
    root = tmp_path / 'independent-batch-run'
    root.mkdir()
    manifest = api.contracts.BatchManifest(schema_version='paper_reader_batch.manifest.v3', batch_id='integration',
                                           paper_reader_root=client.paper_reader_root, plan_refs=refs)
    driver = api.driver.BatchDriver(client=client, run_root=root, manifest=manifest)
    preview = driver.preview(refs)
    approvals = driver.approve(preview, selected_subject_ids=(refs[0].run_id, refs[2].run_id),
        expected_preview_sha256=preview.sha256, confirmation_ref='synthetic-explicit-confirmation', request_id=str(uuid4()))
    invoke = client.invoke
    def lose_return(args):
        result = invoke(args)
        if args[:2] == ('plan', 'apply'):
            raise api.client.CoreProcessLost('core_process_lost', 'synthetic dropped reply')
        return result
    monkeypatch.setattr(client, 'invoke', lose_return)
    request_id = str(uuid4())
    first = driver.apply(approvals, request_id=request_id)
    assert [s.status for s in first.subjects] == ['verified', 'skipped', 'uncertain']
    restarted = api.driver.BatchDriver(client=api.client.CoreProcessClient(client.paper_reader_root), run_root=root, manifest=manifest)
    second = restarted.apply(approvals, request_id=request_id)
    assert [s.status for s in second.subjects] == ['verified', 'skipped', 'uncertain']
    assert [case['sent'] for case in json.loads(fixture.read_text())] == [1, 0, 1]
    assert not list(Path(cases[1]['run_root']).glob('approvals/*/*.json'))


def test_public_batch_selects_one_cleanup_pair_alongside_blocked_and_duplicate_imports(api, tmp_path, monkeypatch):
    from paper_reader_batch.official_workflow import cli
    client, refs, fixture = core_fixture(api, tmp_path, monkeypatch,
        'tests/official/test_preview_subjects.py::test_export_batch_selection_fixture')
    installation = tmp_path / 'core-installation'
    installation.mkdir()
    client.coordination_root = installation / '.paper_reader_official'
    monkeypatch.setattr(cli, 'CoreProcessClient', lambda root: client)
    root = tmp_path / 'batch'
    root.mkdir()
    manifest = root / 'manifest.json'
    manifest.write_text(api.contracts.BatchManifest(schema_version='paper_reader_batch.manifest.v3',
        batch_id='mixed', paper_reader_root=client.paper_reader_root, plan_refs=refs).model_dump_json(indent=2) + '\n')
    def call(action, *args):
        result = CliRunner().invoke(cli.app, [action, '--manifest', str(manifest), '--run-root', str(root), *args])
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)['data']
    document = call('preview')
    rows = [subject for plan in document['preview']['plans'] for subject in plan['preview']['subjects']]
    assert [row['status'] for row in rows] == ['blocked', 'skipped', 'ready', 'ready']
    blocked, skipped, excluded, selected = rows
    assert excluded['title'] == selected['title'] and len(selected['operation_ids']) == 1
    before = call('apply', '--request-id', str(uuid4()))
    assert [s['status'] for s in before['subjects']] == ['blocked', 'skipped', 'skipped', 'skipped']
    assert not (root / 'requests').exists()
    preview = tmp_path / 'preview.json'
    preview.write_text(json.dumps(document))
    approval, = call('approve', '--preview', str(preview), '--expected-preview-sha256', document['preview_sha256'],
        '--subject-id', selected['subject_id'], '--request-id', str(uuid4()),
        '--confirmation-ref', 'second pair only')['approval_refs']
    saved = json.loads((Path(approval['run_root']) / approval['artifact']['path']).read_text())
    assert saved['selected_operation_ids'] == selected['operation_ids']
    request_id = str(uuid4())
    result = call('apply', '--approval', json.dumps(approval), '--request-id', request_id)
    assert [s['status'] for s in result['subjects']] == ['blocked', 'skipped', 'skipped', 'verified']
    assert result['subjects'][0]['blockers'] == blocked['reasons']
    assert result['subjects'][1]['next_steps'] == skipped['reasons'] and '沿用' in skipped['reasons'][0]
    assert call('apply', '--approval', json.dumps(approval), '--request-id', request_id) == result
    cleanup = json.loads(fixture.read_text())[-1]
    assert cleanup['writes'] == [['LOSE0002', {'deleted': True}]]
    assert not cleanup['items']['LOSE0001']['data'].get('deleted')
