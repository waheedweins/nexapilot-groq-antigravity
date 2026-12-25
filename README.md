# NexaPilot Groq

**AI Operations Platform for Automating Business Workflows (Groq Edition)**

A production-style multi-agent backend featuring FastAPI, a LangGraph orchestrator, async PostgreSQL persistence (Neon DB / `asyncpg`), Groq LLM routing, Qdrant RAG with FastEmbed (`BAAI/bge-small-en-v1.5`), DuckDuckGo live research, Redis + ARQ non-blocking background workers, prompt caching, recursive PII redaction, Auth0 OIDC JWT verification, LangSmith tracing, and Dockerized CI/CD publishing to GitHub Packages (`ghcr.io`).

```text
User → Auth0 / FastAPI (Groq Input Guardrail) → Intent Router (Cache vs Live) → Redis Queue → ARQ Worker → LangGraph Orchestrator → { Research | Lead | Ops } Agent → PII Sanitizer → PostgreSQL (Neon) → n8n / APIs
```

---

## Stack & Architecture

- **FastAPI** — async web framework, versioned REST API (`/v1`), OpenAPI Swagger UI (`/docs`)
- **LangGraph** — multi-agent orchestration graph (Research, Lead, Ops agents)
- **SQLAlchemy 2.0 (async) + asyncpg + Alembic** — PostgreSQL persistence (Neon DB compatible), session history, and `prompt_caches` table
- **Auth0 OIDC** — RS256 JWT access token verification via JWKS
- **Groq LLM Gateway** — fast inference for semantic guardrails, intent routing, and lead qualification reasoning
- **Qdrant Vector Store & FastEmbed** — semantic RAG search powered by `BAAI/bge-small-en-v1.5` (local ONNX embeddings)
- **DuckDuckGo Search + Web Search** — zero-cost live external research (alongside optional Tavily-compatible search & Apollo.io client)
- **ARQ + Redis** — non-blocking background worker queue for multi-agent workflow execution
- **Output Guardrails** — recursive PII redaction (masking emails, phones, keys, and DB URIs)
- **LangSmith** — native telemetry and multi-agent execution tracing
- **structlog** — structured JSON / console logging
- **pytest + httpx** — automated test suite against async ASGI app
- **Docker (multi-stage)** — production container image
- **GitHub Actions** — lint → test → build → push to `ghcr.io/waheedweins/nexapilot-groq`

---

## Project Layout

```text
nexapilot-groq/
├── app/
│   ├── main.py                  # FastAPI app factory & ARQ Redis pool lifespan
│   ├── config.py                # Typed environment configuration (Pydantic Settings)
│   ├── logging_config.py        # Structured JSON / console logger
│   ├── api/
│   │   ├── deps.py              # Shared dependencies (DB session, Auth0 JWT verification)
│   │   └── routers/
│   │       ├── health.py        # Liveness & readiness probes
│   │       ├── agents.py        # /v1/agents/* — enqueue orchestrator & retrieve sessions
│   │       └── webhooks.py      # Secured inbound n8n webhook receiver
│   ├── core/
│   │   ├── llm.py               # Centralized Groq LLM gateway
│   │   ├── cache.py             # PostgreSQL prompt caching layer (SHA-256 signatures)
│   │   ├── guardrails.py        # Groq semantic prompt-injection input firewall
│   │   ├── lead_intent.py       # Groq intent router (cache vs live research)
│   │   ├── output_guardrails.py # Recursive PII redaction and sanitization
│   │   └── rag.py               # Qdrant RAG client using FastEmbed (BAAI/bge-small-en-v1.5)
│   ├── graph/
│   │   └── orchestrator.py      # LangGraph StateGraph wiring the 3 agents
│   ├── agents/
│   │   ├── base.py              # Shared graph state TypedDict & protocol
│   │   ├── research_agent.py    # Hybrid research (Qdrant RAG, DuckDuckGo, Web/Apollo)
│   │   ├── lead_agent.py        # B2B lead scoring & qualification (Groq LLM)
│   │   └── ops_agent.py         # Automated execution & Human-in-the-Loop safety gate
│   ├── tools/
│   │   ├── duckduckgo_search.py # DuckDuckGo live web search tool
│   │   ├── web_search.py        # Pluggable search tool (Tavily-compatible interface)
│   │   └── apollo.py            # B2B firmographic & enrichment client
│   ├── memory/
│   │   └── session_store.py     # Session state & message history persisted to Postgres
│   ├── workers/
│   │   └── arq_worker.py        # ARQ background worker executing LangGraph tasks
│   └── database/
│       ├── session.py           # Async SQLAlchemy engine & session factory (asyncpg)
│       └── models.py            # ORM models (AgentSession, SessionMessage, Lead, PromptCache)
├── alembic/                     # Database migrations (incl. prompt_caches table)
├── scripts/
│   └── ingest_docs.py           # Ingests internal playbooks into Qdrant
├── tests/                       # Automated unit, API & AI eval test suite (Groq)
├── .github/workflows/ci-cd.yml
├── Dockerfile
├── docker-compose.yml
├── requirements.txt             # Includes asyncpg>=0.29.0
├── requirements-dev.txt
├── .env.example
└── pyproject.toml
```

