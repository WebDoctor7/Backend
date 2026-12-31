import json
import os
from typing import List, Literal, Optional

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, status
from pydantic import BaseModel, Field

OLLAMA_CHAT_URL = os.getenv("OLLAMA_URL", "http://localhost:11434/api/chat")
VISION_MODEL = os.getenv("VISION_MODEL", "moondream")
TEXT_MODEL = os.getenv("TEXT_MODEL", "qwen3.5:2b-q4_K_M")
INTERNAL_SERVICE_KEY = os.getenv("INTERNAL_SERVICE_KEY", "dev-internal-service-key")
MODEL_PROVIDER = os.getenv("MODEL_PROVIDER", "ollama").lower()  # "ollama" | "mock"


app = FastAPI(
    title="CAD/BOM Agent Service (Internal)",
    description="Stateless internal service isolating Ollama (moondream + qwen3.5:2b-q4_K_M).",
    version="2.0.0",
)



# Internal Service Auth Guard

def verify_internal_service(x_internal_service_key: Optional[str] = Header(default=None)):
    if not x_internal_service_key or x_internal_service_key != INTERNAL_SERVICE_KEY:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing internal service credentials",
        )


# Pydantic Schemas (Strict Contracts)

class AnalyzePromptRequest(BaseModel):
    prompt: str


class AnalyzePromptResponse(BaseModel):
    in_scope: bool
    summary: str
    category: str
    constraints: List[str] = Field(default_factory=list)
    missing_info: List[str] = Field(default_factory=list)
    correlation_id: Optional[str] = None


class VisionExtractRequest(BaseModel):
    image_base64: str
    instruction: str = (
        "Identify parts, labels, dimensions, BOM table items, points, and segments in this CAD drawing."
    )


class VisionExtractResponse(BaseModel):
    model_used: str
    extracted_data: str
    correlation_id: Optional[str] = None


class PlanRequest(BaseModel):
    prompt: str
    analysis: AnalyzePromptResponse
    revision_instructions: Optional[str] = None


class PlanResponse(BaseModel):
    category: str
    task_sequence: List[str]
    vision_instruction: str
    assumptions: List[str] = Field(default_factory=list)
    expected_outcome: str
    correlation_id: Optional[str] = None


class ReviewRequest(BaseModel):
    prompt: str
    analysis: AnalyzePromptResponse
    plan: PlanResponse
    vision_data: str


class ReviewResponse(BaseModel):
    decision: Literal["approve", "revise"]
    issues: List[str] = Field(default_factory=list)
    revision_instructions: Optional[str] = None
    deterministic_checks: List[str] = Field(default_factory=list)
    correlation_id: Optional[str] = None


# Ollama Helpers

async def call_ollama_json(system_prompt: str, user_prompt: str) -> dict:
    payload = {
        "model": TEXT_MODEL,
        "stream": False,
        "format": "json",
        "think": False,          # <-- Disables slow chain-of-thought reasoning
        "keep_alive": "10m",     # <-- Keeps model loaded between pipeline steps
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }

    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(OLLAMA_CHAT_URL, json=payload)
            resp.raise_for_status()
            content = resp.json()["message"]["content"]
            return json.loads(content)
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="Ollama text model timed out")
    except (httpx.HTTPError, KeyError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=502, detail=f"Invalid LLM response: {exc}")


async def call_ollama_vision(image_b64: str, instruction: str) -> str:
    payload = {
        "model": VISION_MODEL,
        "stream": False,
        "keep_alive": "10m",
        "messages": [
            {"role": "user", "content": instruction, "images": [image_b64]}
        ],
    }
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(OLLAMA_CHAT_URL, json=payload)
            resp.raise_for_status()
            return resp.json().get("message", {}).get("content", "").strip()
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="Moondream vision model timed out")
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Moondream call failed: {exc}")



