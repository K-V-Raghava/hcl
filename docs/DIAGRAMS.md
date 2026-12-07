# Feature diagrams
End-to-end flow for each feature. The same diagrams are in [GRI_Diagrams.pdf](GRI_Diagrams.pdf) and as images in [diagrams/](diagrams/). All data is synthetic.

## 1. System overview
One FastAPI service, three domains, one model wrapper, release gates in CI.

```mermaid
flowchart TB
  subgraph R1["Clients"]
    direction LR
    M["Member"]:::user --> UI["Web portal /ui<br/>vanilla JS · dark mode · FAQ<br/>Lighthouse 100/100/100"]:::ui
    E["Employee<br/>support · fraud analyst · platform"]:::user --> UI
  end
  subgraph R2["API layer · FastAPI · app/main.py"]
    direction LR
    API["Pydantic validation · member ID check<br/>threadpool workers · read-only SQLite per worker<br/>gzip · per-request trace"]:::api --> OBS["/metrics<br/>p50 · p95 · code vs model time<br/>tokens · cache hits"]:::mod
  end
  subgraph R3["Domains"]
    direction LR
    D2["D2 Concierge · app/agent<br/>rules router · SQL tools<br/>BM25 retrieval · quote verification"]:::mod
    D3["D3 Tokens · app/tokens<br/>KPIs · breakage · segments<br/>fraud rules · incentives"]:::mod
    D1["D1 Forecast · app/forecast<br/>LightGBM bundle · dynamic pricing<br/>overbooking buffers"]:::mod
    D2 ~~~ D3 ~~~ D1
  end
  subgraph R4["Data and models"]
    direction LR
    DB[("SQLite gri.db · read-only<br/>members · ledger · resorts<br/>availability · policy chunks + FTS5")]:::data
    B[("Forecast bundle<br/>artifacts/forecast<br/>LightGBM models")]:::data
    LLM["llm_client.py → hosted model<br/>strict JSON · temperature 0<br/>timeout + retry · PII masked · mock mode"]:::ext
    DB ~~~ B ~~~ LLM
  end
  subgraph R5["Release controls"]
    direction LR
    CI["GitHub Actions<br/>270 tests · release gate<br/>perf budgets · D1 forecast gate"]:::ci
  end
  R1 -->|"HTTPS JSON"| R2
  R2 --> R3
  R3 --> R4
  R5 -.->|"gates every commit"| R2
classDef user fill:#F7F3EC,stroke:#76582C,color:#142E30
classDef ui fill:#E8F1F2,stroke:#1B4F6B,color:#142E30
classDef api fill:#1B4F6B,stroke:#0B1B2B,color:#FFFFFF
classDef mod fill:#DCEBEE,stroke:#1B4F6B,color:#142E30
classDef data fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef ext fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ci fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef sql fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef llm fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ok fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef stop fill:#FBEAEA,stroke:#B03A3A,color:#5A1313
classDef note fill:#FFFFFF,stroke:#76582C,stroke-dasharray:4 3,color:#142E30
```

## 2. Concierge: retrieval and query (D2)
Rules route first; SQL answers lookups with 0 model calls; policy answers must quote retrieved text word for word.

