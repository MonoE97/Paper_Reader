"""The sole owner of approved sends; durable intent always precedes HTTP."""
import json
from uuid import uuid4

from paper_reader.official.files import fingerprint_pdf
from paper_reader.official.uploads import UploadError
from paper_reader.official.models import CredentialProvider, ItemCreate, ItemPatch, ZoteroGateway
from paper_reader.operations.contracts import Approval, ChangePlan, WorkflowError, AddToCollections, UploadAttachment
from paper_reader.operations.execution_state import (CleanupBinding, NoteBinding, OperationBinding, can_send,
    histories, history, record, report, validate_approval, validate_plan, operation_stages, upload_can_resume)
from paper_reader.operations.reconcile import reconcile_operation
from paper_reader.operations.store import RunStore
from paper_reader.zotero_live import _parse_headings
from paper_reader.operations.cleanup import fresh_cleanup


def _fresh(plan, binding, gateway):
    if gateway.context != plan.context:
        raise WorkflowError('instance_changed', 'plan belongs to another instance/library')
    op, candidate = binding.operation, binding.candidate
    version = gateway.get_library_version()
    if gateway.get_item(op.payload.parent_key) != candidate.target.parent:
        raise WorkflowError('plan_stale', 'approved parent changed')
    children = gateway.get_children(op.payload.parent_key)
    if binding.attachment not in children:
        raise WorkflowError('plan_stale', 'selected attachment changed')
    if fingerprint_pdf(gateway.get_file_path(binding.attachment.key)) != candidate.source:
        raise WorkflowError('source_changed', 'analyzed PDF changed')
    if gateway.item_exists(op.target_key) or any(
            child.data.item_type == 'note' and _parse_headings(child.data.note)[0] == op.payload.title
            for child in children):
        raise WorkflowError('plan_stale', 'approved note key or title is occupied')
    if gateway.get_library_version() != version:
        raise WorkflowError('plan_stale', 'library changed during preflight')
    return version


def _preflight(plan, binding: OperationBinding, gateway, store):
    if isinstance(binding, CleanupBinding):
        return fresh_cleanup(plan, binding, gateway, store)
    if isinstance(binding, NoteBinding):
        return _fresh(plan, binding, gateway)
    from paper_reader.ingest.execution import fresh_import
    return fresh_import(plan, binding.operation, gateway, store)


def _send(plan, binding: OperationBinding, gateway, store, key, version, started):
    op = binding.operation
    if isinstance(binding, CleanupBinding):
        return (gateway.patch_cleanup_item(op.target_key, op.payload,
                expected_version=op.before.version, credentials=key),)
    if isinstance(binding, NoteBinding):
        payload = ItemCreate(key=op.target_key, parent_key=op.payload.parent_key,
                            html=op.payload.html, tags=op.payload.tags)
    else:
        from paper_reader.ingest.execution import create_request, expected_before
        if isinstance(op, AddToCollections):
            before = expected_before(plan, op, store)
            return (gateway.patch_item(op.target_key, ItemPatch(collections=op.payload.collections),
                                       expected_version=before.version, credentials=key),)
        payload = create_request(op)
    return gateway.create_items((payload,), library_version=version, credentials=key, write_token=started.attempt_id)


def _send_failure(plan, binding, gateway, store, key, version, started):
    """Classify a durable send. Only readback can establish success."""
    try:
        results = _send(plan, binding, gateway, store, key, version, started)
    except UploadError as exc:
        return ('uncertain' if exc.uncertain else 'blocked', exc.code)
    except Exception:
        return 'uncertain', 'write_uncertain'
    if len(results) != 1 or results[0].key != binding.operation.target_key or results[0].state == 'unknown':
        return 'uncertain', 'write_uncertain'
    if results[0].state == 'failed':
        return 'blocked', results[0].error_code
    return None


_STOP_ERRORS = ('auth_required', 'auth_denied', 'rate_limited')