def run_deterministic_bom_checks(prompt: str, vision_data: str) -> List[str]:
    checks = []
    if not vision_data.strip():
        checks.append("FAIL: No image data extracted from CAD drawing.")
    else:
        checks.append("PASS: Vision extraction returned non-empty CAD text.")
    if any(k in prompt.lower() for k in ["bom", "bill of materials", "tolerance"]):
        has_numbers = any(ch.isdigit() for ch in vision_data)
        checks.append(
            "PASS: Numeric dimensions/quantities detected in extracted data."
            if has_numbers
            else "WARN: BOM/tolerance requested, but no numeric values detected in vision output."
        )
    return checks


# Health Endpoints (Publicly checkable by Docker/Orchestrator)

@app.get("/health/live", tags=["Health"])
def health_live():
    return {"status": "alive", "service": "agent_service"}


@app.get("/health/ready", tags=["Health"])
async def health_ready():
    if MODEL_PROVIDER == "mock":
        return {"status": "ready", "provider": "mock"}
    base_url = OLLAMA_CHAT_URL.split("/api/")[0]
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{base_url}/api/tags")
            resp.raise_for_status()
        return {"status": "ready", "provider": "ollama", "ollama": "connected"}
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Ollama runtime unavailable",
        )



# Protected Internal Agent Endpoints

@app.post(
    "/agents/analyze-prompt",
    response_model=AnalyzePromptResponse,
    tags=["Agents"],
    dependencies=[Depends(verify_internal_service)],
)
async def analyze_prompt(
    payload: AnalyzePromptRequest,
    x_correlation_id: Optional[str] = Header(default=None),
):
    if MODEL_PROVIDER == "mock":
        lowe = payload.prompt.lower()
        if any(k in lowe for k in ["joke", "weather", "recipe", "missing"]):
            return AnalyzePromptResponse(
                in_scope=False,
                summary="Prompt is out of scope or missing CAD/BOM details.",
                category="out_of_scope",
                missing_info=["Specify which CAD part, dimension, or BOM field to validate."],
                correlation_id=x_correlation_id,
            )
        return AnalyzePromptResponse(
            in_scope=True,
            summary="Analyze attached CAD drawing and validate visible BOM details.",
            category="cad_bom_validation",
            constraints=["Read only visible labels and numeric dimensions"],
            missing_info=[],
            correlation_id=x_correlation_id,
        )

    if not payload.prompt.strip():
        return AnalyzePromptResponse(
            in_scope=False,
            summary="Empty prompt provided.",
            category="invalid",
            missing_info=["A CAD progress or BOM validation task description is required."],
            correlation_id=x_correlation_id,
        )

    system = (
        "You are Analyzer Agent A2 for a CAD drawing progress and BOM validation system. "
        "An image file IS already attached to this request even if you cannot see it and WILL be analyzed by the Moondream vision agent in the next step. "
        "Do NOT report missing files, missing attachments, or lack of visual context. "
        "Return ONLY valid JSON with keys: in_scope (bool), summary (str), category (str), "
        "constraints (list of str), missing_info (list of str). "
        "Set in_scope=true for any request to summarize, inspect, analyze, or validate the attached image/drawing/BOM. "
        "Only set in_scope=false if the prompt is clearly unrelated to analyzing the image (e.g., jokes, weather, coding)."
    )
    raw = await call_ollama_json(system, payload.prompt)
    raw["correlation_id"] = x_correlation_id
    return AnalyzePromptResponse(**raw)


@app.post(
    "/agents/extract-vision",
    response_model=VisionExtractResponse,
    tags=["Agents"],
    dependencies=[Depends(verify_internal_service)],
)
async def extract_vision(
    payload: VisionExtractRequest,
    x_correlation_id: Optional[str] = Header(default=None),
):
    if MODEL_PROVIDER == "mock":
        return VisionExtractResponse(
            model_used="mock-vision",
            extracted_data="Bracket Assembly A1: Hole diameter 12mm, thickness 5mm, QTY 2, Material Aluminum 6061.",
            correlation_id=x_correlation_id,
        )

    extracted = await call_ollama_vision(payload.image_base64, payload.instruction)
    if not extracted:
        # Fallback to a short, moondream-friendly prompt if the planned instruction returned empty
        fallback_prompt = "Describe this CAD drawing and list any visible labels, parts, or numbers."
        extracted = await call_ollama_vision(payload.image_base64, fallback_prompt)
    if not extracted:
        raise HTTPException(status_code=502, detail="Moondream returned empty output")
    return VisionExtractResponse(
        model_used=VISION_MODEL,
        extracted_data=extracted,
        correlation_id=x_correlation_id,
    )



