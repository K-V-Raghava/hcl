<img src="assets/icon.svg" width="64" height="64" alt="">

# GRI Resort Intelligence (HCLTech hackathon)
A grounded vacation concierge (D2), Resort Token health and fraud analytics (D3) and the platform
design that runs them (D4) for Global Resorts International, a fictional company. All data is synthetic.

Design: [DESIGN.md](DESIGN.md) · Research: [RESEARCH.md](RESEARCH.md) · Functions: [FUNCTIONS.md](FUNCTIONS.md) · Rules: [AGENTS.md](AGENTS.md)

## Run it
```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env                                  # MOCK_LLM=true works with no key
.venv/bin/python -m app.data.generate                 # build data/gri.db (synthetic)
.venv/bin/python -m app.retrieval.ingest              # index the policy docs
.venv/bin/uvicorn app.main:app --port 8000            # API, docs at http://localhost:8000/docs
.venv/bin/streamlit run frontend/app.py               # UI at http://localhost:8501
```
Or with Docker: `make up` (API on 8000, UI on 8501; `make up API_PORT=8001` if 8000 is busy), then `make smoke`.
`make help` lists every command. For startup checks, troubleshooting and rollback, see [docs/RUNBOOK.md](docs/RUNBOOK.md).

## Test it
```bash
.venv/bin/pytest                 # unit tests, offline, MOCK_LLM=true
.venv/bin/pytest evaluation/     # release gate: retrieval, grounding, fraud and policy-version checks
GATE_REGRESSION=old_refund_rule .venv/bin/pytest evaluation/   # demo: serving the superseded 30-day rule fails the gate
```
The gate writes its numbers to `evaluation/report.json`.

With `MOCK_LLM=true`, answers that used the LLM are labelled `mock: true`; they are never presented as real AI output.