```mermaid
flowchart TB
  subgraph A["1 · Request and routing · plain code"]
    direction LR
    Q["Question +<br/>X-Demo-Member"]:::user --> V["Validate<br/>Pydantic 1–1,000 chars<br/>member ID M-NNNN"] --> R{"Rules router<br/>regex"}
    R -->|"other member's ID"| X1["Refuse before<br/>any lookup"]:::stop
    R -->|"cancel · book · transfer"| X2["Hand off to a<br/>human agent"]:::stop
    R -->|"no rule matched"| LBL["Model may label only:<br/>policy · handoff · out-of-scope"]:::llm
  end
  subgraph B["2a · Lookups: balance · availability · upgrade · SQL, 0 model calls"]
    direction LR
    L["SQL tools<br/>read-only · parameterised"]:::sql --> T["Template answer<br/>from SQL facts"] --> A1["Answered + trace"]:::ok
  end
  subgraph C["2b · Policy questions · retrieval + model + verification"]
    direction LR
    CC{"Verified-answer cache<br/>question · AS_OF · docs<br/>prompt · model"} -->|"hit"| A2["Answered<br/>0 model calls"]:::ok
    CC -->|"miss"| S["BM25 · SQLite FTS5<br/>in force on AS_OF<br/>policy > guide > FAQ<br/>top 5"]:::sql --> MK["Mask PII<br/>names · emails<br/>phones · cards"] --> D["LLM draft<br/>strict JSON<br/>answer + quotes"]:::llm --> VER{"Every quote word for<br/>word in a retrieved<br/>section? numbers verified?"}
    VER -->|"yes"| A3["Answered<br/>citation · version · trace"]:::ok
    VER -->|"no"| AB["Abstain → human agent<br/>never guess"]:::stop
  end
  subgraph I["Offline ingestion"]
    direction LR
    DOCS["10 policy docs · Markdown + front matter<br/>version · effective dates · authority"]:::data --> CHK["Chunk by ## section<br/>id = doc-version#slug"] --> IDX[("chunks + FTS5 index")]:::data
  end
  A -->|"lookup intent"| B
  A -->|"policy intent"| C
  I -.->|"searched by"| C
classDef user fill:#F7F3EC,stroke:#76582C,color:#142E30
classDef ui fill:#E8F1F2,stroke:#1B4F6B,color:#142E30
classDef api fill:#1B4F6B,stroke:#0B1B2B,color:#FFFFFF
classDef mod fill:#DCEBEE,stroke:#1B4F6B,color:#142E30
classDef data fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef ext fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ci fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef sql fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef llm fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ok fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef stop fill:#FBEAEA,stroke:#B03A3A,color:#5A1313
classDef note fill:#FFFFFF,stroke:#76582C,stroke-dasharray:4 3,color:#142E30
```

## 3. Token health (D3)
Ledger-only measures, computed once per snapshot date and cached; every metric has a definition in the UI.

```mermaid
flowchart LR
  LED[("Token ledger · token_tx<br/>signed amounts · ts before AS_OF")]:::data --> K["KPIs<br/>Float = Σ amount → 2,715,500 RT<br/>Exposure = float × $0.01 → $27,155<br/>Redemption rate 54.1% · Earn/burn 0.14×<br/>Top-10 concentration 1.6%"]:::mod
  LED --> F["Redemption forecast<br/>seasonal naive: same month last year<br/>WAPE 8.1% vs 14% trailing mean"]:::mod
  LED --> BR["Breakage<br/>FIFO balances by issue month ×<br/>expiry rate of last 6 closed cohorts<br/>1,487,275 RT · backtest WAPE 0.25 vs 0.56"]:::mod
  LED --> SEG["Segments · rules in order<br/>Dormant 365+ days · Drifting 180–365<br/>Hoarders: top-25% balance, no redemption 180 d<br/>Active: everyone else"]:::mod
  LED --> H["Health<br/>transaction-mix PSI vs 3-month baseline<br/>0.008, alert above 0.20<br/>alerts per day vs analyst capacity"]:::mod
  K --> CACHE
  F --> CACHE
  BR --> CACHE
  SEG --> CACHE
  H --> CACHE["Worker thread · cached per AS_OF<br/>warmed at startup"]:::api
  CACHE --> API["/tokens/kpis · forecast · breakage<br/>segments · health · summary"]:::api
  API --> UI["Token health view<br/>(i) definition on every metric"]:::ui
classDef user fill:#F7F3EC,stroke:#76582C,color:#142E30
classDef ui fill:#E8F1F2,stroke:#1B4F6B,color:#142E30
classDef api fill:#1B4F6B,stroke:#0B1B2B,color:#FFFFFF
classDef mod fill:#DCEBEE,stroke:#1B4F6B,color:#142E30
classDef data fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef ext fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ci fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef sql fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef llm fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ok fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef stop fill:#FBEAEA,stroke:#B03A3A,color:#5A1313
classDef note fill:#FFFFFF,stroke:#76582C,stroke-dasharray:4 3,color:#142E30
```

## 4. Fraud detection (D3)
Explainable rules raise alerts; an unsupervised model looks for unknown patterns; an analyst decides.

