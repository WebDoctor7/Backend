from datetime import datetime, timezone
from typing import List
import uuid

from fastapi import Depends, FastAPI, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Column, DateTime, String, Text, create_engine, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Session, declarative_base, sessionmaker



# Database Configuration(PostgreSQL)

DATABASE_URL = "postgresql://postgres:postgres@localhost:5432/agent_system"

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

# Default owner used while testing without authentication
DEFAULT_OWNER_ID = "local-dev-user"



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


# 'api' schema and tables on startup
with engine.begin() as conn:
    conn.execute(text("CREATE SCHEMA IF NOT EXISTS api;"))
Base.metadata.create_all(bind=engine)



# Pydantic Request & Response Contracts

class RequestCreate(BaseModel):
    title: str = Field(..., min_length=3, max_length=255, examples=["Customer Refund Plan"])
    description: str = Field(
        ...,
        min_length=5,
        examples=["Prepare a plan for handling customer refund requests."],
    )


class RequestResponse(BaseModel):
    id: uuid.UUID
    owner_id: str
    title: str
    description: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# Database Session Dependency

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# 5. FastAPI Application & Routes

app = FastAPI(title="Request API Service (No Auth)", version="1.0.0")


@app.get("/health/ready", tags=["Health"])
def health_ready(db: Session = Depends(get_db)):
    """PostgreSQL connectivity is Active"""
    try:
        db.execute(text("SELECT 1"))
        return {"status": "ready", "database": "connected"}
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database unavailable: {exc}",
        )


@app.post(
    "/requests",
    response_model=RequestResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Requests"],
)
def create_request(
    payload: RequestCreate,
    db: Session = Depends(get_db),
):
    """Validate and save a request directly to PostgreSQL."""
    record = RequestRecord(
        owner_id=DEFAULT_OWNER_ID,
        title=payload.title,
        description=payload.description,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return record


@app.get("/requests", response_model=List[RequestResponse], tags=["Requests"])
def list_requests(
    limit: int = Query(10, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    """List saved requests"""
    return (
        db.query(RequestRecord)
        .order_by(RequestRecord.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )


@app.get("/requests/{request_id}", response_model=RequestResponse, tags=["Requests"])
def get_request(
    request_id: uuid.UUID,
    db: Session = Depends(get_db),
):
    """Return a specific request by UUID, or 404 if not found."""
    record = db.query(RequestRecord).filter(RequestRecord.id == request_id).first()
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found",
        )
    return record