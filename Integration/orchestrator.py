import base64
from datetime import datetime, timezone
from io import BytesIO
import os
from typing import Any, Dict, List, Optional
import uuid

import httpx
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile, status
from PIL import Image
from pydantic import BaseModel
from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    create_engine,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Session, declarative_base, sessionmaker


# Configuration

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg://postgres:postgres@localhost:5432/agent_system",
)
AGENT_BASE_URL = os.getenv("AGENT_BASE_URL", "http://127.0.0.1:8002")
INTERNAL_SERVICE_KEY = os.getenv("INTERNAL_SERVICE_KEY", "dev-internal-service-key")
MAX_IMAGE_DIM = 1024
MAX_ATTEMPTS = 3

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


# Internal Service Auth Guard

def verify_internal_service(x_internal_service_key: Optional[str] = Header(default=None)):
    if not x_internal_service_key or x_internal_service_key != INTERNAL_SERVICE_KEY:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing internal service credentials",
        )



# Database Models (Schema: workflow)

class WorkflowRun(Base):
    __tablename__ = "runs"
    __table_args__ = (
        UniqueConstraint("owner_id", "idempotency_key", name="uq_owner_idempotency"),
        {"schema": "workflow"},
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    request_id = Column(UUID(as_uuid=True), nullable=True, index=True)  # Logical ref to api.requests
    owner_id = Column(String(128), nullable=False, index=True)
    idempotency_key = Column(String(128), nullable=False)
    input_snapshot = Column(JSONB, nullable=False)
    status = Column(String(32), nullable=False)  # running | succeeded | needs_review | needs_input | failed
    result = Column(JSONB, nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class WorkflowStep(Base):
    __tablename__ = "steps"
    __table_args__ = {"schema": "workflow"}

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id = Column(UUID(as_uuid=True), ForeignKey("workflow.runs.id"), nullable=False, index=True)
    role = Column(String(64), nullable=False)
    iteration = Column(Integer, nullable=False)
    attempt = Column(Integer, nullable=False)
    status = Column(String(32), nullable=False)
    output = Column(JSONB, nullable=True)
    error_code = Column(String(64), nullable=True)
    started_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    finished_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


with engine.begin() as conn:
    conn.execute(text("CREATE SCHEMA IF NOT EXISTS workflow;"))
Base.metadata.create_all(bind=engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# Helpers

def rasterize_image_base64(raw_bytes: bytes) -> str:
    with Image.open(BytesIO(raw_bytes)) as img:
        img = img.convert("RGB")
        if max(img.size) > MAX_IMAGE_DIM:
            img.thumbnail((MAX_IMAGE_DIM, MAX_IMAGE_DIM), Image.Resampling.LANCZOS)
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=85)
        return base64.b64encode(buf.getvalue()).decode("utf-8")


async def call_agent_with_retry(
    db: Session,
    run_id: uuid.UUID,
    role: str,
    endpoint: str,
    payload: Dict[str, Any],
    iteration: int,
    correlation_id: str,
) -> Dict[str, Any]:
    headers = {
        "X-Correlation-ID": correlation_id,
        "X-Internal-Service-Key": INTERNAL_SERVICE_KEY,
    }
    url = f"{AGENT_BASE_URL}{endpoint}"
    last_error = "unknown"

    for attempt in range(1, MAX_ATTEMPTS + 1):
        started = datetime.now(timezone.utc)
        try:
            async with httpx.AsyncClient(timeout=130.0) as client:
                resp = await client.post(url, json=payload, headers=headers)
                resp.raise_for_status()
                data = resp.json()

            db.add(
                WorkflowStep(
                    run_id=run_id,
                    role=role,
                    iteration=iteration,
                    attempt=attempt,
                    status="succeeded",
                    output=data,
                    started_at=started,
                    finished_at=datetime.now(timezone.utc),
                )
            )
            db.commit()
            return data
        except httpx.HTTPError as exc:
            detail_msg = (
                f"{exc} | body={exc.response.text}"
                if isinstance(exc, httpx.HTTPStatusError)
                else str(exc)
            )
            last_error = detail_msg
            db.add(
                WorkflowStep(
                    run_id=run_id,
                    role=role,
                    iteration=iteration,
                    attempt=attempt,
                    status="failed",
                    error_code=type(exc).__name__,
                    started_at=started,
                    finished_at=datetime.now(timezone.utc),
                )
            )
            db.commit()
        run = db.query(WorkflowRun).filter(WorkflowRun.id == run_id).first()
    
    if run:
        run.status = "failed"
        run.updated_at = datetime.now(timezone.utc)
        db.commit()

    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=f"Step '{role}' failed after {MAX_ATTEMPTS} attempts: {last_error}",
    )



# FastAPI App

app = FastAPI(
    title="CAD/BOM Orchestrator Service (Internal)",
    description="Internal workflow orchestrator protected by X-Internal-Service-Key.",
    version="2.0.0",
)


class RunResponse(BaseModel):
    run_id: str
    request_id: Optional[str]
    owner_id: str
    correlation_id: str
    status: str
    result: Optional[Dict[str, Any]] = None


@app.get("/health/live", tags=["Health"])
def health_live():
    return {"status": "alive", "service": "orchestrator"}


@app.get("/health/ready", tags=["Health"])
def health_ready(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
        return {"status": "ready", "database": "connected"}
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable",
        )


@app.post(
    "/internal/runs",
    response_model=RunResponse,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["Internal Orchestrator"],
    dependencies=[Depends(verify_internal_service)],
)
async def create_and_execute_run(
    file: UploadFile = File(..., description="CAD drawing image (PNG/JPEG)"),
    prompt: str = Form(..., description="Progress check / BOM validation task"),
    request_id: Optional[str] = Form(default=None),
    x_owner_id: str = Header(..., description="Verified owner identity passed by Request API"),
    idempotency_key: str = Header(..., description="Required Idempotency-Key"),
    x_correlation_id: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Uploaded file must be an image.",
        )

    correlation_id = x_correlation_id or str(uuid.uuid4())
    snapshot = {"prompt": prompt, "filename": file.filename}

    # Check idempotency: same key + same payload returns existing run; changed payload -> 409
    existing = (
        db.query(WorkflowRun)
        .filter(
            WorkflowRun.owner_id == x_owner_id,
            WorkflowRun.idempotency_key == idempotency_key,
        )
        .first()
    )
    if existing:
        if existing.input_snapshot != snapshot:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Idempotency-Key already used with a different request payload.",
            )
        return RunResponse(
            run_id=str(existing.id),
            request_id=str(existing.request_id) if existing.request_id else None,
            owner_id=existing.owner_id,
            correlation_id=correlation_id,
            status=existing.status,
            result=existing.result,
        )

    req_uuid = uuid.UUID(request_id) if request_id else None
    run = WorkflowRun(
        request_id=req_uuid,
        owner_id=x_owner_id,
        idempotency_key=idempotency_key,
        input_snapshot=snapshot,
        status="running",
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    # 1. Analyzer A2

    analysis = await call_agent_with_retry(
        db, run.id, "analyzer_prompt", "/agents/analyze-prompt", {"prompt": prompt}, 1, correlation_id
    )
    if not analysis.get("in_scope", False):
        run.status = "needs_input"
        run.result = {"analysis": analysis}
        run.updated_at = datetime.now(timezone.utc)
        db.commit()
        return RunResponse(
            run_id=str(run.id),
            request_id=request_id,
            owner_id=x_owner_id,
            correlation_id=correlation_id,
            status=run.status,
            result=run.result,
        )

    # 2. Rasterize image

    raw_bytes = await file.read()
    try:
        image_b64 = rasterize_image_base64(raw_bytes)
    except Exception:
        run.status = "failed"
        run.updated_at = datetime.now(timezone.utc)
        db.commit()
        raise HTTPException(status_code=422, detail="Could not rasterize image.")

    # 3. Bounded revision loop (max 2 iterations)
    
    revision_instructions: Optional[str] = None
    final_status = "needs_review"
    final_plan: Dict[str, Any] = {}
    final_vision: Dict[str, Any] = {}
    final_review: Dict[str, Any] = {}

    for iteration in (1, 2):
        final_plan = await call_agent_with_retry(
            db,
            run.id,
            "planner",
            "/agents/plan",
            {
                "prompt": prompt,
                "analysis": analysis,
                "revision_instructions": revision_instructions,
            },
            iteration,
            correlation_id,
        )
        final_vision = await call_agent_with_retry(
            db,
            run.id,
            "analyzer_vision",
            "/agents/extract-vision",
            {
                "image_base64": image_b64,
                "instruction": final_plan["vision_instruction"],
            },
            iteration,
            correlation_id,
        )
        final_review = await call_agent_with_retry(
            db,
            run.id,
            "reviewer",
            "/agents/review",
            {
                "prompt": prompt,
                "analysis": analysis,
                "plan": final_plan,
                "vision_data": final_vision["extracted_data"],
            },
            iteration,
            correlation_id,
        )

        if final_review.get("decision") == "approve":
            final_status = "succeeded"
            break
        revision_instructions = final_review.get("revision_instructions")

    run.status = final_status
    run.result = {
        "analysis": analysis,
        "plan": final_plan,
        "vision_output": final_vision,
        "review": final_review,
    }
    run.updated_at = datetime.now(timezone.utc)
    db.commit()

    return RunResponse(
        run_id=str(run.id),
        request_id=request_id,
        owner_id=x_owner_id,
        correlation_id=correlation_id,
        status=run.status,
        result=run.result,
    )


@app.get(
    "/internal/runs/{run_id}",
    tags=["Internal Orchestrator"],
    dependencies=[Depends(verify_internal_service)],
)
def get_run(
    run_id: uuid.UUID,
    x_owner_id: str = Header(...),
    x_role: str = Header(default="viewer"),
    db: Session = Depends(get_db),
):
    query = db.query(WorkflowRun).filter(WorkflowRun.id == run_id)
    if x_role == "viewer":
        query = query.filter(WorkflowRun.owner_id == x_owner_id)
    run = query.first()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    return {
        "run_id": str(run.id),
        "request_id": str(run.request_id) if run.request_id else None,
        "owner_id": run.owner_id,
        "status": run.status,
        "input_snapshot": run.input_snapshot,
        "result": run.result,
        "created_at": run.created_at,
        "updated_at": run.updated_at,
    }


@app.get(
    "/internal/runs/{run_id}/steps",
    tags=["Internal Orchestrator"],
    dependencies=[Depends(verify_internal_service)],
)
def get_run_steps(
    run_id: uuid.UUID,
    x_owner_id: str = Header(...),
    x_role: str = Header(default="viewer"),
    db: Session = Depends(get_db),
):
    run_query = db.query(WorkflowRun).filter(WorkflowRun.id == run_id)
    if x_role == "viewer":
        run_query = run_query.filter(WorkflowRun.owner_id == x_owner_id)
    if not run_query.first():
        raise HTTPException(status_code=404, detail="Run not found")

    steps = (
        db.query(WorkflowStep)
        .filter(WorkflowStep.run_id == run_id)
        .order_by(WorkflowStep.started_at.asc())
        .all()
    )
    return [
        {
            "id": str(s.id),
            "role": s.role,
            "iteration": s.iteration,
            "attempt": s.attempt,
            "status": s.status,
            "error_code": s.error_code,
            "started_at": s.started_at,
            "finished_at": s.finished_at,
            "output": s.output,
        }
        for s in steps
    ]