```mermaid
flowchart LR
  LED[("Ledger · devices · transfers<br/>only data visible that night")]:::data --> SCAN["Nightly scan per member-day<br/>no look-ahead"]
  SCAN --> P1["VELOCITY_BURST · w 0.7<br/>≥5 spends ≥1,000 RT in 1 hour"]:::mod
  SCAN --> P2["NEW_DEVICE_FAST_BURN · w 0.8<br/>new device spends ≥70% of balance in 24 h"]:::mod
  SCAN --> P3["DORMANT_REACTIVATION · w 0.6<br/>180+ quiet days, ≥60% of balance in 48 h"]:::mod
  SCAN --> P4["PURCHASE_REFUND_CYCLE · w 0.6<br/>≥3 purchase→refund loops in 14 days"]:::mod
  SCAN --> P5["TRANSFER_RING · w 0.9<br/>closed loop of 3–5 members in 7 days"]:::mod
  P1 --> SC
  P2 --> SC
  P3 --> SC
  P4 --> SC
  P5 --> SC["Score = 1 − Π(1 − w)"]
  SC --> RK["Rank by score · RT at risk · member"]
  RK --> QU["Daily queue capped at analyst capacity: 10<br/>with evidence transaction IDs"]:::api
  QU --> AN["Analyst review<br/>nothing blocked automatically"]:::ok
  LED --> IF["IsolationForest on member-day features<br/>report-only · surfaces unseen patterns"]:::llm
  IF --> AN
  TRUTH[("fraud_truth · planted cases<br/>evaluation only, never a feature")]:::data -.-> MET["Precision@10: 100%<br/>Tuned recall: 51/51"]:::note
  QU -.-> MET
classDef user fill:#F7F3EC,stroke:#76582C,color:#142E30
classDef ui fill:#E8F1F2,stroke:#1B4F6B,color:#142E30
classDef api fill:#1B4F6B,stroke:#0B1B2B,color:#FFFFFF
classDef mod fill:#DCEBEE,stroke:#1B4F6B,color:#142E30
classDef data fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef ext fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ci fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef sql fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef llm fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ok fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef stop fill:#FBEAEA,stroke:#B03A3A,color:#5A1313
classDef note fill:#FFFFFF,stroke:#76582C,stroke-dasharray:4 3,color:#142E30
```

## 5. Personalized token incentives (D3)
Spend a fixed token budget where it keeps the most members, and never on flagged accounts.

```mermaid
flowchart TB
  subgraph S1["1 · Score every member · ledger only"]
    direction LR
    LED[("Ledger · bookings<br/>members")]:::data --> FE["Features at date T<br/>recency · stays & redemptions 12 m<br/>purchases · balance · tokens expiring<br/>in 90 days · tier · segment"] --> CH["Churn risk<br/>explainable logistic<br/>AUC 0.857 · top-10% precision 77%"]:::mod --> VAL["Value per RT =<br/>churn × segment uplift<br/>× member value ÷ $0.01"]:::mod
  end
  subgraph S2["2 · Guard and allocate"]
    direction LR
    G{"Fraud guard: alert in<br/>90 days or top-1%<br/>anomaly?"} -->|"yes"| NO["No offer"]:::stop
    G -->|"no"| GR["Greedy fill of the monthly budget<br/>1% of float = 27,155 RT<br/>100–1,000 RT per member"]:::api
    GR --> O1["Bonus tokens<br/>regulars · drifting win-back"]:::ok
    GR --> O2["Use-before-expiry nudge<br/>hoarders · no new liability"]:::ok
    GR --> O3["Token-sale bundle<br/>buy X RT, get ≤15% bonus"]:::ok
  end
  subgraph S3["3 · Approve, serve and prove"]
    direction LR
    RV{"Grant over<br/>750 RT?"} -->|"yes"| AP["Analyst approval"] --> OUT["/tokens/incentives"]:::api
    RV -->|"no"| OUT
    SIM["Simulation · 32 seeds · same budget<br/>retention 84.47% → 84.92%<br/>2.3× the extra members of a blanket bonus<br/>ROI 77% vs 40% · 0 RT to flagged members"]:::note
  end
  S1 --> S2 --> S3
classDef user fill:#F7F3EC,stroke:#76582C,color:#142E30
classDef ui fill:#E8F1F2,stroke:#1B4F6B,color:#142E30
classDef api fill:#1B4F6B,stroke:#0B1B2B,color:#FFFFFF
classDef mod fill:#DCEBEE,stroke:#1B4F6B,color:#142E30
classDef data fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef ext fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ci fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef sql fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef llm fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ok fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef stop fill:#FBEAEA,stroke:#B03A3A,color:#5A1313
classDef note fill:#FFFFFF,stroke:#76582C,stroke-dasharray:4 3,color:#142E30
```

## 6. Occupancy and revenue forecasting (D1)
Batch training publishes a gated, versioned bundle; the API only reads it.

