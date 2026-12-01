"""Pure plan previews and immutable records of explicit, closed selections."""
from pathlib import Path

from paper_reader.ingest.contracts import IdentificationProposal
from paper_reader.operations.contracts import (
    Approval, ChangePlan, CleanupOperation, PlanPreview, PreviewSubject, WorkflowError,
)
from paper_reader.operations.store import RunStore, artifact_ref
from paper_reader.storage import canonical_json_bytes, new_random_id, rfc3339_utc


def _subjects(plan: ChangePlan, store: RunStore | None) -> tuple[PreviewSubject, ...]:
    detail = plan.import_details
    if detail is not None and not plan.operations:
        title = f'源 PDF 文件 {Path(detail.source.resolved_path).name}'
        if store is not None:
            proposal = store.load(detail.proposal)
            if (not isinstance(proposal, IdentificationProposal) or proposal.run_id != plan.run_id
                    or proposal.source != detail.source):
                raise WorkflowError('verification_failed', 'import preview does not bind its proposal')
            if proposal.title and proposal.title.strip():
                title = proposal.title
        return (PreviewSubject(subject_id=plan.run_id, title=title, status=detail.status,
            reasons=detail.blockers or ('所选条目已有相同 PDF，可沿用现有附件。',), operation_ids=()),)

    groups = {}
    for op in plan.operations:
        # Historical cleanup plans share a run-level subject_id. Each pair already binds distinct evidence.
        subject_id = f'pair_{op.evidence.sha256}' if isinstance(op, CleanupOperation) else op.subject_id
        groups.setdefault(subject_id, []).append(op)
    subjects = []
    for subject_id, ops in groups.items():
        blockers = tuple(dict.fromkeys(blocker for op in ops for blocker in op.blockers))
        subjects.append(PreviewSubject(subject_id=subject_id, title=ops[0].subject_title,
            status='blocked' if blockers else 'ready', reasons=blockers or tuple(dict.fromkeys(op.reason for op in ops)),
            operation_ids=tuple(op.operation_id for op in ops)))
    return tuple(subjects)


def preview_plan(plan: ChangePlan, *, store: RunStore | None = None) -> PlanPreview:
    plan = ChangePlan.model_validate_json(canonical_json_bytes(plan))
    return PlanPreview(plan=artifact_ref(plan), context=plan.context,
                       operations=plan.operations, content=plan.content, import_details=plan.import_details,
                       subjects=_subjects(plan, store))


def validate_plan_artifacts(plan: ChangePlan, store: RunStore) -> None:
    """Shared immutable closure check, independent of executable operation types."""
    if store.load(artifact_ref(plan)) != plan:
        raise WorkflowError('approval_mismatch', 'plan differs from its stored artifact')
    for ref in plan.inputs:
        store.read_bytes(ref)


def approve_plan(plan: ChangePlan, *, selected_operation_ids: tuple[str, ...],
                 expected_plan_sha256: str, confirmation_ref: str, store: RunStore) -> Approval:
    preview = preview_plan(plan)
    if preview.plan.sha256 != expected_plan_sha256:
        raise WorkflowError('approval_mismatch', 'plan differs from the preview being confirmed')
    # Validate caller types before converting the selection to a set or touching storage.
    approval = Approval(schema_version='paper_reader.zotero-approval.v3', approval_id=new_random_id('approval'),
        run_id=plan.run_id, plan=preview.plan, selected_operation_ids=selected_operation_ids,
        confirmed_at=rfc3339_utc(), confirmation_ref=confirmation_ref)
    selected = set(approval.selected_operation_ids)
    operations = {op.operation_id: op for op in preview.operations}
    if selected - operations.keys():
        raise WorkflowError('approval_mismatch', 'selection names an unknown operation')
    for operation_id in selected:
        operation = operations[operation_id]
        if set(operation.depends_on) - selected:
            raise WorkflowError('dependency_excluded', 'selection excludes a required dependency')
        if operation.blockers:
            raise WorkflowError('approval_mismatch', 'selected operation has unresolved blockers')
    validate_plan_artifacts(plan, store)
    approval = approval.model_copy(update={'selected_operation_ids': tuple(
        op.operation_id for op in preview.operations if op.operation_id in selected)})
    store.publish(approval)
    return approval
