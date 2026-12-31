from datetime import datetime, timedelta, timezone
from enum import Enum
import os
from typing import Dict, List, Optional
import uuid

import httpx
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, UploadFile, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
import jwt
from jwt.exceptions import InvalidTokenError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Column, DateTime, String, Text, create_engine, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Session, declarative_base, sessionmaker

# Environment & Configuration

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg://postgres:postgres@localhost:5432/agent_system",
)
ORCHESTRATOR_URL = os.getenv("ORCHESTRATOR_URL", "http://127.0.0.1:8001")
INTERNAL_SERVICE_KEY = os.getenv("INTERNAL_SERVICE_KEY", "dev-internal-service-key")
JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "dev-secret-change-in-production")
JWT_ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


# Demo Users & RBAC

class Role(str, Enum):
    ADMIN = "admin"       # Read all, create, run, delete
    MANAGER = "manager"   # Read all, create, run
    VIEWER = "viewer"     # Read own requests & runs only


DEMO_USERS: Dict[str, dict] = {
    "admin": {"password": "admin123", "role": Role.ADMIN},
    "manager": {"password": "manager123", "role": Role.MANAGER},
    "viewer1": {"password": "viewer123", "role": Role.VIEWER},
    "viewer2": {"password": "viewer123", "role": Role.VIEWER},
}

# SQLAlchemy Model (Schema: api, Table: requests)

class RequestRecord(Base):
    __tablename__ = "requests"
    __table_args__ = {"schema": "api"}

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_id = Column(String(128), nullable=False, index=True)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )


with engine.begin() as conn:
    conn.execute(text("CREATE SCHEMA IF NOT EXISTS api;"))
Base.metadata.create_all(bind=engine)


# Pydantic Contracts

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: Role


class CurrentUser(BaseModel):
    username: str
    role: Role


class RequestCreate(BaseModel):
    title: str = Field(..., min_length=3, max_length=255, examples=["Bracket CAD BOM Check"])
    description: str = Field(
        ...,
        min_length=5,
        max_length=5000,
        examples=["Summarize this CAD drawing, identify its parts, and check if any BOM details or dimensions are visible."],
    )


class RequestResponse(BaseModel):
    id: uuid.UUID
    owner_id: str
    title: str
    description: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ErrorResponse(BaseModel):
    detail: str


# Dependencies: DB, OAuth2 JWT & RBAC

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/token")


def create_access_token(username: str, role: Role) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    payload = {"sub": username, "role": role.value, "exp": expire}
    return jwt.encode(payload, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)


def get_current_owner(token: str = Depends(oauth2_scheme)) -> CurrentUser:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate bearer credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
        username: Optional[str] = payload.get("sub")
        role_str: Optional[str] = payload.get("role")
        if not username or not role_str:
            raise credentials_exception
        return CurrentUser(username=username, role=Role(role_str))
    except (InvalidTokenError, ValueError):
        raise credentials_exception


def require_roles(allowed_roles: List[Role]):
    def role_checker(current_user: CurrentUser = Depends(get_current_owner)) -> CurrentUser:
        if current_user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{current_user.role.value}' does not have permission for this action",
            )
        return current_user
    return role_checker


# FastAPI App

app = FastAPI(
    title="Request API Service (Public Gateway)",
    description="Public entry point with OAuth2 Bearer RBAC authentication, owns api.requests, and proxies runs to Orchestrator.",
    version="2.0.0",
)


@app.post("/auth/token", response_model=TokenResponse, tags=["Authentication"])
def login_for_demo_token(form_data: OAuth2PasswordRequestForm = Depends()):
    user = DEMO_USERS.get(form_data.username)
    if not user or form_data.password != user["password"]:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = create_access_token(username=form_data.username, role=user["role"])
    return TokenResponse(access_token=token, role=user["role"])


@app.get("/health/live", tags=["Health"])
def health_live():
    return {"status": "alive", "service": "request_api"}


@app.get(
    "/health/ready",
    tags=["Health"],
    responses={503: {"model": ErrorResponse, "description": "Database unavailable"}},
)
def health_ready(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
        return {"status": "ready", "database": "connected"}
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable",
        )