@app.post(
    "/agents/plan",
    response_model=PlanResponse,
    tags=["Agents"],
    dependencies=[Depends(verify_internal_service)],
)
async def create_plan(
    payload: PlanRequest,
    x_correlation_id: Optional[str] = Header(default=None),
):
    if MODEL_PROVIDER == "mock":
        return PlanResponse(
            category=payload.analysis.category,
            task_sequence=[
                "Inspect CAD drawing title block and part labels",
                "Extract dimensions, tolerances, and BOM quantities",
                "Validate extracted values against request prompt",
            ],
            vision_instruction="List all part labels, dimensions in mm, and BOM quantities.",
            assumptions=["Drawing is legible and represents the latest revision"],
            expected_outcome="Structured list of CAD features and BOM quantities.",
            correlation_id=x_correlation_id,
        )

    system = (
        "You are the Planning Agent for CAD/BOM validation. "
        "An image file IS ALREADY attached. Do NOT create steps asking the user to upload or attach a file. "
        "Generate a short, direct vision_instruction telling Moondream exactly what text/numbers/labels to read. "
        "Return ONLY valid JSON with keys: category (str), task_sequence (list of str), "
        "vision_instruction (str - one short, direct prompt for the Moondream vision model), "
        "assumptions (list of str), expected_outcome (str)."
    )
    user_msg = json.dumps(
        {
            "prompt": payload.prompt,
            "analysis": payload.analysis.model_dump(),
            "revision_instructions": payload.revision_instructions,
        }
    )
    raw = await call_ollama_json(system, user_msg)
    raw["correlation_id"] = x_correlation_id
    return PlanResponse(**raw)


@app.post(
    "/agents/review",
    response_model=ReviewResponse,
    tags=["Agents"],
    dependencies=[Depends(verify_internal_service)],
)
async def review_result(
    payload: ReviewRequest,
    x_correlation_id: Optional[str] = Header(default=None),
):
    det_checks = run_deterministic_bom_checks(payload.prompt, payload.vision_data)
    if MODEL_PROVIDER == "mock":
        if "force_revise" in payload.prompt.lower() and not payload.plan.task_sequence[0].startswith("[REVISED]"):
            return ReviewResponse(
                decision="revise",
                issues=["Missing tolerance check in extracted BOM."],
                revision_instructions="Explicitly verify tolerance values.",
                deterministic_checks=det_checks,
                correlation_id=x_correlation_id,
            )
        return ReviewResponse(
            decision="approve",
            issues=[],
            revision_instructions=None,
            deterministic_checks=det_checks,
            correlation_id=x_correlation_id,
        )

    det_checks = run_deterministic_bom_checks(payload.prompt, payload.vision_data)
    system = (
        "You are the Review Agent for CAD/BOM validation. Compare the extracted vision data "
        "against the original prompt, analysis, and plan. "
        "An image file IS ALREADY attached and was processed by Moondream. Do NOT penalize the analysis for not seeing the image directly. "
        "Return ONLY valid JSON with keys: decision ('approve' or 'revise'), "
        "issues (list of str), revision_instructions (str or null)."
    )
    user_msg = json.dumps(
        {
            "prompt": payload.prompt,
            "analysis": payload.analysis.model_dump(),
            "plan": payload.plan.model_dump(),
            "vision_data": payload.vision_data,
            "deterministic_checks": det_checks,
        }
    )
    raw = await call_ollama_json(system, user_msg)
    raw["deterministic_checks"] = det_checks
    raw["correlation_id"] = x_correlation_id
    return ReviewResponse(**raw)