---

## Quickstart by Environment

### Option A: GitHub Codespaces / Local (Recommended for Dev)

1. **Clone and set up the virtual environment:**
   ```bash
   git clone https://github.com/waheedweins/nexapilot-groq.git
   cd nexapilot-groq
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt -r requirements-dev.txt
   cp .env.example .env
   set -a; source .env; set +a
   ```

2. **Run database migrations (against Neon PostgreSQL or local Postgres):**
   ```bash
   alembic upgrade head
   ```

3. **Terminal 1 — Start Redis & FastAPI:**
   ```bash
   redis-server --daemonize yes
   redis-cli ping   # Expected: PONG
   uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
   ```

4. **Terminal 2 — Start the ARQ background worker:**
   ```bash
   source .venv/bin/activate
   set -a; source .env; set +a
   arq app.workers.arq_worker.WorkerSettings
   ```

5. **Open API & Docs:**
   - **API:** `http://localhost:8000`
   - **Swagger UI:** `http://localhost:8000/docs`
   - **Health:** `http://localhost:8000/health`

*(Optional) Ingest initial RAG playbooks into Qdrant:*
```bash
python scripts/ingest_docs.py
```

### Option B: VS Code / Local (Docker & Docker Compose)

To pull the prebuilt image from GitHub Container Registry:
```bash
docker pull ghcr.io/waheedweins/nexapilot-groq:latest
```

If the package is private, authenticate first with a GitHub Personal Access Token (`read:packages`):
```bash
echo "$CR_PAT" | docker login ghcr.io -u waheedweins --password-stdin
docker pull ghcr.io/waheedweins/nexapilot-groq:latest
```

Or build and run locally with Docker Compose:
```bash
cp .env.example .env
docker compose up --build
```

### Option C: Google Colab (No Docker)

Docker is not available in Colab, so clone and run from source in a notebook cell:
```python
!git clone https://github.com/waheedweins/nexapilot-groq.git
%cd nexapilot-groq
!pip install -r requirements.txt
```

---

## Running Tests

```bash
pytest -v
```

---

## Authentication (Auth0 Token for Swagger UI)

All `/v1/*` endpoints require an Auth0 RS256 JWT Bearer token.

### 1. Generate a Token (Terminal / `curl`)

Ensure your Auth0 variables are loaded from `.env` (`set -a; source .env; set +a`), then request an M2M access token:

```bash
curl --request POST \
  --url "https://${AUTH0_DOMAIN}/oauth/token" \
  --header "content-type: application/json" \
  --data "{
    \"client_id\": \"${AUTH0_CLIENT_ID}\",
    \"client_secret\": \"${AUTH0_CLIENT_SECRET}\",
    \"audience\": \"${AUTH0_AUDIENCE}\",
    \"grant_type\": \"client_credentials\"
  }"
```

*(Example for this project: `AUTH0_DOMAIN=dev-jtsob5hrzmyn2s2t.us.auth0.com`, `AUTH0_AUDIENCE=https://api.nexapilot.ai`.)*

Copy the `access_token` string from the JSON response.

> **Security Note:** Never commit your real `AUTH0_CLIENT_SECRET` or a live `access_token` to Git.

### 2. Authorize in Swagger UI (`/docs`)

