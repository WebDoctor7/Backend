from datetime import datetime, timedelta, timezone
from enum import Enum
import os
from typing import Dict, List
import uuid

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
import jwt
from jwt.exceptions import InvalidTokenError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Column, DateTime, String, Text, create_engine, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Session, declarative_base, sessionmaker

# ---------------------------------------------------------------------------
# 1. Configuration
# ---------------------------------------------------------------------------
DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg://postgres:postgres@localhost:5432/agent_system",
)
JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "dev-secret-change-in-production")
JWT_ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


# ---------------------------------------------------------------------------
# 2. RBAC Roles & Demo Users
# ---------------------------------------------------------------------------
class Role(str, Enum):
    ADMIN = "admin"       # Full access: read all, create, delete
    MANAGER = "manager"   # Slightly lower: read all, create (no delete)
    VIEWER = "viewer"     # Very low: read own only (no create, no delete)


# 4 demo users mapped to password and role
DEMO_USERS: Dict[str, dict] = {
    "admin": {"password": "admin123", "role": Role.ADMIN},
    "manager": {"password": "manager123", "role": Role.MANAGER},
    "viewer1": {"password": "viewer123", "role": Role.VIEWER},
    "viewer2": {"password": "viewer123", "role": Role.VIEWER},
}


# ---------------------------------------------------------------------------
# 3. SQLAlchemy Model (Schema: api, Table: requests)
# ---------------------------------------------------------------------------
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


# ---------------------------------------------------------------------------
# 4. Pydantic Contracts
# ---------------------------------------------------------------------------
class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: Role


class CurrentUser(BaseModel):
    username: str
    role: Role


class RequestCreate(BaseModel):
    title: str = Field(..., min_length=3, max_length=255, examples=["Customer Refund Plan"])
    description: str = Field(
        ...,
        min_length=5,
        max_length=5000,
        examples=["Prepare a plan for handling customer refund requests."],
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


# ---------------------------------------------------------------------------
# 5. Dependencies: DB, Auth & RBAC Guard
# ---------------------------------------------------------------------------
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


def get_current_user(token: str = Depends(oauth2_scheme)) -> CurrentUser:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate bearer credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
        username: str | None = payload.get("sub")
        role_str: str | None = payload.get("role")
        if not username or not role_str:
            raise credentials_exception
        return CurrentUser(username=username, role=Role(role_str))
    except (InvalidTokenError, ValueError):
        raise credentials_exception


def require_roles(allowed_roles: List[Role]):
    """Dependency factory that enforces RBAC and returns 403 Forbidden if unauthorized."""
    def role_checker(current_user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if current_user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{current_user.role.value}' does not have permission for this action",
            )
        return current_user
    return role_checker


# ---------------------------------------------------------------------------
# 6. FastAPI Application & Routes
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Request API Service (OAuth2 + RBAC)",
    description="Public entry point with Bearer JWT authentication and 4-user Role-Based Access Control.",
    version="1.1.0",
)


@app.post("/auth/token", response_model=TokenResponse, tags=["Authentication"])
def login_for_demo_token(form_data: OAuth2PasswordRequestForm = Depends()):
    """
    Issues a Bearer JWT containing username (`sub`) and `role`.
    Demo accounts: `admin/admin123`, `manager/manager123`, `viewer1/viewer123`, `viewer2/viewer123`.
    """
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
    return {"status": "alive"}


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
    "/requests",
    response_model=RequestResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Requests"],
    responses={
        401: {"model": ErrorResponse, "description": "Unauthorized"},
        403: {"model": ErrorResponse, "description": "Forbidden (viewers cannot create)"},
    },
)
def create_request(
    payload: RequestCreate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_roles([Role.ADMIN, Role.MANAGER])),
):
    """Allowed: `admin`, `manager`. Denied (403): `viewer1`, `viewer2`."""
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
    responses={401: {"model": ErrorResponse, "description": "Unauthorized"}},
)
def list_requests(
    limit: int = Query(10, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
):
    """
    `admin` & `manager`: see all requests.
    `viewer1` & `viewer2`: see only their own requests.
    """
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
    responses={
        401: {"model": ErrorResponse, "description": "Unauthorized"},
        404: {"model": ErrorResponse, "description": "Request not found or not owned"},
    },
)
def get_request(
    request_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
):
    """
    `admin` & `manager`: can fetch any request by ID.
    `viewer1` & `viewer2`: can only fetch their own request (404 otherwise).
    """
    query = db.query(RequestRecord).filter(RequestRecord.id == request_id)
    if current_user.role == Role.VIEWER:
        query = query.filter(RequestRecord.owner_id == current_user.username)
    record = query.first()
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found",
        )
    return record


@app.delete(
    "/requests/{request_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["Requests"],
    responses={
        401: {"model": ErrorResponse, "description": "Unauthorized"},
        403: {"model": ErrorResponse, "description": "Forbidden (admin only)"},
        404: {"model": ErrorResponse, "description": "Request not found"},
    },
)
def delete_request(
    request_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_roles([Role.ADMIN])),
):
    """Allowed: `admin` only. Denied (403): `manager`, `viewer1`, `viewer2`."""
    record = db.query(RequestRecord).filter(RequestRecord.id == request_id).first()
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found",
        )
    db.delete(record)
    db.commit()
    return None
