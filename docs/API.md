# API and AssetFlow integration contract

All AuditLens `/api/*` routes require `Authorization: Bearer <existing AssetFlow JWT>` (or literal `demo` only in demo mode). In live mode `/auth/me` determines identity and role. No role is trusted from request JSON or JWT decoding in the copilot.

| AuditLens route | Behavior |
|---|---|
| GET `/health` | Public liveness/mode; not an assertion of live LLM acceptance |
| POST `/api/investigations` | `{cycle_id,item_id,question?}` → stored grounded proposal; 201 |
| GET `/api/findings` | Current owner's latest 100 proposal summaries |
| GET `/api/findings/{id}` | Owner-only evidence, clauses, finding, state and receipt |
| POST `/api/findings/{id}/review` | `{action:"approve"|"reject",note,finding_edit?}`; approve applies only the stored mark. `finding_edit` is accepted on approve only |
| POST `/api/demo/change-asset` | Demo mode only. Advances the synthetic audit item timestamp so the reviewer can try the stale-evidence block and reinvestigate path. Not registered in live mode. |

The optional `finding_edit` on approval has the strict shape `{cause, recommended_action}` with nonblank text and the same sensitive-literal guard as other inputs. The model draft remains unchanged in `payload.finding`; the reviewer edit is stored in `review.finding_edit` and is returned with the hazard record. Retrying the same approval must use the same edit. The AssetFlow write endpoint still receives only the mark, review note, evidence references and policy references; it does not receive cause/action text. Reject requests must not include `finding_edit`.

Each investigation response also includes `payload.telemetry`, computed from the stored provider usage traces: elapsed seconds, generation/embedding call counts, token totals, and cost in USD. Token or cost totals are `null` when any call lacks recorded usage or configured pricing; unknown usage is never shown as zero cost. Demo and pre-model refusals report zero calls.

No token is accepted from an LLM, query parameter, policy chunk or review body. Request bodies are bounded to 16 KB at the application layer; deploy a proxy body-size limit too. Investigation errors do not imply that an application succeeded. If a write response is lost, stored state remains APPLYING and retry must use the identical action/note/edit.

## Official MCP tools

All take `{cycle_id,item_id}`. Every call rechecks manager identity, open cycle and item membership. Reads are bounded to 1,000 paginated rows and a one-megabyte upstream response; over-budget histories refuse rather than silently truncate pagination.

| MCP tool | Existing AssetFlow route(s) |
|---|---|
| get_audit_item | GET `/auth/me`, `/audits/:id`, `/audits/:id/items` |
| get_asset | Above binding, then GET `/assets/:assetId` |
| get_allocation_history | Binding, then GET `/assets/:assetId/history` → allocations |
| get_transfers | Binding, then GET `/transfers?assetId=...` |
| get_maintenance_history | Binding, then GET `/assets/:assetId/history` → maintenance |
| get_activity | Binding, then GET `/activity?entityType=Asset&entityId=...` |

Activity is Asset-entity activity, not every indirect allocation/transfer event. The separate history tools cover those domains. Payload projection can omit fields that a future finding needs; incomplete evidence must lead to refusal/review, not inference from absence. For policy applicability, the bound item response carries the audit cycle's department scope, jurisdiction, and start date as `department`, `jurisdiction`, and `auditDate`. The current AssetFlow companion schema exposes jurisdiction as an optional cycle field; older cycles or cycles without it cause a pre-model refusal. The Copilot never guesses jurisdiction from location.

## Policy applicability metadata

Each `Clause` has explicit `department`, `jurisdiction`, `effective_from`, and `effective_to` metadata. `ALL` is an explicit wildcard for the first two fields; it does not stand in for missing context. An explicit JSON `effective_to: null` means open-ended and is stored as the `9999-12-31` sentinel in PostgreSQL. Missing metadata, malformed dates, wrong department/jurisdiction, future clauses, and expired clauses are excluded before model input. Missing audit context excludes all clauses and logs the missing field; the investigation returns a structured refusal. Refused findings include the structured `refusal_reason` (`low_relevance`, `missing_policy_context`, `empty_evidence`, `conflicting_evidence`, or `model_insufficient`); the review UI shows it with an explanation. No reranker is used.

Two authored corpora are bundled. `corpus/company_policies.json` is the standalone demo corpus: 27 realistic company-style clauses (25 active, 2 inactive) with explicit scope and effective-date metadata. `corpus/policies.json` is the 65-clause synthetic fixture corpus used by the evaluation runner and the live policy database. Neither is a real organization's policy.
## New AssetFlow write endpoint (companion change)

`POST /api/audits/:cycleId/items/:itemId/copilot-decisions`, ADMIN/ASSET_MANAGER only:

```
{
  "idempotencyKey": "<proposal UUID v4>",
  "expectedUpdatedAt": "<original AuditItem.updatedAt ISO timestamp>",
  "result": "VERIFIED | MISSING | DAMAGED",
  "notes": "<human review note>",
  "evidenceRefs": ["E1"],
  "policyRefs": ["AF-04.1"]
}
```

Transaction: cycle row lock → per-actor/key advisory lock → receipt check → open cycle/item binding/freshness check → mark + receipt + activity + discrepancy in-app notifications. Reject stale item (409), changed key body (409), closed cycle (409), invalid result (400), unauthorized caller (401/403), wrong cycle/item (404).

AssetFlow stores provenance references but does not independently query the AuditLens corpus or prove model authorship; the authenticated manager is responsible for the explicit reviewed decision. The public ordinary marking API remains available with its existing semantics.
