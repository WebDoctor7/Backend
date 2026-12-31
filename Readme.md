# Multi-Agent CAD/BOM Request Processing System

**Complete User & Technical Documentation**\
*Version:* `3.0.0` (Orchestrator) / `2.0.0` (Request API & Agent Service)\
*Aligned with:* `Backend_Development_Internship_Task.pdf`

---

## 1. Project Overview

The **Multi-Agent CAD/BOM Request Processing System** is a production-style, microservice-based Python backend that accepts user requests alongside CAD drawing images, coordinates multiple AI agent roles through a durable SQL-backed orchestrator, and persists requests, execution history, and structured results in PostgreSQL.

### Key Capabilities

* **Microservice Isolation:** Independently runnable Request API (public gateway), Orchestrator (internal state manager), Agent Service (stateless AI provider wrapper), and Durable Worker (background execution process).
* **Authentication & RBAC:** OAuth2 Bearer JWT authentication with `admin`, `manager`, and `viewer` roles, plus strict ownership checks on reads and `X-Internal-Service-Key` guarding internal endpoints.
* **Configurable AI Providers:** Supports both live local inference via **Ollama** (`moondream` for vision, `qwen3.5:2b-q4_K_M` for structured JSON text) and a deterministic **Mock Provider** (`MODEL_PROVIDER=mock`) for repeatable testing without a GPU or model key.
* **Durable Asynchronous Execution:** Atomic run + job creation (`HTTP 202 Accepted` with `status_url`), PostgreSQL `FOR UPDATE SKIP LOCKED` job claiming, lease expiry with fencing tokens (`lease_token`), bounded retries (max 3 attempts with backoff), and step-level crash recovery.
* **Idempotency & Traceability:** `Idempotency-Key` enforcement with `409 Conflict` detection on payload mismatch, and `X-Correlation-ID` propagation across every service hop.

---

## 2. Project Snapshot & Repository Layout

```text
Internship_Project/
├── main.py                      # Public Request API gateway (port 8000)
├── orchestrator.py              # Internal Orchestrator API (port 8001)
├── worker.py                    # Separate durable SQL-backed job worker process
├── agent_service.py             # Stateless internal Agent Service (port 8002)
├── test_acceptance.py           # Automated pytest acceptance test suite
├── requirements.txt             # Pinned Python dependencies
├── Dockerfile                   # Shared container image definition (Python 3.12-slim)
├── docker-compose.yml           # Full multi-service stack orchestration
├── alembic.ini                  # Alembic migration configuration
├── alembic/
│   ├── env.py                   # Alembic environment script
│   └── versions/
│       └── b6e8e65062cc_initial_schema.py  # Initial api & workflow schema migration
├── db_init/
│   └── 01_roles.sql             # Separate DB schemas & service credentials (api_user, workflow_user)
├── Arch/
│   ├── agent_workflow.drawio    # Agent workflow diagram source
│   └── Low_Level_Arch.drawio    # Low-level architecture diagram source
├── uploads/                     # Shared Docker volume for rasterized CAD images
├── BOM.png                      # Sample BOM test image
├── CAD_ex.jpg                   # Sample CAD drawing test image
├── Samples/BOM.png                   # Sample drawing test image
└── Backend_Development_Internship_Task.pdf
```

### Runtime Architecture Snapshot

```mermaid
flowchart LR
    Client([Client / pytest / curl]) -->|Bearer JWT| API[Request API :8000]
    API -->|X-Internal-Service-Key + X-Owner-ID| Orch[Orchestrator :8001]
    API -->|api_user| DB[(PostgreSQL 16)]
    Orch -->|workflow_user| DB
    Worker[Durable Worker Process] -->|SKIP LOCKED / lease_token| DB
    Worker -->|X-Internal-Service-Key + X-Correlation-ID| Agent[Agent Service :8002]
    Agent -->|MODEL_PROVIDER=ollama| Ollama[(Ollama: moondream + qwen3.5)]
    Agent -->|MODEL_PROVIDER=mock| Mock[Deterministic Mock Responses]
```

> **Security Boundary:** Only the **Request API** (`:8000`) is exposed publicly. Internal services (`:8001`, `:8002`) are accessible only on the internal Docker network and require `X-Internal-Service-Key`.

---

## 3. Technology Stack & Pinned Libraries

