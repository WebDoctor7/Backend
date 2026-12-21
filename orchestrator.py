import base64
from io import BytesIO
import os
import uuid
import httpx
from fastapi import FastAPI, File, Form, HTTPException, UploadFile, status
from PIL import Image
from pydantic import BaseModel

AGENT_SERVICE_URL = os.getenv(
    "AGENT_SERVICE_URL", "http://127.0.0.1:8002/agents/image-to-text"
)
MAX_IMAGE_DIM = 1024  # Keeps payload small and inference fast
MAX_RETRIES = 2

app = FastAPI(title="Orchestrator Service", version="1.0.0")


class OrchestrationResult(BaseModel):
    run_id: str
    correlation_id: str
    status: str
    model_used: str
    extracted_text: str


def prepare_image_base64(raw_bytes: bytes) -> str:
    """Resizes oversized images and encodes them as base64 JPEG."""
    with Image.open(BytesIO(raw_bytes)) as img:
        img = img.convert("RGB")
        if max(img.size) > MAX_IMAGE_DIM:
            img.thumbnail((MAX_IMAGE_DIM, MAX_IMAGE_DIM), Image.Resampling.LANCZOS)
        buffer = BytesIO()
        img.save(buffer, format="JPEG", quality=85)
        return base64.b64encode(buffer.getvalue()).decode("utf-8")


@app.get("/health/live", tags=["Health"])
def health_live():
    return {"status": "alive", "service": "orchestrator"}


@app.post("/runs/image-to-text", response_model=OrchestrationResult, tags=["Orchestrator"])
async def orchestrate_image_to_text(
    file: UploadFile = File(..., description="Image file (PNG/JPEG)"),
    instruction: str = Form(
        default="Extract all text from this image accurately and summarize it briefly."
    ),
):
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Uploaded file must be an image (JPEG, PNG, etc.).",
        )

    raw_bytes = await file.read()
    try:
        image_b64 = prepare_image_base64(raw_bytes)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Could not parse uploaded image file.",
        )

    run_id = str(uuid.uuid4())
    correlation_id = str(uuid.uuid4())
    headers = {"X-Correlation-ID": correlation_id}
    agent_payload = {"image_base64": image_b64, "instruction": instruction}

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            async with httpx.AsyncClient(timeout=130.0) as client:
                resp = await client.post(
                    AGENT_SERVICE_URL,
                    json=agent_payload,
                    headers=headers,
                )
                resp.raise_for_status()
                agent_data = resp.json()

            return OrchestrationResult(
                run_id=run_id,
                correlation_id=correlation_id,
                status="succeeded",
                model_used=agent_data["model_used"],
                extracted_text=agent_data["content"],
            )
        except httpx.HTTPError as exc:
            last_error = str(exc)

    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=f"Agent Service failed after {MAX_RETRIES} attempts: {last_error}",
    )
