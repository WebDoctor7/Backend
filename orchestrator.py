import base64
from datetime import datetime, timezone
from io import BytesIO
import os
from pathlib import Path
from typing import Any, Dict, Optional
import uuid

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
INTERNAL_SERVICE_KEY = os.getenv("INTERNAL_SERVICE_KEY", "dev-internal-service-key")
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "./uploads"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
MAX_IMAGE_DIM = 1024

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

# SQLAlchemy Models (Schema: workflow) - Managed by Alembic

class WorkflowRun(Base):
    __tablename__ = "runs"
    __table_args__ = (
        UniqueConstraint("owner_id", "idempotency_key", name="uq_owner_idempotency"),
        {"schema": "workflow"},
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    request_id = Column(UUID(as_uuid=True), nullable=True, index=True)
    owner_id = Column(String(128), nullable=False, index=True)
    idempotency_key = Column(String(128), nullable=False)
    input_snapshot = Column(JSONB, nullable=False)
    status = Column(String(32), nullable=False)  # queued | running | succeeded | needs_review | needs_input | failed
    result = Column(JSONB, nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class WorkflowStep(Base):
    __tablename__ = "steps"
    __table_args__ = {"schema": "workflow"}

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id = Column(UUID(as_uuid=True), ForeignKey("workflow.runs.id", ondelete="CASCADE"), nullable=False, index=True)
    role = Column(String(64), nullable=False)
    iteration = Column(Integer, nullable=False)
    attempt = Column(Integer, nullable=False)
    status = Column(String(32), nullable=False)
    output = Column(JSONB, nullable=True)
    error_code = Column(String(64), nullable=True)
    started_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    finished_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class WorkflowJob(Base):
    __tablename__ = "jobs"
    __table_args__ = {"schema": "workflow"}

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id = Column(UUID(as_uuid=True), ForeignKey("workflow.runs.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    state = Column(String(32), nullable=False, default="queued")  # queued | leased | done | failed
    lease_until = Column(DateTime(timezone=True), nullable=True)
    lease_token = Column(UUID(as_uuid=True), nullable=True)
    next_attempt_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    attempt_count = Column(Integer, nullable=False, default=0)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def rasterize_image_to_disk(raw_bytes: bytes, run_id: uuid.UUID) -> str:
    file_path = UPLOAD_DIR / f"{run_id}.jpg"
    with Image.open(BytesIO(raw_bytes)) as img:
        img = img.convert("RGB")
        if max(img.size) > MAX_IMAGE_DIM:
            img.thumbnail((MAX_IMAGE_DIM, MAX_IMAGE_DIM), Image.Resampling.LANCZOS)
        img.save(file_path, format="JPEG", quality=85)
    return str(file_path)


# FastAPI App

app = FastAPI(
    title="CAD/BOM Orchestrator Service (Internal)",
    description="Enqueues durable workflow.jobs and exposes run status/steps.",
    version="3.0.0",
)


class RunResponse(BaseModel):
    run_id: str
    status_url: str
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
        raise HTTPException(status_code=503, detail="Database unavailable")


@app.post(
    "/internal/runs",
    response_model=RunResponse,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["Internal Orchestrator"],
    dependencies=[Depends(verify_internal_service)],
)
async def enqueue_run(
    file: UploadFile = File(...),
    prompt: str = Form(...),
    request_id: Optional[str] = Form(default=None),
    x_owner_id: str = Header(...),
    idempotency_key: str = Header(...),
    x_correlation_id: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(status_code=422, detail="Uploaded file must be an image.")

    correlation_id = x_correlation_id or str(uuid.uuid4())
    snapshot_base = {"prompt": prompt, "filename": file.filename}

    # Idempotency check
    existing = (
        db.query(WorkflowRun)
        .filter(
            WorkflowRun.owner_id == x_owner_id,
            WorkflowRun.idempotency_key == idempotency_key,
        )
        .first()
    )
    if existing:
        existing_base = {
            "prompt": existing.input_snapshot.get("prompt"),
            "filename": existing.input_snapshot.get("filename"),
        }
        if existing_base != snapshot_base:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Idempotency-Key already used with a different request payload.",
            )
        return RunResponse(
            run_id=str(existing.id),
            status_url=f"/runs/{existing.id}",  # <-- Add this line
            request_id=str(existing.request_id) if existing.request_id else None,
            owner_id=existing.owner_id,
            correlation_id=existing.input_snapshot.get("correlation_id", correlation_id),
            status=existing.status,
            result=existing.result,
        )


    run_id = uuid.uuid4()
    raw_bytes = await file.read()
    try:
        image_path = rasterize_image_to_disk(raw_bytes, run_id)
    except Exception:
        raise HTTPException(status_code=422, detail="Could not rasterize image.")

    full_snapshot = {
        **snapshot_base,
        "image_path": image_path,
        "correlation_id": correlation_id,
    }

    # Create run and durable job atomically in ONE SQL transaction
    run = WorkflowRun(
        id=run_id,
        request_id=uuid.UUID(request_id) if request_id else None,
        owner_id=x_owner_id,
        idempotency_key=idempotency_key,
        input_snapshot=full_snapshot,
        status="queued",
    )
    job = WorkflowJob(
        run_id=run_id,
        state="queued",
        next_attempt_at=datetime.now(timezone.utc),
        attempt_count=0,
    )
    db.add(run)
    db.flush()
    db.add(job)
    db.commit()

    return RunResponse(
        run_id=str(run.id),
        request_id=request_id,
        owner_id=x_owner_id,
        correlation_id=correlation_id,
        status="queued",
        result=None,
        status_url=f"/runs/{run.id}"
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