| Layer | Technology | Version / Role |
| :--- | :--- | :--- |
| **Runtime** | Python | `3.12-slim` (Docker container) |
| **API Framework** | FastAPI | Public & internal REST APIs, OpenAPI/Swagger generation |
| **ASGI Server** | Uvicorn | High-performance async HTTP server |
| **Validation** | Pydantic | Strict request/response contracts & JSON schema validation |
| **Database** | PostgreSQL | `16` (dual schemas: `api` and `workflow`) |
| **ORM & Migrations** | SQLAlchemy + Alembic | Database modeling, connection pooling, schema migrations |
| **Containerization** | Docker & Docker Compose | Multi-container orchestration with healthchecks & volumes |
| **AI Runtime (Live)** | Ollama | `moondream` (vision) & `qwen3.5:2b-q4_K_M` (text/JSON) |
| **Testing** | pytest + httpx | Automated end-to-end acceptance testing |

### Pinned Python Dependencies (`requirements.txt`)

```text
fastapi==0.115.6
uvicorn==0.34.0
sqlalchemy==2.0.36
alembic==1.14.0
psycopg[binary]==3.2.3
pyjwt==2.10.1
python-multipart==0.0.20
httpx==0.28.1
pillow==11.1.0
pydantic==2.10.4
pytest==8.3.4
```

---

## 4. Environment Configuration & Deployment

### Environment Variables

| Variable | Default Value | Used By | Purpose |
| :--- | :--- | :--- | :--- |
| `POSTGRES_USER` | `postgres` | `db`, `migrate` | Superuser for DB init and Alembic migrations |
| `POSTGRES_PASSWORD` | `postgres` | `db`, `migrate` | Superuser password |
| `POSTGRES_DB` | `agent_system` | All DB services | Database name |
| `MODEL_PROVIDER` | `ollama` | `agent-service` | `ollama` (live local LLM) or `mock` (deterministic) |
| `OLLAMA_URL` | `http://host.docker.internal:11434/api/chat` | `agent-service` | Host Ollama chat API endpoint |
| `VISION_MODEL` | `moondream` | `agent-service` | Vision model for CAD/BOM extraction |
| `TEXT_MODEL` | `qwen3.5:2b-q4_K_M` | `agent-service` | Text model for analysis, planning, and review |
| `INTERNAL_SERVICE_KEY` | `dev-internal-service-key` | All services | Shared secret for internal HTTP calls |
| `JWT_SECRET_KEY` | `dev-secret-key-change-in-production-32b` | `request-api` | HS256 signing key for Bearer JWT tokens |
| `LEASE_SECONDS` | `180` | `worker` | Job lease duration before crash recovery |
| `POLL_INTERVAL` | `2.0` | `worker` | Worker polling interval in seconds |

### Deployment Steps (Docker Compose)

#### Option A: Mock Mode (Recommended for Testing & CI — No Ollama Needed)

```bash
# Clean start (required the first time so 01_roles.sql executes)
docker compose down -v

# Build and start all services in mock mode
MODEL_PROVIDER=mock docker compose up --build -d

# Verify containers are healthy/running
docker compose ps
```

#### Option B: Live Model Mode (Requires Ollama Running on Host)

```bash
# Pull required models on host
ollama pull moondream
ollama pull qwen3.5:2b-q4_K_M

# Start stack pointing to host Ollama
MODEL_PROVIDER=ollama docker compose up --build -d
```

#### Check Service Readiness

```bash
curl http://127.0.0.1:8000/health/live
curl http://127.0.0.1:8000/health/ready
```

---

## 5. SQL Design, Credentials & Alembic Migrations

### Separate Database Schemas & Credentials

Defined in `db_init/01_roles.sql` and executed automatically on first PostgreSQL startup:

* **`api_user` (`api_pass`)**: Granted access **only** to schema `api` (used by `request-api`).
* **`workflow_user` (`workflow_pass`)**: Granted access **only** to schema `workflow` (used by `orchestrator` and `worker`).
* **`postgres`**: Used exclusively by the one-shot `migrate` container to run Alembic upgrades across both schemas.

### Entity Relationship Diagram (ERD)

```mermaid
erDiagram
    "api.requests" {
        uuid id PK
        varchar owner_id
        varchar title
        text description
        timestamptz created_at
    }
    "workflow.runs" {
        uuid id PK
        uuid request_id "logical reference (no cross-schema FK)"
        varchar owner_id
        varchar idempotency_key "unique with owner_id"
        jsonb input_snapshot
        varchar status
        jsonb result
        timestamptz created_at
        timestamptz updated_at
    }
    "workflow.steps" {
        uuid id PK
        uuid run_id FK
        varchar role
        int iteration
        int attempt
        varchar status
        jsonb output
        varchar error_code
        timestamptz started_at
        timestamptz finished_at
    }
    "workflow.jobs" {
        uuid id PK
        uuid run_id FK "unique"
        varchar state
        timestamptz lease_until
        uuid lease_token
        timestamptz next_attempt_at
        int attempt_count
    }

    "api.requests" ||..o{ "workflow.runs" : "logical ref (request_id)"
    "workflow.runs" ||--o{ "workflow.steps" : "has history"
    "workflow.runs" ||--|| "workflow.jobs" : "backed by durable job"
```