def _apply_operation(plan, binding: OperationBinding, approval, events, *, gateway, credentials, store) -> bool:
    """Advance one selected operation. Return True when the whole apply must stop."""
    op = binding.operation
    if not can_send(events):
        if not isinstance(binding, NoteBinding) and events[-1].state == 'verified':
            return False
        last = reconcile_operation(plan, binding, gateway=gateway, store=store)
        if not isinstance(op, UploadAttachment):
            if isinstance(binding, CleanupBinding):
                return last.state != 'verified'
            return isinstance(op, AddToCollections) and last.state == 'blocked'
        events = history(plan, op.operation_id, store)
        if not upload_can_resume(events, store):
            return False

    _preflight(plan, binding, gateway, store)
    stage = operation_stages(op)[0]
    # A resumed attempt remains bound to its original approval.
    if events:
        approval = store.load(events[-1].approval)
    if not events or events[-1].state in ('blocked', 'uncertain'):
        record(plan, op.operation_id, approval, store, state='approved', stage=stage,
               attempt_id=uuid4().hex, readback=events[-1].readback if events else None)

    if isinstance(op, UploadAttachment):
        from paper_reader.ingest.upload import upload_attachment
        code = upload_attachment(plan, op, approval, gateway=gateway, credentials=credentials, store=store)
        if code is None:
            reconcile_operation(plan, binding, gateway=gateway, store=store)
        return code in _STOP_ERRORS

    try:
        key = credentials.get_key(plan.context)
    except WorkflowError as exc:
        record(plan, op.operation_id, approval, store, state='blocked', stage=stage, error_code=exc.code)
        return True
    # The native dialog can stay open while the user edits the library.
    for ref in plan.inputs:
        store.read_bytes(ref)
    version = _preflight(plan, binding, gateway, store)
    started = record(plan, op.operation_id, approval, store, state='started', stage=stage)
    failure = _send_failure(plan, binding, gateway, store, key, version, started)
    del key
    if failure:
        state, code = failure
        last = record(plan, op.operation_id, approval, store, state=state, stage=stage, error_code=code)
        if code == 'auth_required':
            credentials.invalidate(plan.context)
        if code in _STOP_ERRORS:
            return True
    else:
        try:
            last = reconcile_operation(plan, binding, gateway=gateway, store=store)
        except WorkflowError as exc:
            last = record(plan, op.operation_id, approval, store, state='uncertain', stage='readback', error_code=exc.code)
    # Later operations may depend on the revision or preserved contents of the patched item.
    return stage == 'patch' and last.state != 'verified'


def apply_plan(plan: ChangePlan, approval: Approval, *, gateway: ZoteroGateway,
               credentials: CredentialProvider, store: RunStore):
    # Admission is entirely local; even native authorization requires a valid approval.
    approval = validate_approval(plan, approval, store)
    selected_ids = approval.selected_operation_ids
    selected = [b for b in validate_plan(plan, store) if b.operation.operation_id in selected_ids]
    histories(plan, selected_ids, store)
    if gateway.context != plan.context:
        raise WorkflowError('instance_changed', 'plan belongs to another instance/library')
    with store.library_lock(plan.context):
        for binding in selected:
            op = binding.operation
            journals = histories(plan, (op.operation_id, *op.depends_on), store)
            store.bind_operation(plan, op.operation_id)
            if any(not journals[dep] or journals[dep][-1].state != 'verified' for dep in op.depends_on):
                continue
            if _apply_operation(plan, binding, approval, journals[op.operation_id],
                                gateway=gateway, credentials=credentials, store=store):
                break
        result = report(plan, store, selected=selected_ids)
        store.publish(result)
        return result


def retry_operation(plan: ChangePlan, *, operation_id: str, acknowledge_no_match: bool,
                    confirmation_ref: str, gateway: ZoteroGateway, store: RunStore):
    if acknowledge_no_match is not True or not isinstance(confirmation_ref, str) or not confirmation_ref.strip():
        raise WorkflowError('approval_mismatch', 'retry requires explicit no-match acknowledgement and confirmation')
    bindings = validate_plan(plan, store)
    binding = next((b for b in bindings if b.operation.operation_id == operation_id), None)
    if binding is None:
        raise WorkflowError('approval_mismatch', 'retry names an unknown operation')
    events = history(plan, operation_id, store)
    if not events or any(e.state == 'verified' for e in events):
        raise WorkflowError('approval_mismatch', 'operation has no retryable attempt')
    with store.library_lock(plan.context):
        store.bind_operation(plan, operation_id)
        events = history(plan, operation_id, store)
        if events[-1].state not in ('uncertain', 'started') or any(e.state == 'verified' for e in events):
            raise WorkflowError('approval_mismatch', 'operation is not awaiting no-match retry')
        last = reconcile_operation(plan, binding, gateway=gateway, store=store)
        if (last.state != 'uncertain' or last.readback is None
                or json.loads(store.read_bytes(last.readback)).get('matches') != []):
            raise WorkflowError('approval_mismatch', 'latest reconciliation is not a no-match result')
        _preflight(plan, binding, gateway, store)
        approval = store.load(last.approval)
        if (confirmation_ref == approval.confirmation_ref
                or any(e.confirmation_ref == confirmation_ref for e in events)):
            raise WorkflowError('approval_mismatch', 'retry requires a new confirmation reference')
        record(plan, operation_id, approval, store, state='approved', stage=operation_stages(binding.operation)[0], attempt_id=uuid4().hex,
               readback=last.readback, confirmation_ref=confirmation_ref)
        result = report(plan, store)
        store.publish(result)
        return result


def plan_status(plan: ChangePlan, *, store: RunStore):
    validate_plan(plan, store)
    return report(plan, store)