```mermaid
flowchart TB
  subgraph S1["1 · Data and features"]
    direction LR
    CAT[("D2 resort catalog<br/>read-only")]:::data --> GEN["Synthetic booking simulator<br/>1.33M bookings<br/>cash · owner · token · exchange<br/>cancellations · closures"] --> CL["Clean + data-quality report<br/>impossible dates removed<br/>missing prices → known tariff"] --> FE["Features as of each origin<br/>on-the-books by lead time<br/>day of week · season · holidays<br/>last-year occupancy · pickup<br/>closures only once announced"]
  end
  subgraph S2["2 · Model selection without look-ahead"]
    direction LR
    CA["Candidates<br/>seasonal naive · pickup · SARIMAX<br/>LightGBM full · no-OTB · residual<br/>ensemble"]:::mod --> BT["Rolling-origin backtest<br/>select on Aug 2025–Jan 2026<br/>score on Apr–Sep 2026"] --> CH["Champion: LightGBM residual<br/>WAPE 4.05% vs 14.2% naive<br/>2.6% · 4.1% · 5.4% by horizon"]:::ok --> INT["p10 · p50 · p90<br/>from residual quantiles"]
  end
  subgraph S3["3 · Gate, publish, serve"]
    direction LR
    GT{"Release gate<br/>≥15% better than naive<br/>coverage · bias · grid"} -->|"pass"| PUB["Atomic publish<br/>runs/version<br/>+ current.json"]:::data --> API["/forecast/*<br/>health · resorts · occupancy<br/>recommendations · backtest"]:::api --> UI["Forecast view<br/>weekly actions: pricing<br/>inventory · staffing · risk"]:::ui
    GT -->|"fail"| KEEP["Keep current bundle"]:::stop
    CI["CI forecast.yml<br/>fast run 7.8 s · 31 tests"]:::ci -.-> GT
  end
  S1 --> S2 --> S3
classDef user fill:#F7F3EC,stroke:#76582C,color:#142E30
classDef ui fill:#E8F1F2,stroke:#1B4F6B,color:#142E30
classDef api fill:#1B4F6B,stroke:#0B1B2B,color:#FFFFFF
classDef mod fill:#DCEBEE,stroke:#1B4F6B,color:#142E30
classDef data fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef ext fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ci fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef sql fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef llm fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ok fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef stop fill:#FBEAEA,stroke:#B03A3A,color:#5A1313
classDef note fill:#FFFFFF,stroke:#76582C,stroke-dasharray:4 3,color:#142E30
```

## 7. Dynamic pricing, retention and overbooking (D1)
Forecast-driven nightly prices with guardrails, a retention model by booking outcome, and a risk-bounded buffer.

```mermaid
flowchart TB
  subgraph S1["1 · Set the nightly price"]
    direction LR
    FC["Forecast per resort-day<br/>occupancy p10 · p50 · p90<br/>pace vs last year"]:::mod --> PR["Price = base × clip(1 + a·(p50 − 0.82)<br/>+ b·pace − c·(p90 − p10), 0.80, 1.35)<br/>max 10% change per day<br/>tuned on Sep–Nov only"]:::api --> DEM["Demand response<br/>cash elasticity −1.2<br/>owner · token · exchange<br/>price-insensitive"]
  end
  subgraph S2["2 · Allocate rooms with an overbooking buffer"]
    direction LR
    HIST["Cancellation + no-show<br/>history by lead time"]:::data --> BUF["Buffer k per resort<br/>largest k with<br/>P(arrivals > capacity) ≤ 2%"]:::mod --> CAP{"Capacity + k"}
    CAP --> BK["Booked"]:::ok
    CAP --> DN["Denied · sold out"]:::stop
    CAP --> PO["Priced out"]:::stop
  end
  subgraph S3["3 · Retention and results"]
    direction LR
    RET["Retention by outcome<br/>booked > priced out<br/>> denied > walked"] --> OUT["/forecast/pricing<br/>3,600 nightly prices<br/>per-resort buffers"]:::api
    RES["Holdout Dec–Feb · 40 resorts · 5 seeds<br/>booking rate 67.7% → 70.6% · revenue +1.8%<br/>denied −4.7% · +4,209 customers retained<br/>buffer 3–27 rooms: +$2.05m net · walk risk ≤ 1.96%"]:::note
  end
  S1 --> S2 --> S3
classDef user fill:#F7F3EC,stroke:#76582C,color:#142E30
classDef ui fill:#E8F1F2,stroke:#1B4F6B,color:#142E30
classDef api fill:#1B4F6B,stroke:#0B1B2B,color:#FFFFFF
classDef mod fill:#DCEBEE,stroke:#1B4F6B,color:#142E30
classDef data fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef ext fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ci fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef sql fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef llm fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ok fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef stop fill:#FBEAEA,stroke:#B03A3A,color:#5A1313
classDef note fill:#FFFFFF,stroke:#76582C,stroke-dasharray:4 3,color:#142E30
```

