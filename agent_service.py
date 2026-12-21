import os
from typing import Optional
import httpx
from fastapi import FastAPI, Header, HTTPException, status
from pydantic import BaseModel, Field

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434/api/chat")
VISION_MODEL = os.getenv("VISION_MODEL", "moondream")

app = FastAPI(title="Vision Agent Service", version="1.0.0")


class VisionAgentRequest(BaseModel):
    image_base64: str = Field(..., description="Base64-encoded image string")
    instruction: str = Field(
        default="Extract all visible text accurately and briefly describe what the image shows.",
        description="Task prompt for the vision agent",
    )


class VisionAgentResponse(BaseModel):
    model_used: str
    content: str
    correlation_id: Optional[str] = None


@app.get("/health/live", tags=["Health"])
def health_live():
    return {"status": "alive", "service": "agent_service"}


@app.post("/agents/image-to-text", response_model=VisionAgentResponse, tags=["Agents"])
async def run_image_to_text_agent(
    payload: VisionAgentRequest,
    x_correlation_id: Optional[str] = Header(default=None),
):
    """
    Stateless Image-to-Text Agent backed by local Ollama.
    """
    ollama_payload = {
        "model": VISION_MODEL,
        "stream": False,
        "messages": [
            {
                "role": "user",
                "content": payload.instruction,
                "images": [payload.image_base64],
            }
        ],
    }

    try:
        # Explicit timeout because local inference can take several seconds
        async with httpx.AsyncClient(timeout=120.0) as client:
            response = await client.post(OLLAMA_URL, json=ollama_payload)
            response.raise_for_status()
            data = response.json()
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Local Ollama model timed out.",
        )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to reach Ollama at {OLLAMA_URL}: {exc}",
        )

    extracted_text = data.get("message", {}).get("content", "").strip()
    if not extracted_text:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Ollama returned an empty response.",
        )

    return VisionAgentResponse(
        model_used=VISION_MODEL,
        content=extracted_text,
        correlation_id=x_correlation_id,
    )