# Request CRUD Routes (api.requests)

@app.post(
    "/requests",
    response_model=RequestResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Requests"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
    },
)
def create_request(
    payload: RequestCreate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_roles([Role.ADMIN, Role.MANAGER])),
):
    record = RequestRecord(
        owner_id=current_user.username,
        title=payload.title,
        description=payload.description,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return record


@app.get(
    "/requests",
    response_model=List[RequestResponse],
    tags=["Requests"],
    responses={401: {"model": ErrorResponse}},
)
def list_requests(
    limit: int = Query(10, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_owner),
):
    query = db.query(RequestRecord)
    if current_user.role == Role.VIEWER:
        query = query.filter(RequestRecord.owner_id == current_user.username)
    return (
        query.order_by(RequestRecord.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )


@app.get(
    "/requests/{request_id}",
    response_model=RequestResponse,
    tags=["Requests"],
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
def get_request(
    request_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_owner),
):
    query = db.query(RequestRecord).filter(RequestRecord.id == request_id)
    if current_user.role == Role.VIEWER:
        query = query.filter(RequestRecord.owner_id == current_user.username)
    record = query.first()
    if not record:
        raise HTTPException(status_code=404, detail="Request not found")
    return record


@app.delete(
    "/requests/{request_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["Requests"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
    },
)
def delete_request(
    request_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_roles([Role.ADMIN])),
):
    record = db.query(RequestRecord).filter(RequestRecord.id == request_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Request not found")
    db.delete(record)
    db.commit()
    return None


# Proxied Run Routes

@app.post(
    "/requests/{request_id}/runs",
    status_code=status.HTTP_202_ACCEPTED,
    tags=["Runs (Proxied)"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
)
async def start_request_run(
    request_id: uuid.UUID,
    file: UploadFile = File(..., description="CAD drawing image (PNG/JPEG)"),
    prompt: Optional[str] = Form(default=None, description="Optional override; defaults to request description"),
    idempotency_key: str = Header(..., description="Unique key for idempotent run creation"),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_roles([Role.ADMIN, Role.MANAGER])),
):
    record = db.query(RequestRecord).filter(RequestRecord.id == request_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Request not found")

    file_bytes = await file.read()
    correlation_id = str(uuid.uuid4())
    headers = {
        "X-Internal-Service-Key": INTERNAL_SERVICE_KEY,
        "X-Owner-ID": current_user.username,
        "Idempotency-Key": idempotency_key,
        "X-Correlation-ID": correlation_id,
    }
    files = {"file": (file.filename, file_bytes, file.content_type)}
    data = {
        "prompt": prompt or record.description,
        "request_id": str(record.id),
    }

    try:
        async with httpx.AsyncClient(timeout=300.0) as client:
            resp = await client.post(
                f"{ORCHESTRATOR_URL}/internal/runs",
                headers=headers,
                files=files,
                data=data,
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Orchestrator unavailable: {exc}",
        )

    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.text)
    return resp.json()


@app.get(
    "/runs/{run_id}",
    tags=["Runs (Proxied)"],
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
)
async def get_run_status(
    run_id: uuid.UUID,
    current_user: CurrentUser = Depends(get_current_owner),
):
    headers = {
        "X-Internal-Service-Key": INTERNAL_SERVICE_KEY,
        "X-Owner-ID": current_user.username,
        "X-Role": current_user.role.value,
    }
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(f"{ORCHESTRATOR_URL}/internal/runs/{run_id}", headers=headers)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=f"Orchestrator unavailable: {exc}")
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.text)
    return resp.json()


@app.get(
    "/runs/{run_id}/steps",
    tags=["Runs (Proxied)"],
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
)
async def get_run_steps(
    run_id: uuid.UUID,
    current_user: CurrentUser = Depends(get_current_owner),
):
    headers = {
        "X-Internal-Service-Key": INTERNAL_SERVICE_KEY,
        "X-Owner-ID": current_user.username,
        "X-Role": current_user.role.value,
    }
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(f"{ORCHESTRATOR_URL}/internal/runs/{run_id}/steps", headers=headers)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=f"Orchestrator unavailable: {exc}")
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.text)
    return resp.json()
