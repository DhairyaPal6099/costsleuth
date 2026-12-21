# CostSleuth: verified assumptions, architecture, Phase 1 plan

Status: **Phase 1 approved 2026-12-16; in progress.** Task 1 (repo bootstrap) done. Task 4 (credential provider) done; its sandbox test awaits a run against the sandbox tenant. Task 5 (DB schema, RLS) done and green in CI. Task 9 (HTTP and retry layer) done; its sandbox test confirms the QPU header format, which Learn doesn't document. Task 10 (inventory ingest) done; it lists subscriptions explicitly and drops any row whose `tenantId` isn't the target tenant, because Learn doesn't say whether tenant-scope ARG queries include Lighthouse-delegated subscriptions. Task 11 (change ingest) done: ARG `resourcechanges` (14-day re-read) and Activity Log (succeeded Administrative and Autoscale writes, deletes and actions), deduplicated on each source's event ID; `changedBy`, `caller` and `claims` are dropped and emails in diffs redacted. Task 12 (cost ingest via Query API) done: per subscription and calendar month, ActualCost and AmortizedCost grouped by ResourceId × MeterId, replacing the window (default last 3 days). Learn doesn't document the dimension names, the `Cost` column, `nextLink` paging or the max range; the sandbox test checks them. Pricing model and commitment stay empty on this path (two group-bys only); exports fill them. Task 15 (simulator) done: `costsleuth sim seed --tenant demo` writes a deterministic 90-day tenant with weekly seasonality, a reserved VM, and four injected spikes (SKU change, scale-out, new resource, unexplained egress jump) whose ground truth drives Task 16's tests. Simulated tenants are flagged `tenant.simulated` (migration 0002) and refused by every Azure ingest. Task 16 (anomaly engine) done: robust z-score (median and MAD, noise pooled over 28 days of residuals) against a same-weekday baseline, day-over-day and week-over-week, flagged only when z ≥ 3.5 and the change clears both $1/day and 20%; separate rules for new and stopped cost; adjacent days merged into one anomaly with a walked-back start date; drivers ranked by share of the change; the last two days marked provisional. `costsleuth detect` upserts results per tenant; `costsleuth sim eval` scores the engine against simulator ground truth (100 seeds at 3% noise: all 400 spikes found with the exact start date, 0 false alarms with or without spikes planted). Task 13 (export reader) is deferred until the sandbox agreement type is known (§7 #5).
Docs verified: 2026-12-15 against Microsoft Learn (links in §1).

---

## North star

CostSleuth is a **catalog of cost-optimization workflows** that users turn on one at a time:

1. The user grants CostSleuth the **minimum** read access.
2. The dashboard shows savings opportunities and the workflows that address them (scheduled shutdown, rightsizing, and more over time).
3. Each workflow declares, in a machine-readable manifest:
   - the exact permissions it needs on each cloud
   - the scopes it may touch
   - what it changes
   - how to roll it back
4. Setup is guided. The user grants that workflow's permissions through a cloud-native one-click flow (Deploy to Azure template, AWS CloudFormation Quick-Create, GCP Cloud Shell), reviewing them in their own portal.
5. After approval, the workflow runs on its own, inside its declared scope. It has dry-run previews, the kill switch, rollback, an audit trail, and measured savings.

**Design consequence:** workflows are plugins behind a stable interface: manifest, `plan()` (dry-run), `apply()`, `verify()`, `rollback()`, and `measure_savings()`. The action guard (§2) enforces the manifest's declared scope and actions at run time. VM scheduling and rightsizing are the first two plugins, not special cases.

**To verify before designing the UI:** whether any of the three portals allows third-party UI inside the portal (assumed no). The candidate in-portal option for Azure is a Workbook, which can also trigger ARM actions.

## 0. Direction changes (2026-12-15)

- **Open source and self-hosted first.** The main way to run it is `docker compose up` on a laptop: Postgres, the API, the worker and the web app. A multi-tenant hosted mode stays possible, but it's optional.
- **Signing in to Azure when self-hosted:** the app uses the operator's own `az login` session (`DefaultAzureCredential`) or a service principal with a certificate. The managed-identity federation design in §2 applies only to hosted mode.
- **Bring your own model.** A provider adapter supports Anthropic, OpenAI, and any OpenAI-compatible local server such as Ollama or LM Studio, so models like Qwen run locally. Consumer chat subscriptions (Claude Pro, ChatGPT Plus) don't include API access, so you need an API key or a local model. Running a local model means cost data never leaves the machine. Eval scores are published for each model.
- **Multi-cloud later (AWS, GCP).**
  - Cloud-specific code sits behind adapters, and every cost row is normalized to **FOCUS** as the internal schema.
  - Each cloud gets its own allowlisted official docs corpus.
  - Whether AWS and GCP FOCUS exports cover what we need will be checked when that work starts.
- **License: Apache-2.0** (decided 2026-12-15). It's permissive, includes a patent grant, and companies can adopt it freely. The project was renamed **CostSleuth** because "CostPilot" was already in use.
- **No cloud hosting is needed to run CostSleuth.** Each user runs their own copy. As a result, the hosted-only parts of §2 move out of Phase 1: Container Apps, ACR, Key Vault, the managed identity with federated credential, and the multi-tenant app registration. Phase 1 needs only `docker compose` (Postgres, API, worker, web) and the user's own Azure sign-in. Secrets such as LLM API keys go in a local `.env` file or the OS keychain. Tenant isolation (RLS) stays, because one install can manage several Azure tenants, for example an MSP's.
- **Free project infrastructure:** GitHub Actions (CI), GitHub Container Registry (published images), GitHub Pages (docs site), and GitHub Releases.
- **Optional public demo (later):** a read-only instance running on simulated data, with explanations generated ahead of time so the demo makes no live LLM calls and has no API cost. The free host for it will be chosen and verified when we build it.

## 1. Where the docs differ from the brief

Severity: 🔴 changes the design · 🟠 changes implementation · 🟢 confirms or minor.

### Onboarding and identity

| # | Assumption in the brief | What the docs say | Impact |
|---|---|---|---|
| 1 🔴 | Lighthouse supports a custom action-tier role. | **Lighthouse supports built-in roles only.** It rejects Owner, roles with `DataActions`, and roles containing `Microsoft.Authorization/*` writes. User Access Administrator is allowed only to assign roles to managed identities. | Over Lighthouse, the action tier has to use a built-in role. Start/deallocate: *Desktop Virtualization Power On Off Contributor* (`40c5ff49-…`), which has start/stop/restart/deallocate plus some AVD host-pool permissions. Resize needs *Virtual Machine Contributor*, which grants `virtualMachines/*` (**including delete**) and `storageAccounts/listKeys`. Our code enforces "never delete", but RBAC won't. This must be disclosed to partners. |
| 2 🔴 | Lighthouse can delegate at management-group scope. | Delegations are **subscription or resource group** only. | Partners onboard each subscription. At scale, they can deploy the delegation with Azure Policy at MG scope (Phase 4). |
| 3 🔴 | Lighthouse gives cost data. | Cross-tenant Cost Management through Lighthouse is documented **only for CSP partners whose customers are on the Azure plan**, and only at **retail rates, pre-tax**. Lighthouse also **doesn't support data-plane calls** (blob reads, Key Vault), so we can't read exported cost files that way. | For non-CSP MSPs, cost ingestion needs the direct path (our app consented in the client tenant, Cost Management Reader there), even when inventory and actions go through Lighthouse. For CSP partners, costs are at retail rates, so savings claims there must be labelled "retail-rate". |
| 4 🟠 | A managed identity can be the federated credential on the app. | Confirmed, with constraints: it must be a **user-assigned** MI, in the **same tenant as the app registration**. Cross-tenant resource access works if the app is multi-tenant and provisioned in the target tenant. Limit: **20 FICs per app**. Python: `ManagedIdentityCredential` → `ClientAssertionCredential(tenant_id=<customer>, client_id=<app>, …)` with audience `api://AzureADTokenExchange`. | No secrets and no certificates. One UAMI on Container Apps. We create one credential object per customer tenant ID. |
| 5 🟠 | Read roles are enough to read costs. | Cost Management Reader works at MG, subscription and RG scope. **EA** also needs the "AO view charges" policy on. **MCA** needs the billing-profile "Azure charges" policy on. Cost Management has "limited support for cross-tenant authentication": a newly granted cross-tenant SP can get *Access denied* for about an hour. | The onboarding validator checks billing policy and retries cost access with backoff for up to about 1 hour before it reports failure. |

### Cost ingestion

| # | Assumption in the brief | What the docs say | Impact |
|---|---|---|---|
| 6 🔴 | FOCUS exports are available wherever exports are. | FOCUS is **not supported for MOSP** (legacy pay-as-you-go) billing scopes or subscriptions, and **not at MG scope**. MG-scope exports are **EA only**, usage-only, CSV, uncompressed. | Use FOCUS where the agreement supports it (EA, MCA, MPA). Fall back to actual + amortized exports for MOSP. Detect the agreement type during onboarding. |
| 7 🔴 | The read tier can set up exports. | Creating an export needs **write** on the export scope (Cost Management Contributor or Contributor) plus **write on the storage account**. Firewalled storage also needs `roleAssignments/write` (Cost Management assigns Storage Blob Data Contributor to the export's system MI). Reading blobs needs a **DataAction** (Storage Blob Data Reader). | The **customer's onboarding Bicep creates the export and storage** (`Microsoft.CostManagement/exports`), so our SP never holds export write. We get Storage Blob Data Reader on that one container (direct path only, since #3 rules it out over Lighthouse). |
| 8 🟠 | Throttling is generic 429 handling. | The Query API is limited by **QPU per tenant**: 12 per 10 s, 60 per minute, 600 per hour. About 1 QPU per month of data queried. Headers: `x-ms-ratelimit-microsoft.costmanagement-qpu-{retry-after,consumed,remaining}`. **At most 2 group-by clauses** per query. Data refreshes about every 4 hours, and Microsoft recommends calling no more than once a day. Pages through `nextLink`. Latest api-version is `2026-06-01`. | The two-dimension limit means resource × meter breakdowns need a query per subscription grouped by `ResourceId, MeterId`, with service and RG joined from inventory. Use a token-bucket QPU budget **per customer tenant** and cache once per day. |
| 9 🟢 | Exports land in a predictable layout. | Exports are always partitioned (<1 GB per file) with a `manifest.json`. Overwrite is on by default. Path: `<container>/<dir>/<export>/<YYYYMMDD-YYYYMMDD>/<runId>/`. During the first 5 days of a month, a hidden second run rewrites the previous month. Backfill: up to 13 months through the portal, up to 7 years through `Exports - Execute`. | The reader follows the manifest only and never guesses file names. The previous month is re-ingested until about day 6, which also matters for savings finalization (#16). |
| 10 🟠 | The Cost Details API is an option for small tenants. | The Cost Details API is **EA and MCA only**. For other account types, Microsoft points to exports or the legacy Consumption Usage Details API. | Small tenants use the aggregated **Query API**. Line-item detail comes from exports. |

### Spike detection and explanation

| # | Assumption in the brief | What the docs say | Impact |
|---|---|---|---|
| 11 🔴 | We can pull existing Cost Management anomaly alerts. | **There's no API to list detected anomalies.** Anomaly alerts are **email-only** scheduled actions (`InsightAlert`). They're subscription scope only, limited to 5 per subscription, and need Cost Management Contributor to create. The model trains on 60 days of history and runs 36 hours after the day closes (UTC). | Drop this from the MVP. Our own detector is the source of truth. We can still read the alert *rules* (scheduledActions read) and say "you already have anomaly alerts configured". |
| 12 🟢 | Advisor cost recommendations are available. | Advisor recommendations are queryable through **Resource Graph** (`advisorresources`, `properties.category == 'Cost'`) with Reader. Filter on status, because suppressed recommendations are included. | No extra role. Same ARG client as inventory. |
| 13 🟠 | The Activity Log explains changes. | ARG `resourcechanges` gives property-level diffs (for example `properties.hardwareProfile.vmSize` before and after), `changedBy`, `clientType` and `operation`, within about 5 minutes. **It keeps only 14 days.** The Activity Log keeps 90 days. | Snapshot `resourcechanges` daily into our DB so explanations still work after 14 days. Use the Activity Log for scale and deploy events that ARG doesn't diff. |
| 14 🟢 | ARG limits are standard. | ARG allows about 15 queries per 5 s per user (headers `x-ms-user-quota-remaining` and `-resets-after`), 1,000 rows per page through `skipToken`, and 10,000 subscriptions per query. Group fewer than 300 subscriptions per query. | Paginate, read the headers, add jitter. |

### Rightsizing

| # | Assumption in the brief | What the docs say | Impact |
|---|---|---|---|
| 15 🔴 | Memory is only available with guest metrics or AMA. | VMs now expose **`Available Memory Bytes` and `Available Memory Percentage` as host platform metrics** (PT1M, not preview, no agent). | Memory is usually known. We mark it *unknown* only when the series comes back empty. Other metrics we'll use: `Percentage CPU`, `Network In Total` and `Out Total`, `Disk Read/Write Bytes`, `VM Cached/Uncached IOPS/Bandwidth Consumed Percentage`, and `CPU Credits Remaining` for B-series. |
| 16 🟠 | Metrics are fetched per VM. | `metrics:getBatch` takes up to **50 resources per call**, which must share subscription, region and type. It needs **Monitoring Reader at subscription scope** (RG scope fails). It has no paging, is billed per call, and is served from `<region>.metrics.monitor.azure.com`, which is data plane and so **not available over Lighthouse**. | Use the batch API on the direct path. Fall back to per-resource ARM `Microsoft.Insights/metrics` under Lighthouse or for RG-only grants. Phase 3. |
| 17 🟠 | Resizing just reboots. | **A resize always restarts a running VM.** It sometimes needs a deallocation first, which releases dynamic IPs. **Windows:** temp-disk ↔ no-temp-disk resizes aren't allowed. **SCSI → NVMe** isn't allowed. In an **availability set**, all VMs may need deallocating. A failed resize still *shows* the new size in the model. `virtualMachines/write` is required and **can't be narrowed** to just the size. | MVP rightsizing excludes VMs in availability sets and blocks temp-disk or NVMe transitions. Health verification reads the actual state (instanceView plus `resourcechanges`), not the model. Supported sizes come from `listAvailableSizes` and `Resource SKUs` restrictions for the region. |

### Hosting

| # | Assumption in the brief | What the docs say | Impact |
|---|---|---|---|
| 18 🟢 | Container Apps jobs can host the scheduled work. | Container Apps (Consumption) gives a free grant of **180k vCPU-s, 360k GiB-s and 2M requests per subscription per month**. Jobs have no idle or request charges. Cron is UTC. | That's enough for the jobs at low customer counts. |
| 19 🟢 | Azure SQL Serverless is cheap. | The Azure SQL **free offer** gives 100k vCore-s, 32 GB and 32 GB backup per database per month, up to 10 databases per subscription, with auto-pause at the limit. | This is a $0 option. The catch for Phase 2 is in §2. |

Sources: [Lighthouse roles](https://learn.microsoft.com/en-us/azure/lighthouse/concepts/tenants-users-roles) · [Lighthouse cross-tenant](https://learn.microsoft.com/en-us/azure/lighthouse/concepts/cross-tenant-management-experience) · [Exports](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/tutorial-improved-exports) · [Automation and QPU](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/manage-automation) · [Query API](https://learn.microsoft.com/en-us/rest/api/cost-management/query/usage) · [Cost access](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/assign-access-acm-data) · [Anomalies](https://learn.microsoft.com/en-us/azure/cost-management-billing/understand/analyze-unexpected-charges) · [FIC with MI](https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-config-app-trust-managed-identity) · [ARG throttling](https://learn.microsoft.com/en-us/azure/governance/resource-graph/concepts/guidance-for-throttled-requests) · [Resource changes](https://learn.microsoft.com/en-us/azure/governance/resource-graph/how-to/get-resource-changes) · [Change retention](https://learn.microsoft.com/en-us/azure/governance/resource-graph/changes/resource-graph-changes) · [Advisor in ARG](https://learn.microsoft.com/en-us/azure/advisor/advisor-azure-resource-graph) · [Advisor permissions](https://learn.microsoft.com/en-us/azure/advisor/permissions) · [VM metrics](https://learn.microsoft.com/en-us/azure/azure-monitor/reference/supported-metrics/microsoft-compute-virtualmachines-metrics) · [Metrics batch](https://learn.microsoft.com/en-us/azure/azure-monitor/metrics/migrate-to-batch-api) · [Resize](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/resize-vm) · [Compute built-in roles](https://learn.microsoft.com/en-us/azure/role-based-access-control/built-in-roles/compute) · [ACA billing](https://learn.microsoft.com/en-us/azure/container-apps/billing) · [SQL free offer](https://learn.microsoft.com/en-us/azure/azure-sql/database/free-offer)

**Not yet verified; check during Phase 1 against the sandbox:**
- Whether **Reader** alone is enough for the metrics API. It includes `*/read`, but the docs name Monitoring Reader. We'll assign Monitoring Reader anyway.
- Activity Log retention (90 days, well established).
- The resource-group *opt-in* model for custom role `assignableScopes`.

### Additional issues not in the brief
- **Reservations and savings plans can turn "savings" into $0.** Deallocating a VM covered by a reservation saves nothing on an amortized basis. Savings must be computed on **amortized** cost and must detect commitment coverage (FOCUS `CommitmentDiscountId`; Query API `PricingModel`). Otherwise we'd bill for savings that never happened.
- **Cost data latency.** Microsoft's own anomaly job waits 36 hours. We run day-over-day detection on **D-2** and label D-1 as "provisional".

---

## 2. Proposed architecture

```
                 ┌───────────── CostSleuth tenant (ours) ─────────────┐
 Customer admin  │  Entra app reg (multi-tenant) ◄─ FIC ─ UAMI        │
 ─ consent URL ─►│                                                    │
 ─ onboarding    │  Container Apps env (Consumption, scale-to-zero)   │
   Bicep/CLI     │   ├─ web: FastAPI + server-rendered UI (Easy Auth) │
                 │   ├─ job: ingest (cron daily, per-tenant fan-out)  │
 Customer tenant │   ├─ job: detect+explain (after ingest)            │
  ├ SP (ours)    │   └─ job: scheduler (Phase 2)                      │
  ├ role assigns │  PostgreSQL Flexible B1ms (RLS by tenant_id)       │
  ├ CM export ──►│  Key Vault (Anthropic key, nothing else secret)    │
  │  (their SA)  │  Storage: audit WORM copy (immutability policy)    │
  └ opted-in RGs │  Log Analytics (daily cap) + App Insights          │
                 └────────────────────────┬───────────────────────────┘
                                          │ evidence JSON (pseudonymized)
                                          ▼
                                    Claude API (explanations only)
```

### Stack decisions (changes from the brief marked ⚑)

| Area | Choice | Why |
|---|---|---|
| Compute ⚑ | **Container Apps** (app plus jobs) rather than Functions | One image for API, UI and jobs, and the same container locally. Jobs have native cron, no idle cost, and the free grant covers MVP volume. User-assigned MI for the FIC. We avoid the Functions programming model and Python cold-start quirks. |
| DB ⚑ | **PostgreSQL Flexible Server, Burstable B1ms** (about $13–20/month with 32 GB; check the price in your region) | Always-on, so the Phase 2 scheduler doesn't fight auto-pause. A scheduler polling every few minutes would keep a serverless DB awake and exceed the 100k vCore-s free allowance within days. Native **row-level security** gives defense-in-depth tenant isolation. JSONB for snapshots and evidence. *Alternative:* the Azure SQL free offer at $0 is fine for Phase 1 only. |
| UI ✅ | **Next.js (TypeScript, App Router)**, decided 2026-12-15 | The client is generated from FastAPI's OpenAPI schema so the API contract is typed end to end. Entra sign-in uses Auth.js. |
| Images | ACR Basic (about $5/month), pulled with the MI | No registry password. |
| LLM | Anthropic Python SDK, `claude-opus-5-5`, structured outputs, server-side refusal fallback | Explanations only. Model choice is yours; Haiku 5.5 would cost far less per explanation. |
| IaC / CI | Bicep, plus the Microsoft Graph Bicep extension for the app registration and FIC. GitHub Actions with OIDC into Azure (no secrets), `dev` and `prod` environments, a required reviewer on prod. | |

Estimated idle cost: Postgres about $15–20, ACR about $5, Key Vault, Storage and Log Analytics (with cap) about $3–5, Container Apps about $0. **About $25–30 a month.**

### Identity flow
UAMI → `ClientAssertionCredential(tenant_id=customer_tid, client_id=app_id)` → ARM token **scoped to that customer tenant**. A token issued for tenant A can't read tenant B's subscriptions, which adds a second isolation layer below the DB.

**Lighthouse (Phase 4):** the partner consents our app in *their* tenant, and their delegation's `principalId` is our SP *in the partner tenant*. One token for the partner tenant then covers all the subscriptions they've delegated. This works within the limits in §1 #1–3.

### Customer permissions (direct path)
| Tier | Role | Scope |
|---|---|---|
| Read | Reader, Cost Management Reader, Monitoring Reader | MG (preferred) or each subscription |
| Read (exports, large tenants) | Storage Blob Data Reader | The export container only |
| Action (Phase 2 and 3, opt-in) | Custom `CostSleuth VM Operator`: `virtualMachines/read`, `instanceView/read`, `start/action`, `deallocate/action`, `vmSizes/read`, plus `write` *only in the resize variant* | Each opted-in RG |

The onboarding Bicep (MG and subscription variants) and an `az` CLI wrapper create the role assignments, an optional FOCUS or actual+amortized export with its storage account, and an optional action-tier role definition with RG assignments. The person running it needs Owner, User Access Administrator, or RBAC Administrator.

### LLM grounding design
1. **Evidence builder** (deterministic) emits JSON: anomaly window, baseline vs actual, top drivers (resource, meter, delta $), change events (who, what, before/after), and Advisor items. Each item has an ID such as `E1`, `E2`.
2. **Pseudonymization**: resource names, RGs and subscription IDs become tokens (`VM-1`, `RG-2`). Emails and UPNs in `changedBy` are dropped and replaced with the actor type (User, SP, System). Only the fields one explanation needs are sent.
3. **Structured output** schema: `{summary, claims:[{text, evidence_ids[]}], confidence: conclusive|partial|inconclusive, unknowns[]}`.
4. **Validator** (deterministic): every claim cites existing evidence IDs, and every number and token in the text appears in the cited evidence. On failure, retry once, then fall back to a template explanation. The prompt instructs the model to return `inconclusive` when no change event explains a driver.
5. Tokens are re-hydrated to real names **after** validation, inside our boundary. The evidence, its hash, the prompt version, the model and the output are stored.

### Knowledge sources (decided 2026-12-15: Microsoft Learn only)
- The model never browses the web. It sees only what we put in the prompt.
- **What happened** comes only from the customer's own data: cost rows, resource changes, Activity Log, metrics, Advisor.
- **How Azure billing works** comes only from a **curated corpus of Microsoft Learn pages**:
  - Pages are pulled by a build job through the official Learn MCP server (`https://learn.microsoft.com/api/mcp`) or direct page fetch, from a URL allowlist in the repo.
  - Each chunk is stored with its URL, `updated_at` and fetch date, and searched with Postgres full-text search plus pgvector.
  - The corpus is refreshed on a schedule. Diffs are reviewed before they go live.
  - Every explanation records the corpus snapshot it used.
- **Order of precedence:** customer data > Learn corpus. If two Learn pages disagree, the newer `updated_at` wins and the explanation notes the conflict. The model is told never to resolve a conflict silently.
- Every docs-based statement must cite a corpus chunk ID. The validator checks this the same way it checks evidence IDs.

### Safety model (built in Phase 1, enforced from Phase 2)
- **Action guard:** a single choke point that every ARM write must pass through. It checks, in order:
  - the global kill switch
  - the tenant kill switch
  - that the tenant has actions enabled
  - that the resource ID is under an opted-in RG (from the DB)
  - a **live ARM GET** right before the write to re-check `costsleuth-exclude` and location
  - that the action type is in {start, deallocate, resize}
  - that dry-run is off for this plan
  - that the approval is valid and unexpired

  Any failure is logged and the write doesn't happen. Unit tests cover every branch.
- **Audit:** an append-only `audit_event` table. The app DB role has no UPDATE or DELETE grant on it. A **hash chain** (`prev_hash`) makes tampering detectable, and a nightly copy goes to Blob storage with a time-based immutability policy.
- **Tenant isolation:** `tenant_id` on every row. Postgres RLS uses `current_setting('app.tenant_id')`, set per transaction from the authenticated context, and the app role has no `BYPASSRLS`. Tests attempt cross-tenant reads and writes through the API and through the repository layer.

---

## 3. Repo structure

```
costsleuth/
├─ infra/
│  ├─ platform/            main.bicep + modules (aca, postgres, kv, storage, acr, uami, law)
│  ├─ entra/               app registration + FIC (Graph Bicep extension)
│  └─ onboarding/          customer-facing: mg.bicep, sub.bicep, export.bicep,
│                          action-role.bicep, onboard.sh / onboard.ps1
├─ src/costsleuth/
│  ├─ core/                settings, tenant context, logging, errors
│  ├─ azure/               credentials (per-tenant), http retry/backoff,
│  │                       resource_graph, cost_query, export_reader, activity_log,
│  │                       advisor, monitor (Ph3), compute (Ph2/3)
│  ├─ db/                  SQLAlchemy models, Alembic migrations, RLS policies
│  ├─ ingest/              inventory, costs, changes, advisor pipelines
│  ├─ analysis/            anomaly detection, driver attribution, start-date finder
│  ├─ explain/             evidence builder, pseudonymizer, claude client, validator
│  ├─ actions/             guard (Ph1 skeleton), schedules (Ph2), rightsizing (Ph3)
│  ├─ audit/               append-only writer, hash chain, WORM export
│  ├─ sim/                 synthetic tenant + cost generator with injected spikes
│  ├─ api/                 FastAPI routers
│  ├─ web/                 Jinja2 templates + HTMX
│  └─ jobs/                CLI entrypoints for ACA jobs (ingest, detect, ...)
├─ tests/  unit/ · isolation/ · integration/ (sandbox, opt-in marker)
├─ .github/workflows/      ci.yml, deploy-dev.yml, deploy-prod.yml
├─ docs/
└─ pyproject.toml          (uv, ruff, mypy, pytest)
```

## 4. Data model (Phase 1 tables, plus stubs for later phases)

Every table has `tenant_id uuid not null` and an RLS policy. Money is stored as `numeric(18,6)` with a currency column, never float.

| Table | Key columns |
|---|---|
| `tenant` | id, display_name, entra_tenant_id (unique), channel (direct/lighthouse), partner_id?, agreement_type, billing_currency, kill_switch, actions_enabled, created_at |
| `app_user` | tenant_id, entra_oid, role (viewer/approver/admin) |
| `scope_grant` | tenant_id, arm_scope_id, kind (mg/sub/rg), tier (read/action), verified_at, verification jsonb |
| `ingestion_run` | tenant_id, source (query/export/arg/activity/advisor), scope, window_start/end, status, rows, qpu_used, error |
| `resource_snapshot` | tenant_id, resource_id, snapshot_date, type, sku, location, rg, subscription_id, tags jsonb, props_hash |
| `resource_change` | tenant_id, resource_id, change_time, change_type, actor_type, operation, changes jsonb, source |
| `cost_daily` | tenant_id, usage_date, subscription_id, resource_group, resource_id, service_name, meter_id, meter_name, pricing_model, commitment_id?, cost_actual, cost_amortized, currency, ingestion_run_id (partitioned by month) |
| `anomaly` | tenant_id, level (sub/rg/service/meter/resource), key, granularity (dod/wow), period, baseline, actual, delta, score, provisional, status |
| `anomaly_driver` | tenant_id, anomaly_id, resource_id, meter_id, delta, share, rank |
| `explanation` | tenant_id, anomaly_id, evidence jsonb, evidence_sha256, prompt_version, model, output jsonb, validation (pass/fallback), created_at |
| `advisor_rec` | tenant_id, rec_id, resource_id, impact, annual_savings, currency, status, raw jsonb, first_seen, last_seen |
| `audit_event` | tenant_id, seq, at, actor (user oid / system), action, target, before jsonb, after jsonb, result, prev_hash, hash (append-only) |
| *Phase 2–3* (added with those phases) | `schedule`, `action_plan`, `approval`, `action_execution`, `savings_baseline`, `savings_measurement` |

**Savings method** (Phase 2 and 3; data captured from Phase 1):
- The baseline is the resource's **amortized** effective hourly rate from the trailing 14 days of the customer's own cost data, frozen and hashed when the action happens.
- Realized savings = (baseline rate × hours avoided) − actual cost delta.
- Savings are zeroed when commitment coverage is detected.
- A month's figure is final only after the month-close re-export (about day 6).

## 5. Anomaly detection (deterministic, unit-tested)

- **Series:** daily amortized cost per (level, key), for subscription, RG, service, meter and resource.
- **Day-over-day:** compare D to the median of the trailing 14 days, using a robust z-score (MAD). A day is flagged only if **all three** hold: z ≥ 3.5, Δ ≥ $X absolute, and Δ ≥ Y%. X and Y are per-tenant thresholds.
- **Week-over-week:** the 7-day sum vs the previous 7-day sum, with the same three-part rule.
- **New-cost and stopped-cost rules:** handled separately, for series that start at or drop to zero.
- **Hierarchy:** detect top-down, then attribute Δ to children by contribution until 80% of Δ is explained. Report the start date as the first day the series left the baseline band.
- **Day-of-week:** handled with a same-weekday baseline when there are at least 4 weeks of history.

## 6. Phase 1 task list

Each task ends with tests passing in CI. Integration tests run only against your sandbox subscription, through an opt-in `pytest -m sandbox` with a tenant-ID allowlist in config. Anything else is refused.

1. **Repo bootstrap**: uv, ruff, mypy, pytest, pre-commit, CI workflow (lint and unit tests). Settings validate an `ALLOWED_TENANT_IDS` guard so code can't target a tenant outside the allowlist.
2. ~~**Platform Bicep**~~: moved out of Phase 1 (hosted mode only, see §0). Replaced by: **`docker compose`** with Postgres, API, worker and web.
3. ~~**Entra app registration Bicep**~~: moved out of Phase 1 (hosted mode only, see §0).
4. **Credential provider**: self-hosted uses `DefaultAzureCredential` (the operator's `az login`) or a service principal with a certificate. Every credential request passes the tenant allowlist. Verified by an integration test that lists sandbox subscriptions.
5. **DB schema and migrations**: tables in §4, RLS policies, app role without BYPASSRLS, `audit_event` grants (INSERT and SELECT only).
6. **Tenant-isolation test suite**: two seeded tenants, with cross-reads through repositories and API asserted empty or 404, cross-writes asserted rejected, and a test that RLS holds even with a missing WHERE clause.
7. **Customer onboarding kit**: `sub.bicep` and `mg.bicep` for read roles, `export.bicep` (FOCUS or fallback, depending on agreement type, plus storage account and container-scoped Blob Data Reader), and `onboard.sh` / `.ps1` wrappers with dry-run (`what-if`) by default.
8. **Onboarding validator**: checks each granted role is effective (one cheap call per API), agreement type, the view-charges policy, and export presence. Retries cost access for about an hour. Writes `scope_grant.verification`.
9. **HTTP and retry layer**: shared backoff honouring `Retry-After`, the QPU headers and the ARG quota headers. A per-tenant QPU token bucket. Unit tests with recorded responses.
10. **Inventory ingest**: ARG pagination into `resource_snapshot` (daily).
11. **Change ingest**: ARG `resourcechanges` (daily, 14-day overlap, deduplicated) plus Activity Log (write, deploy and scale events) into `resource_change`. UPNs are hashed or dropped at ingest.
12. **Cost ingest via Query API**: per subscription, daily granularity, AmortizedCost and ActualCost, grouped by ResourceId × MeterId with `nextLink` paging. Idempotent upsert per (date, scope), with a 3-day trailing re-pull.
13. **Cost ingest via export reader**: manifest-driven, CSV.gz or Parquet, FOCUS and legacy schema mappers into the same `cost_daily` rows. Previous month re-pulled through day 6.
14. **Advisor ingest** through ARG (`advisorresources`, Cost category, active only).
15. **Simulator**: generates a synthetic tenant (inventory, 90 days of costs with weekly seasonality, noise and injected spikes such as a VM SKU change, a scale-out, a new resource or a storage egress jump, with matching change events). Writes through the same repositories. `costsleuth sim seed --tenant demo`.
16. **Anomaly engine** (§5) with unit tests: known spikes are found, noise isn't flagged, weekday patterns are handled, new and stopped costs are handled, and driver attribution sums correctly.
17. **Evidence builder and pseudonymizer**, with unit tests that no real identifiers appear in the payload.
18. **Claude explainer**: structured output, validator, single retry, template fallback, cost log. The Anthropic key lives in Key Vault (or we use Anthropic workload identity federation if we confirm it accepts Entra MI tokens). Evals: a fixed set of simulated spikes graded for grounding (zero unsupported claims) and correct `inconclusive` handling.
19. **Read-only dashboard**: tenant overview (spend trend, top movers), anomaly list, anomaly detail (chart, drivers, change timeline, explanation with evidence links), Advisor list, onboarding status. Entra sign-in with roles from `app_user`.
20. **Audit and kill-switch skeleton**: audit writer with hash chain, a verify command, and the nightly WORM copy. The kill-switch flag and UI toggle land now, even though no actions exist yet. The guard module is scaffolded with tests.
21. **Sandbox end-to-end**: onboard the sandbox subscription, ingest, detect, explain, and view, then deploy to `prod` behind a required reviewer.

**Exit criteria for Phase 1 ("cost audit")**:
- The sandbox and the simulated tenant both produce a dashboard with grounded spike explanations.
- The isolation suite is green.
- Idle cost stays under $50 (we've designed for about $30).

## 7. Decisions needed before coding

1. **Database**: Postgres B1ms at about $15–20 a month (recommended), or the Azure SQL free offer at $0 now with a migration before Phase 2?
2. ~~**UI**~~: decided, Next.js (TypeScript).
3. **LLM model**: `claude-opus-5-5` (default) or a cheaper model such as Haiku 5.5 for explanations?
4. **MSP cost data**: do you accept that non-CSP Lighthouse partners also need our app consented in each client tenant for cost reads (§1 #3)?
5. **Sandbox agreement type**: run `az billing account list --query "[].agreementType"`. MOSP means no FOCUS, so we'd test the fallback path, and MCA tests FOCUS. Free-trial and sponsorship offers can limit Cost Management.