## 8. Testing, release gates and load testing (D4)
Every commit runs the tests and gates; capacity is proven with SLO-driven load ramps.

```mermaid
flowchart TB
  subgraph S1["1 · Every commit · GitHub Actions"]
    direction LR
    DEV["Commit / PR"] --> UT["270 offline tests<br/>MOCK_LLM=true<br/>DBs in tmp_path"] --> RG["Release gate · 20 frozen cases<br/>Recall@5 · MRR · citation match<br/>status · type · facts · 0 leaks"] --> PB["Performance budgets<br/>prompt ≤ 2,000 tokens<br/>p95 · cold batch · 0 HTTP errors"]
    DEV --> D1G["D1 forecast gate<br/>fast training · 31 tests<br/>artifact gate"]:::ci
  end
  subgraph S2["2 · Decision"]
    direction LR
    OK{"All green?"} -->|"yes"| SHIP["Merge · release"]:::ok
    OK -->|"no"| BLOCK["Blocked<br/>e.g. old 30-day refund rule → red"]:::stop
  end
  subgraph S3["3 · Capacity and frontend evidence"]
    direction LR
    LOAD["SLO load ramp · concurrency 1 → 512<br/>0 errors · code p95 ≤ 5 ms · p95 ≤ 100 ms"]:::note --> MOCK["Mock: 1,178.6 RPS with 4 workers<br/>SLO held to 16 concurrent"]:::ok
    LOAD --> LIVE["Live model: 1,060 requests<br/>0 errors up to 64 users · 9.62 RPS"]:::ok
    LH["Lighthouse 100/100/100<br/>≤ 10 requests · 0 external"]:::ok
  end
  S1 --> S2
  S2 ~~~ S3
classDef user fill:#F7F3EC,stroke:#76582C,color:#142E30
classDef ui fill:#E8F1F2,stroke:#1B4F6B,color:#142E30
classDef api fill:#1B4F6B,stroke:#0B1B2B,color:#FFFFFF
classDef mod fill:#DCEBEE,stroke:#1B4F6B,color:#142E30
classDef data fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef ext fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ci fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef sql fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef llm fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ok fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef stop fill:#FBEAEA,stroke:#B03A3A,color:#5A1313
classDef note fill:#FFFFFF,stroke:#76582C,stroke-dasharray:4 3,color:#142E30
```

## 9. Production target on Azure (D4)
The same design on managed services: identity, gateway, autoscaling, governed data and monitoring.

```mermaid
flowchart LR
  US["Members and staff"]:::user --> EN["Entra ID SSO<br/>roles: member · support · fraud analyst · platform"]:::api
  EN --> APIM["Azure API Management · AI gateway<br/>auth · rate limits · token quotas per team"]:::api
  APIM --> AKS["AKS · APIs and agents<br/>autoscale on p95 and in-flight requests"]:::mod
  AKS --> AOAI["Azure OpenAI / AI Foundry<br/>Prompt Shields"]:::ext
  AKS --> SRCH["Azure AI Search · hybrid retrieval"]:::data
  AKS --> PG[("PostgreSQL · Redis shared cache")]:::data
  DBX["Databricks lakehouse<br/>Delta tables · Unity Catalog"]:::data --> MLF["MLflow registry<br/>champion / challenger + release gate"]:::ci
  MLF --> AKS
  AKS --> MON["Azure Monitor · App Insights<br/>code vs model latency · cost per team<br/>quality · drift (PSI)"]:::ci
  KV["Key Vault · managed identities<br/>private endpoints"]:::stop -.-> AKS
classDef user fill:#F7F3EC,stroke:#76582C,color:#142E30
classDef ui fill:#E8F1F2,stroke:#1B4F6B,color:#142E30
classDef api fill:#1B4F6B,stroke:#0B1B2B,color:#FFFFFF
classDef mod fill:#DCEBEE,stroke:#1B4F6B,color:#142E30
classDef data fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef ext fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ci fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef sql fill:#FFF8E8,stroke:#C9A96E,color:#142E30
classDef llm fill:#EEE8F5,stroke:#5B4A8A,color:#1E1636
classDef ok fill:#E9F5EC,stroke:#2F7D4A,color:#123B20
classDef stop fill:#FBEAEA,stroke:#B03A3A,color:#5A1313
classDef note fill:#FFFFFF,stroke:#76582C,stroke-dasharray:4 3,color:#142E30
```
