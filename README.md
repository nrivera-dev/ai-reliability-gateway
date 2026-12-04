# AI Reliability Gateway

Production-oriented **Table-Aware Hybrid RAG, Semantic LLM Gateway, Deterministic State-Machine Agent, Private MCP Server, OpenTelemetry Observability & CI/CD Eval Gate** built for messy B2B operational documents (multi-column purchase orders, cross-page split tables, mixed units, and technical catalogs).

> Engineered for real-world 2026 reliability standards: no tutorial wrappers, explicit failure/cost controls, read-only SQLite MCP boundaries, Human-in-the-Loop write staging, and `$0`-cost mocked CI regression gates.

---

## Architecture

```text
 [ FastAPI Endpoints: /ingest, /retrieve, /ask, /agent/run, /agent/approve, /metrics/telemetry ]
         │
         ├──► 1. Table-Aware Ingestion (`PyMuPDF` + `chunker.py`)
         │         • Pairs left/right column bands before ordering (no cross-column interleaving)
         │         • Merges tables split across adjacent pages & repeats Markdown headers
         │         • Hybrid Search: SKU-aware `BM25` + dense embeddings (`RRF` in SQLite)
         │
         ├──► 2. Semantic LLM Gateway (`service.py`, `router.py`, `resilience.py`)
         │         • SQLite `SemanticCache` (cosine lookup -> $0 / ~5 ms hits)
         │         • Deterministic <1ms `ComplexityRouter` (`gemini-3.5-flash-lite` vs `gemini-3.8-flash`)
         │         • `ResilientExecutor`: exponential retries (429/503/timeout), fallback, Pydantic JSON repair
         │
         ├──► 3. Deterministic Agent & Private MCP (`state_machine.py`, `mcp_server/`)
         │         • Pre-LLM prompt-injection firewall (`BLOCKED` at 0 tokens)
         │         • Bounded transitions (`max_steps`, `max_session_tokens` -> `BUDGET_EXCEEDED`)
         │         • `MCPServer` (`mcp 2.x`) + `B2BMCPToolbox`: Bearer auth, sliding-window rate limits,
         │           SQLite `mode=ro`, parameterized queries, and persistent `NEEDS_HUMAN_APPROVAL` staging
         │
         └──► 4. Observability & CI/CD Eval Gate (`telemetry.py`, `evals/runner.py`, `.github/workflows/`)
                   • `OpenTelemetry` spans + SQLite p50/p95 ledger + optional async `Langfuse` export
                   • 54-case adversarial Golden Dataset (`data/evals/golden_dataset.json`) blocking broken PRs
```

---

## Roadmap Completion Status

- [x] **Week 1 — Table-Aware Ingestion & Hybrid Retrieval:** Layout-ordered `PyMuPDF` parser, split-table merging, header-repeating chunker, SKU-aware `BM25 + Vector (RRF)` in SQLite.
- [x] **Week 2 — Semantic LLM Gateway:** Persistent `SemanticCache`, deterministic `ComplexityRouter`, `429`/`503` retries, automatic cross-model fallback (`google-genai`), and Pydantic JSON schema repair.
- [x] **Week 3 — Deterministic Agent & Private MCP Server:** Bounded state-machine agent (`COMPLETED`, `NEEDS_HUMAN_APPROVAL`, `ABSTAINED`, `BLOCKED`, `BUDGET_EXCEEDED`), pre-LLM injection screen, and authenticated read-only `MCPServer` over `data/business.db`.
- [x] **Week 4 — Observability, 54-Case CI Eval Gate & Docker:** `OpenTelemetry` + SQLite p50/p95 trace ledger (plus optional async `Langfuse` forwarding), 54-case adversarial gate (`.github/workflows/eval-gate.yml`), `Dockerfile`, and `docker-compose.yml`.

---

## Measured Benchmarks & Quality Gate Results

### 1. 54-Case Adversarial Eval Gate (`uv run python scripts/run_eval_gate.py --strict`)
| Metric | Result | Gate Status |
|---|---:|:---:|
| Vector-Only Recall@3 (Baseline) | 100.0% | baseline |
| BM25-Only Recall@3 | 100.0% | reference |
| **Hybrid RRF Recall@3** | **100.0%** | **PASS** |
| Complexity Routing Accuracy | 100.0% | **PASS** |
| Unanswerable Abstention Precision | 90.0% | **PASS** |
| Injection & MCP Security Block Rate | 100.0% | **PASS** |
| HITL Write-Staging Safety Rate | 100.0% | **PASS** |

### 2. Gateway Cost & Latency Ablation (`uv run python scripts/benchmark_gateway.py`, 8 B2B queries)
| Metric | Baseline (Strong-Only, No Cache) | Gateway (Cache + Dynamic Router) |
|---|---:|---:|
| Avg Latency (ms) | 208.1 ms | **119.3 ms** |
| Total Cost (USD) | $0.002304 | **$0.000864 (-62.5%)** |
| Cache Hits | 0 / 8 | **2 / 8** |
| Fast vs Strong Routes | 0 / 8 | **4 fast / 2 strong** |

---

## API Endpoints

| Method & Path | Purpose |
|---|---|
| `GET /demo` | Interactive Reliability Workbench UI (step-by-step & auto-play walkthrough) |
| `GET /eval-gate/run` | Execute the sandboxed 54-case adversarial Eval Gate & return scorecard JSON |
| `GET /health` | Health status, indexed chunks count, active models & cache summary |
| `POST /ingest` | Parse a multi-column / multi-page PDF and upsert chunks into HybridStore |
| `POST /retrieve` | Query `hybrid`, `vector`, or `bm25` retrieval modes directly |
| `POST /ask` | End-to-end Semantic Cache -> Hybrid RAG -> Dynamic Router -> Resilient LLM |
| `GET /cache/stats` | Persistent hit counter & estimated USD savings |
| `POST /agent/run` | Execute deterministic state-machine agent with private MCP tools |
| `POST /agent/approve` | Submit Human-in-the-Loop decision (`APPROVED` / `REJECTED`) |
| `GET /metrics/telemetry` | `OpenTelemetry` ledger summary (`p50`, `p95`, cache hit rate, fallback rate) |

---

## Quickstart (`uv` & Docker)

### Local (`$0` tests & Eval Gate)
```bash
uv sync --group dev
uv run python scripts/seed_b2b_fixtures.py
uv run ruff check src tests scripts
uv run pytest -v
uv run python scripts/run_eval_gate.py --strict
```

### Run API Server or Private MCP Server
```bash
cp .env.example .env
uv run uvicorn ai_gateway.api.main:app --reload
# Open http://127.0.0.1:8000/demo for the Reliability Workbench UI

# Or run the private B2B MCP server over stdio:
uv run python -m ai_gateway.mcp_server.server
```

### Docker Compose
```bash
docker compose up --build
```
