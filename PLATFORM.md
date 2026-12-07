# GRI enterprise AI platform

The local GRI application supplies forecasting, member concierge, token analytics and shared operational controls on synthetic data. This document describes the enterprise target and maps it to the running service. [Local architecture](DESIGN.md#5-architecture)

## 1. Purpose and tenants

D1 forecasting, D2 concierge and D3 token health use shared service contracts and release controls. D2 and D3 are the representative tenant flows for the enterprise platform.
A shared platform reduces duplicated work and inconsistent controls across teams.
The central platform team owns identity, networking, the LLM gateway, release policy and telemetry.
Product teams own their data contracts, evaluations and on-call response.

## 2. Architecture and flows

The enterprise target traces a D2 question and a D3 batch through six platform areas. D1 uses the same release boundary for its forecast bundle.

```mermaid
flowchart LR
  subgraph DATA["1 Data and ingestion"]
    SRC["Policy documents, inventory and ledger events"]
    ING["Validate and deduplicate"]
    LAKE["Governed regional tables and features"]
    INDEX["Approved policy search index"]
    SRC -->|"1 ingest"| ING
    ING --> LAKE
    ING --> INDEX
  end
  subgraph BUILD["2 Build, evaluation and release"]
    CI["Versioned code, data, model, prompt, index and tools"]
    GATE["Evaluation and release gate"]
    CI -->|"2 evaluate"| GATE
  end
  subgraph SERVE["3 Serving and orchestration"]
    API["API gateway and regional application"]
    D2["D2 concierge"]
    TOOLS["Tool registry with allowlists"]
    LLM["LLM gateway and model"]
    D3["D3 batch scoring and dashboard"]
    D1["D1 accepted forecast bundle"]
    HUMAN["Support agent or fraud analyst"]
    API -->|"3 question"| D2
    API -->|"forecast read"| D1
    D2 --> TOOLS
    D2 --> LLM
    D2 --> HUMAN
    D3 -->|"4 alerts for review"| HUMAN
  end
  subgraph OBS["4 Observability and improvement"]
    TRACE["Traces, quality, drift and spend"]
    REVIEW["Investigate and evaluate changes"]
    TRACE -->|"5 improve"| REVIEW
  end
  subgraph GOV["5 Governance and security"]
    CONTROL["Identity, access, privacy and approvals"]
  end
  subgraph RES["6 Resilience and FinOps"]
    OPERATE["Failover, budgets and usage allocation"]
  end
  INDEX --> D2
  LAKE --> TOOLS
  LAKE --> D3
  GATE -->|"2 approved release"| API
  GATE --> D3
  GATE --> D1
  D2 --> TRACE
  D3 --> TRACE
  REVIEW --> CI
  CONTROL -.->|"6 enforce"| API
  CONTROL -.-> TOOLS
  CONTROL -.-> LLM
  CONTROL -.-> LAKE
  OPERATE -.->|"7 protect and meter"| API
  OPERATE -.-> LLM
  OPERATE -.-> D3
```

1. **Ingest:** validate and deduplicate policy, inventory and ledger data into governed tables.
   Publish approved policy versions to search and reusable fraud features for batch scoring.
2. **Release:** pin code, data, model, prompt, index and tool versions; evaluate before promotion.
   A failed gate stops the candidate; approved versions are deployed together.
3. **D2 request:** the gateway authenticates the member; the concierge uses scoped tools and current policy evidence.
   It checks citations and returns an answer, abstention or handoff; pure lookups use templates.
4. **D3 batch:** score ledger features and compute financial measures with code.
   The dashboard shows ranked alerts with evidence; an analyst reviews each alert.
5. **Improve:** connect request and batch telemetry to quality and cost measures.
   Investigate regressions, then evaluate any proposed change before release.
6. **Govern:** identity, least privilege, privacy, tool validation and approvals apply across the flow.
   Documents are untrusted data; no model output directly authorizes a write.
7. **Operate:** failover and budgets apply across serving and batch work.
   Track usage by tenant so the central team can allocate costs and investigate spikes.

[Azure landing zone](https://learn.microsoft.com/en-us/azure/architecture/ai-ml/architecture/baseline-microsoft-foundry-landing-zone) ·
[Databricks lakehouse](https://learn.microsoft.com/en-us/azure/databricks/lakehouse/medallion/) ·
[Azure API Management AI gateway](https://learn.microsoft.com/en-us/azure/api-management/genai-gateway-capabilities)

## 3. Local platform and enterprise target

The local components serve the submission. The cloud columns describe candidate managed services for an enterprise deployment.

| Local component and reason | Azure target and reason | AWS equivalent and reason | Google Cloud equivalent and reason |
|---|---|---|---|
| FastAPI: typed HTTP contracts with little setup. | AKS: run regional APIs and orchestration in managed Kubernetes. | Amazon EKS: run the same containerized APIs on managed Kubernetes. | Google Kubernetes Engine: run the same containerized APIs on managed Kubernetes. |
| SQLite + FTS5: one file supplies SQL and BM25 search for the demo. | Azure Database for PostgreSQL and Azure AI Search: managed relational data and hybrid search support scaling. | Amazon RDS for PostgreSQL and Amazon OpenSearch Service: managed relational data and search. | Cloud SQL for PostgreSQL and Vertex AI Vector Search: managed relational data and vector retrieval; retain a keyword search path for hybrid search. |
| `llm_client.py` with labelled mock: one model boundary and an offline fallback. | Azure API Management and Azure OpenAI in Microsoft Foundry: central quotas, metering and managed inference. | Amazon Bedrock and Amazon API Gateway: managed inference behind a common API boundary. | Gemini Enterprise Agent Platform and Apigee: managed inference with centralized API policy. |
| `Tracer` and `/metrics`: local per-request timing and process metrics without another service. | OpenTelemetry and Azure Monitor: correlate service spans and retain centralized telemetry. | OpenTelemetry and Amazon CloudWatch: correlate traces and centralize operational metrics. | OpenTelemetry and Cloud Monitoring: correlate traces and centralize operational metrics. |
| pytest evaluation gate: repeatable offline checks against frozen cases and thresholds. | Azure Databricks MLflow: track evaluations, traces and versioned model or prompt candidates. | Amazon SageMaker AI: track and evaluate model candidates in managed ML workflows. | Gemini Enterprise Agent Platform: evaluate and manage ML and GenAI candidates. |
| GitHub Actions: run tests and the gate on each proposed change. | GitHub Actions with Azure deployment controls: promote approved artifacts through environments. | GitHub Actions with AWS deployment controls: reuse the workflow to promote approved artifacts. | GitHub Actions with Google Cloud deployment controls: reuse the workflow to promote approved artifacts. |
| Same-origin web UI and Streamlit fallback: browse the API through role-based views. | Azure-hosted web frontend and the same API: support a customer-facing interface separately. | AWS-hosted web frontend and the same API: support a customer-facing interface separately. | Google Cloud-hosted web frontend and the same API: support a customer-facing interface separately. |

[Azure Search](https://learn.microsoft.com/en-us/azure/search/vector-search-overview) ·
[Databricks evaluation and tracing](https://learn.microsoft.com/en-us/azure/databricks/agents/concepts/) ·
[AWS AI reference](https://docs.aws.amazon.com/prescriptive-guidance/latest/security-reference-architecture-generative-ai/model-inference.html) ·
[Google Cloud Agent Platform](https://docs.cloud.google.com/gemini-enterprise-agent-platform/overview)

## 4. Release gate

The local release gate runs `make gate` against frozen synthetic cases and configured thresholds. A breached assertion returns a failing exit status. The evaluation workflow runs those checks on main-branch pushes and pull requests. The separate D1 workflow trains a bundle and validates the serialized artifacts. [Testing guide](docs/TESTING.md#continuous-integration)

The regression command injects the superseded 30-day refund rule. The safety assertion on `superseded_rule_served` fails. Held-out fraud variants remain a report-only metric. [Regression demonstration](docs/TESTING.md#regression-demo)

For the enterprise target, test in isolated development and test environments before production.
Shadow traffic has side effects disabled; then send a small cohort to the canary and compare quality, errors and latency.
On regression, roll back to the previous pinned code, prompt, index and model together; preserve data and tool version references as well.
[Safe rollout](https://learn.microsoft.com/en-us/azure/machine-learning/how-to-safely-rollout-online-endpoints) ·
[Prompt versions](https://learn.microsoft.com/en-us/azure/databricks/mlflow3/genai/prompt-version-mgmt/prompt-registry/)

## 5. Observability and improvement

Every D2 request carries a trace with the request ID, stage latencies, LLM calls, input and output tokens, model and estimated cost.
The local trace records label, SQL, search, LLM and verification timings; mock token counts are labelled estimates.
The local `/metrics` aggregate is process-local and resets on restart; central traces are an enterprise target.
Use access-controlled telemetry and omit raw prompts and personal data from central logs.

| Tenant | Signals | Investigation or action |
|---|---|---|
| D2 | Citation accuracy, abstention and handoff rates, p95 latency, spend, tool denials. | Investigate failed citations, sustained rises in handoffs or latency, or unexpected spend; review retrieval, prompts and dependency health. |
| D3 | Alerts per day against analyst capacity, precision on reviewed alerts, transaction-mix drift and batch runtime. | Investigate sustained drift, falling reviewed precision or an overloaded queue; review affected segments and rule thresholds. |

Compare D3 confirmed outcomes across markets where enough reviewed cases exist.
Only consider retraining a candidate when confirmed labels and sustained degradation justify it; run the release gate again before promotion.
The local fraud gate measures coverage against labelled synthetic fixtures.
[Model monitoring](https://learn.microsoft.com/en-us/azure/machine-learning/concept-model-monitoring) ·
[OpenTelemetry GenAI conventions](https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/gen-ai-spans.md)

## 6. Governance and security

**NIST AI RMF:** Govern assigns owners and policies; Map records context and affected users; Measure checks risks and evaluation results; Manage assigns responses and monitors their effect.
Apply these functions throughout both tenants' lifecycles, including changes to data and intended use. [NIST AI RMF](https://www.nist.gov/itl/ai-risk-management-framework)

**ISO/IEC 42001:** use an AI management system to establish responsibilities, risk treatment, records and continual improvement.
The target uses the standard as guidance for operating controls and review records. [ISO/IEC 42001](https://www.iso.org/standard/42001)

| System card | D2 Concierge | D3 Token Health and Fraud |
|---|---|---|
| Intended use | Answer member questions using current policy and authorized lookups. | Show ledger measures and rank explainable alerts for review. |
| Owner | D2 product team; a named accountable owner must be assigned. | D3 product team; a named accountable owner must be assigned. |
| Limits | Read-only; uncertain evidence or invalid citations lead to abstention or handoff. | Synthetic fixture coverage and analyst review. |
| Evaluation | Retrieval, citation, status, isolation and injection cases. | Ledger invariants and precision and recall on synthetic cases, including held-out variants. |
| Human oversight | Hand off to a support agent when needed or for write requests. | An analyst reviews alerts; never automatically block an account. |

For D2 EU users, provide an AI notice at first interaction under Article 50; confirm the applicable legal requirements with counsel.
Internal loyalty-fraud triage alone appears outside Annex III on the stated purpose, but GRI's classification is unverified.
Reassess classification whenever the purpose materially changes. [EU AI Act](https://eur-lex.europa.eu/eli/reg/2024/1689) ·
[Commission overview](https://digital-strategy.ec.europa.eu/en/policies/regulatory-framework-ai)

The web portal provides views for members, support agents, fraud analysts and platform operators. The local concierge uses the selected member ID to scope synthetic wallet lookups. In production, Microsoft Entra ID authenticates users, server-side RBAC authorizes routes and tools, and managed identities authenticate workloads.
Grant least privilege to data, services and tools; isolate networks and use a managed secrets store.
Redact personal data before inference: names and email addresses must never reach the LLM.
Treat documents and user text as data, verify every returned quote against the retrieved chunk, and test an injection canary.
The enterprise tool registry applies server-side allowlists, RBAC and argument validation. Write requests go through human approval. The local concierge hands write requests to support.
[Identity and landing zone](https://learn.microsoft.com/en-us/azure/architecture/ai-ml/architecture/baseline-microsoft-foundry-landing-zone) ·
[PII redaction](https://learn.microsoft.com/en-us/azure/ai-services/language-service/personally-identifiable-information/overview) ·
[Prompt Shields](https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/content-filter-prompt-shields)

## 7. Resilience and FinOps

Start with an active-passive regional design inside approved geographic boundaries; exercise failover and restore tests.
Set recovery-time and recovery-point targets with service owners and measure them in restore exercises.
Active-active can reduce failover delay but adds replication, capacity and operational costs.
Keep policy indexes, backups and logs in approved locations. [Regional design](https://learn.microsoft.com/en-us/azure/well-architected/design-guides/regions-availability-zones)

On an LLM outage, the concierge abstains and offers an agent, or uses explicitly labelled mock output for the demo.
The token dashboard remains available when its own data and services are healthy because its MVP analytics need no LLM.
Track unit cost per answer as input tokens multiplied by configured input price plus output tokens multiplied by configured output price.
Use provider token counts and configured prices; when prices are unavailable, leave estimated cost unknown.

Reduce calls with templates for pure lookups and rules-first labelling.
Limit top-k evidence and prompt size; cache only approved policy-only answers with question, index and prompt versions in the key.
Route eligible simple tasks to a cheaper model and enforce tenant budgets.
Consider provisioned throughput only for sustained load; variable demand can use consumption pricing.
Meter use by tenant for showback and agree any chargeback policy with product teams.
[Deployment types](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/deployment-types) ·
[FinOps allocation](https://www.finops.org/framework/capabilities/allocation/)

## 8. Scaling path

Use queueing, p95 latency, write contention, index size, batch runtime and memory to compare the planning scenarios below. [Measured load and scale](docs/SCALE.md)

| Area | Around 10x: likely next step | Around 100x: further step | Cost of change vs continuing |
|---|---|---|---|
| API | Add stateless workers behind a gateway; move session state out of the process if needed. | Scale workers horizontally by load and region. | Low initial change; otherwise queues and timeouts grow. |
| Database | Move SQLite to managed Postgres when multiple instances or concurrent writes require it; scale vertically first. | Add read replicas for lookups, then partition the ledger by month when needed. | Medium migration and search replacement; otherwise locks and a single point of failure remain. |
| Retrieval | Retain BM25 while quality and index size are adequate; test hybrid against frozen cases. | Move to managed hybrid search when index size, multilingual needs or per-instance drift justify it. | Medium integration and service spend; otherwise stale copies or slow scans grow. |
| Analytics | Move on-demand pandas work to scheduled batch jobs when runtime affects the API. | Use a warehouse or lakehouse for large batches; add streaming only if detection needs it. | Medium to high data-pipeline work; otherwise memory pressure and delayed alerts grow. |
| LLM | Add gateway quotas, caching and model routing when throttling or spend warrants them. | Add capacity and consider provisioned throughput for sustained demand. | Medium gateway and operational cost; otherwise rate limits and token spend constrain service. |

Re-run the release gate and load profile after each capacity change.
