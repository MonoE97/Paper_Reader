"""Projection of core previews and observations; no operation recovery decisions."""
import json
from pydantic import ValidationError

from paper_reader_batch.official_workflow.contracts import BatchReport, CoreArtifactRef, SubjectReport
from paper_reader_batch.v2_errors import BatchRuntimeError
from paper_reader_batch.v2_json import canonical_sha256


def _subject_report(entry, subject, selected, observed):
    fields = dict(subject_id=subject.subject_id, title=subject.title, plan=entry.reference)
    if subject.status != 'ready':
        return SubjectReport(**fields, sync_status='sync_unobserved', status=subject.status,
            next_steps=subject.reasons if subject.status == 'skipped' else (),
            blockers=subject.reasons if subject.status == 'blocked' else ())
    if subject.subject_id not in selected:
        return SubjectReport(**fields, sync_status='sync_unobserved', status='skipped', next_steps=(), blockers=())
    if observed is None:
        return SubjectReport(**fields, sync_status='sync_unobserved', status='uncertain', next_steps=(),
                             blockers=('core_process_lost',))

    code, report = observed
    ids = set(subject.operation_ids)
    results = [op for op in report.get('operations', []) if op.get('operation_id') in ids]
    states = {op.get('state') for op in results}
    if states & {'started', 'uncertain'} or {op['operation_id'] for op in results} != ids or len(results) != len(ids):
        status = 'uncertain'
    elif states == {'verified'}:
        status = 'verified'
    else:
        status = 'blocked'
    blockers = [code] if status != 'verified' and code != 'ok' else []
    blockers.extend(b for op in results for b in op.get('blockers', []))
    steps = tuple(dict.fromkeys(n for op in results for n in op.get('next_steps', [])))
    sync = report.get('sync_status', 'sync_unobserved')
    observation = None
    if report.get('remote_observation') is not None:
        try:
            observation = CoreArtifactRef.model_validate_json(json.dumps(report['remote_observation']))
        except ValidationError:
            raise BatchRuntimeError('core_response_invalid', 'invalid remote observation reference') from None
    if sync == 'remote_observed' and (observation is None or status != 'verified'):
        raise BatchRuntimeError('core_response_invalid', 'remote observation evidence missing')
    return SubjectReport(**fields, status=status, blockers=tuple(dict.fromkeys(blockers)), next_steps=steps,
                         sync_status=sync, remote_observation=observation)


def build_report(manifest, preview, selected, observations):
    subjects = []
    for entry in preview.plans:
        observed = observations.get(canonical_sha256(entry.reference))
        subjects.extend(_subject_report(entry, subject, selected, observed) for subject in entry.subjects)
    return BatchReport(schema_version='paper_reader_batch.report.v3', manifest_sha256=preview.manifest_sha256,
                       plan_refs=manifest.plan_refs, subjects=tuple(subjects))
