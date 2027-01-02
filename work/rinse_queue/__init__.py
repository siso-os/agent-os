"""Self-Verifying Rinse Queue & Failure-to-Gate Compiler for siso-os/agent-os."""
from __future__ import annotations

from work.rinse_queue.failure_to_gate import (
    ADR0031_REPOS,
    FAILURE_CLASSES,
    FAILURE_EVENT_SCHEMA,
    GATE_SPEC_SCHEMA,
    RULE_FAMILIES,
    compile_failure_batch,
    compile_failure_event,
    scan_for_pii_or_secrets,
)
from work.rinse_queue.queue import (
    ALLOWED_SPDX_LICENSES,
    ALLOWED_TRANSITIONS,
    GATE_NAMES,
    QUEUE_SCHEMA,
    RECEIPT_SCHEMA,
    RinseQueue,
    StateTransitionError,
    evaluate_admission_gates,
    verify_receipt,
)
from work.rinse_queue.scars_ingest import (
    CANDIDATE_SCHEMA,
    INGEST_SCHEMA,
    ingest_scars_file,
    ingest_scars_payload,
)

__all__ = [
    "ADR0031_REPOS",
    "ALLOWED_SPDX_LICENSES",
    "ALLOWED_TRANSITIONS",
    "CANDIDATE_SCHEMA",
    "FAILURE_CLASSES",
    "FAILURE_EVENT_SCHEMA",
    "GATE_NAMES",
    "GATE_SPEC_SCHEMA",
    "INGEST_SCHEMA",
    "QUEUE_SCHEMA",
    "RECEIPT_SCHEMA",
    "RULE_FAMILIES",
    "RinseQueue",
    "StateTransitionError",
    "compile_failure_batch",
    "compile_failure_event",
    "evaluate_admission_gates",
    "ingest_scars_file",
    "ingest_scars_payload",
    "scan_for_pii_or_secrets",
    "verify_receipt",
]