### Key Constraints & Guarantees

* **Immutable Input Snapshot:** `workflow.runs.input_snapshot` (JSONB) captures prompt, filename, image path, and `correlation_id` at run creation so later edits cannot alter an existing run.
* **Idempotency Constraint:** `UNIQUE (owner_id, idempotency_key)` on `workflow.runs`.
* **UTC Timestamps:** All `created_at`, `updated_at`, `started_at`, `finished_at`, `lease_until`, and `next_attempt_at` columns use `TIMESTAMP WITH TIME ZONE` in UTC.
* **Atomic Creation Ordering:** `orchestrator.py` executes `db.add(run); db.flush(); db.add(job); db.commit()` inside a single SQL transaction to guarantee parent-before-child insertion.

### Alembic Migration Commands

```bash
# Automatic (runs via Docker Compose)
docker compose up migrate

# Manual (inside container or local venv)
alembic upgrade head
alembic current
alembic history
```

---

## 6. Agent Contracts & Durable Workflow

### Agent Roles (`agent_service.py`)

| Role | Endpoint | Output Schema | Purpose |
| :--- | :--- | :--- | :--- |
| **Analyzer Agent** | `POST /agents/analyze-prompt` | `AnalyzePromptResponse` | Determines `in_scope`, `summary`, `category`, `constraints`, `missing_info`. |
| **Planning Agent** | `POST /agents/plan` | `PlanResponse` | Produces `task_sequence`, `vision_instruction`, `assumptions`, `expected_outcome`. |
| **Vision Agent** | `POST /agents/extract-vision` | `VisionExtractResponse` | Calls `moondream` (or mock) to extract labels, dimensions, and BOM data. |
| **Review Agent** | `POST /agents/review` | `ReviewResponse` | Runs deterministic BOM checks + LLM review; returns `decision` (`approve`/`revise`), `issues`, `revision_instructions`. |

### Execution Sequence & Bounded Revision Loop

1. `POST /requests/{id}/runs` saves `workflow.runs` + `workflow.jobs` atomically and returns `HTTP 202` with `run_id` and `status_url`.
2. `worker.py` claims one job in a short transaction using `FOR UPDATE SKIP LOCKED`, assigns a unique `lease_token`, and sets `lease_until`.
3. **Analyzer** runs first. If `in_scope=false`, the run ends immediately with **`needs_input`**.
4. Otherwise, up to **2 iterations** execute: `Planner → Vision Extractor → Reviewer`.
   * If `decision == "approve"` → stops with **`succeeded`**.
   * If `decision == "revise"` on iteration 1 → feeds `revision_instructions` into iteration 2.
   * If still not approved after iteration 2 → stops with **`needs_review`**.
5. Technical errors retry up to **3 attempts** with exponential backoff (`2s`, `4s`, `8s`). Exhausting retries ends the run with **`failed`**.
6. On commit, `worker.py` uses a **fencing check** (`WHERE id = job_id AND lease_token = :token`) so a slow/crashed worker can never overwrite a newer worker's result.

---

## 7. Authentication, RBAC & Demo Users

| Username | Password | Role | Permissions |
| :--- | :--- | :--- | :--- |
| `admin` | `admin123` | `admin` | Read all, create requests, start runs, delete requests |
| `manager` | `manager123` | `manager` | Read all, create requests, start runs |
| `viewer1` | `viewer123` | `viewer` | Read **own** requests & runs only (`404` on others) |
| `viewer2` | `viewer123` | `viewer` | Read **own** requests & runs only (`404` on others) |

---

## 8. API Endpoints, Error Codes & OpenAPI Docs

### Public Endpoints (`Request API :8000`)

| Method & Path | Status | Description |
| :--- | :--- | :--- |
| `POST /auth/token` | `200` | Exchange username/password form for Bearer JWT |
| `POST /requests` | `201` | Create a new request (`admin`/`manager`) |
| `GET /requests?limit=10&offset=0` | `200` | List requests with pagination (scoped for `viewer`) |
| `GET /requests/{id}` | `200` | Fetch a single request (`404` if not found/unowned) |
| `DELETE /requests/{id}` | `204` | Delete a request (`admin` only) |
| `POST /requests/{id}/runs` | `202` | Start or replay idempotent run (requires `Idempotency-Key` + image file) |
| `GET /runs/{id}` | `200` | Fetch run status, snapshot, and final result |
| `GET /runs/{id}/steps` | `200` | Fetch ordered execution history across all agents |
| `GET /health/live` | `200` | Liveness probe |
| `GET /health/ready` | `200` / `503` | Readiness probe (verifies DB connection) |