1. Open `http://localhost:8000/docs` (or your Codespaces forwarded port `8000` URL + `/docs`).
2. Click the green **Authorize** button in the top-right corner.
3. Paste the `access_token` value into the **Value** field (without the `Bearer ` prefix when using the HTTP Bearer scheme).
4. Click **Authorize**, then **Close**.

You can now execute `POST /v1/agents/invoke` and `GET /v1/agents/sessions/{session_id}` directly from Swagger UI.

---

## API Endpoints

All business endpoints are versioned under `/v1` and protected by Auth0 OIDC JWT Bearer tokens (verified via JWKS).

- `GET /health` — liveness probe (no auth)
- `GET /health/ready` — readiness probe verifying database reachability
- `POST /v1/agents/invoke` — enqueue the orchestrator graph into Redis/ARQ with guardrails, intent routing, and TTL-aware caching (returns `status: "cache_hit"` when cached)
- `GET /v1/agents/sessions/{session_id}` — retrieve persisted session state (scoped to authenticated `sub` owner, with PII redaction)
- `POST /v1/campaigns` — create a lead-generation campaign + ICP profile
- `GET /v1/campaigns` / `GET /v1/campaigns/{campaign_id}` — list campaigns and funnel metrics (scoped to authenticated owner)
- `POST /v1/campaigns/{campaign_id}/discover` — run prospect discovery (Apollo API when configured, DuckDuckGo fallback), deduplicate by domain, store provenance, and score deterministically (0–100)
- `GET /v1/campaigns/{campaign_id}/prospects?score=hot|warm|cold` — list qualified prospects with factor breakdown
- `POST /v1/campaigns/{campaign_id}/outreach/generate` — generate personalized email/WhatsApp drafts (`pending_approval`)
- `GET /v1/campaigns/{campaign_id}/outreach` — list outreach messages and delivery statuses
- `POST /v1/campaigns/outreach/{message_id}/approve` | `/reject` | `/send` — human approval gate + idempotent send with suppression check
- `POST /v1/campaigns/suppressions` / `GET /v1/campaigns/suppressions` — manage opt-out / do-not-contact entries
- `POST /v1/webhooks/n8n` — inbound webhook secured via HMAC-SHA256 (`X-Webhook-Signature` + `X-Webhook-Timestamp` replay window)

---

## Environment Variables (Key Settings)

Configure these in `.env` (see `.env.example` for the full list):

```env
DATABASE_URL=postgresql+asyncpg://...
REDIS_URL=redis://localhost:6379
GROQ_API_KEY=...
AUTH0_DOMAIN=...
AUTH0_CLIENT_ID=...
AUTH0_CLIENT_SECRET=...
AUTH0_AUDIENCE=...
QDRANT_URL=...
QDRANT_API_KEY=...
LANGCHAIN_TRACING_V2=true
LANGCHAIN_PROJECT=nexapilot-groq
LANGCHAIN_API_KEY=...
```

---

## CI/CD Pipeline

`.github/workflows/ci-cd.yml` runs on every push/PR to `main`:

1. **`lint`** — `ruff check .`
2. **`test`** — runs `pytest` against a live Postgres service container with Alembic migrations
3. **`build-and-push`** (`main` branch only) — builds multi-stage Docker image and pushes it to GitHub Packages (`ghcr.io/waheedweins/nexapilot-groq`) tagged with commit SHA and `latest`.

To pull the production image:

```bash
docker pull ghcr.io/waheedweins/nexapilot-groq:latest
```

---

## Roadmap & Status

- [x] **Phase 1:** FastAPI, Async SQLAlchemy (`asyncpg`), Alembic, Docker, CI/CD pipeline
- [x] **Phase 2:** LangGraph multi-agent orchestrator (Research, Lead, Ops agents) + Redis/ARQ worker queue
- [x] **Phase 3:** PostgreSQL session persistence & `prompt_caches` layer
- [x] **Phase 4:** Auth0 OIDC security, Groq input guardrails, and PII output redaction
- [x] **Phase 5:** Centralized Groq LLM gateway & intent routing (migrated from AWS Bedrock)
- [x] **Phase 6:** Human-in-the-Loop (HITL) safety allowlist and n8n webhook dispatcher
- [x] **Phase 7:** LangSmith tracing instrumentation & live DuckDuckGo research
- [x] **Phase 8:** Qdrant vector store RAG integration with FastEmbed (`BAAI/bge-small-en-v1.5`)