from datetime import datetime, timedelta, timezone
import os
from typing import List
import uuid

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
import jwt
from jwt.exceptions import InvalidTokenError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Column, DateTime, String, Text, create_engine, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Session, declarative_base, sessionmaker


# Environment and keys

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg://postgres:postgres@localhost:5432/agent_system",
) # Docker postgres container
JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "dev-secret-change-in-production")
JWT_ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

# Demo users
DEMO_USERS = {
    "abc": "abc",
    "123": "123",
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


# Pydantic Contracts (Requests, Responses, OAuth2 Token, Error Schema)

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class RequestCreate(BaseModel):
    title: str = Field(
        ...,
        min_length=3,
        max_length=255,
        examples=["Customer Refund Plan"],
    )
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


# Dependencies: Database Session & OAuth2 Bearer Verification

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# Configures OpenAPI /docs to display the OAuth2 "Authorize" button
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/token")


def create_access_token(owner_id: str) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    payload = {"sub": owner_id, "exp": expire}
    return jwt.encode(payload, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)


def get_current_owner(token: str = Depends(oauth2_scheme)) -> str:
#    Validates the Bearer JWT and extracts the verified owner identity ('sub').

    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate bearer credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
        owner_id: str | None = payload.get("sub")
        if not owner_id:
            raise credentials_exception
        return owner_id
    except InvalidTokenError:
        raise credentials_exception



# FastAPI Application & Routes

app = FastAPI(
    title="Request API Service",
    description="Public entry point with OAuth2 Bearer authentication.",
    version="1.0.0",
)


@app.post("/auth/token", response_model=TokenResponse, tags=["Authentication"])
def login_for_demo_token(form_data: OAuth2PasswordRequestForm = Depends()):
    """
    Issues a Bearer JWT for demo users (`abc` / `abc` or `123` / `123`).
    """
    expected_password = DEMO_USERS.get(form_data.username)
    if not expected_password or form_data.password != expected_password:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = create_access_token(owner_id=form_data.username)
    return TokenResponse(access_token=token)


@app.get("/health/live", tags=["Health"])
def health_live():
    return {"status": "alive"}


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


@app.post(
    "/requests",
    response_model=RequestResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Requests"],
    responses={401: {"model": ErrorResponse, "description": "Unauthorized"}},
)
def create_request(
    payload: RequestCreate,
    db: Session = Depends(get_db),
    owner_id: str = Depends(get_current_owner),
):
    """Validate and save a request bound to the authenticated token's owner_id."""
    record = RequestRecord(
        owner_id=owner_id,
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
    owner_id: str = Depends(get_current_owner),
):
    """List only the authenticated caller's requests with pagination."""
    return (
        db.query(RequestRecord)
        .filter(RequestRecord.owner_id == owner_id)
        .order_by(RequestRecord.created_at.desc())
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
        404: {"model": ErrorResponse, "description": "Request not found or unowned"},
    },
)
def get_request(
    request_id: uuid.UUID,
    db: Session = Depends(get_db),
    owner_id: str = Depends(get_current_owner),
):
    """Return an owned request, otherwise 404 (prevents leaking existence of other users' IDs)."""
    record = (
        db.query(RequestRecord)
        .filter(RequestRecord.id == request_id, RequestRecord.owner_id == owner_id)
        .first()
    )
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found",
        )
    return record