### Standard Error Codes

| HTTP Code | Meaning |
| :--- | :--- |
| `401 Unauthorized` | Missing/invalid Bearer JWT or missing `X-Internal-Service-Key` |
| `403 Forbidden` | Authenticated role lacks permission for the action |
| `404 Not Found` | Request or run does not exist, or belongs to another user (`viewer`) |
| `409 Conflict` | `Idempotency-Key` reused with a different payload |
| `422 Unprocessable Entity` | Input validation failed (e.g., short title, missing header, non-image file) |
| `503 Service Unavailable` | Downstream database, Orchestrator, or Ollama runtime unavailable |

### Interactive OpenAPI Documentation

Once running, open in your browser:

* **Swagger UI:** `http://127.0.0.1:8000/docs`
* **ReDoc:** `http://127.0.0.1:8000/redoc`
* **OpenAPI JSON:** `http://127.0.0.1:8000/openapi.json`

---

## 9. Testing Guide (`curl` & `pytest`)

### A. Automated Acceptance Test Suite (`pytest`)

Run against the stack in mock mode:

```bash
MODEL_PROVIDER=mock docker compose up --build -d
pytest test_acceptance.py -v
```

**Covered Acceptance Checks (6/6 Passing):**

1. `test_unauthenticated_returns_401` — Verifies missing auth returns `401`.
2. `test_invalid_input_returns_422` — Verifies Pydantic validation returns `422`.
3. `test_viewer_cannot_read_other_users_request` — Verifies cross-user isolation (`404`).
4. `test_idempotency_and_conflict` — Verifies `202` replay with same `run_id` + `status_url`, and `409` on changed payload.
5. `test_happy_path_reaches_succeeded_with_traceable_steps` — Verifies full pipeline reaches `succeeded` with `analyzer_prompt`, `planner`, `analyzer_vision`, and `reviewer` steps.
6. `test_missing_info_returns_needs_input` — Verifies out-of-scope prompts terminate cleanly with `needs_input`.

### B. Manual End-to-End Test with `curl`

#### 1. Obtain a Bearer Token

```bash
TOKEN=$(curl -s -X POST http://127.0.0.1:8000/auth/token \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "username=admin&password=admin123" | jq -r '.access_token')
  echo "Access Token: $TOKEN"
```

#### 2. Create a Request

```bash
REQ_ID=$(curl -s -X POST http://127.0.0.1:8000/requests \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"title":"Bracket CAD BOM Check","description":"Summarize this CAD drawing and check visible BOM dimensions."}' \
  | jq -r '.id')
echo "Created Request: $REQ_ID"
```

#### 3. Start a Run (with `Idempotency-Key` and Sample Image)

```bash
RUN_ID=$(curl -s -X POST "http://127.0.0.1:8000/requests/$REQ_ID/runs" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: demo-key-001" \
  -F "file=@Samples/BOM.png;type=image/png" \
  -F "prompt=Summarize this CAD drawing and check visible BOM dimensions." \
  | jq -r '.run_id')
echo "Started Run: $RUN_ID"
```

#### 4. Poll Run Status & Inspect Execution Steps

```bash
curl -s -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:8000/runs/$RUN_ID" | python3 -m json.tool
curl -s -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:8000/runs/$RUN_ID/steps" | python3 -m json.tool
```

#### 5. Test Idempotency Conflict (`409 Conflict`)

```bash
curl -i -X POST "http://127.0.0.1:8000/requests/$REQ_ID/runs" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: demo-key-001" \
  -F "file=@Samples/BOM.png;type=image/png" \
  -F "prompt=DIFFERENT PROMPT TO TRIGGER 409"
```

---

## 10. Known Limitations & Future Work

* **Demo Credentials:** `DEMO_USERS` and default keys are provided for local evaluation; production deployments should replace them with an external identity provider (IdP) and secret manager.
* **Local File Storage:** Rasterized images are stored on a shared Docker volume (`/app/uploads`); multi-node deployments should migrate to object storage (e.g., S3/MinIO).
* **Log Redaction & Metrics:** Structured JSON logging with Prometheus/OpenTelemetry metrics can be added for production observability.
* **Worker Recovery Test Automation:** Adding an automated test that kills and restarts the worker container mid-run would further validate lease-expiry recovery in CI.