import asyncio
import base64
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from typing import Any, Dict, Optional
import uuid

import httpx
from sqlalchemy import and_, or_

from orchestrator import SessionLocal, WorkflowJob, WorkflowRun, WorkflowStep

AGENT_BASE_URL = os.getenv("AGENT_BASE_URL", "http://127.0.0.1:8002")
INTERNAL_SERVICE_KEY = os.getenv("INTERNAL_SERVICE_KEY", "dev-internal-service-key")
LEASE_SECONDS = int(os.getenv("LEASE_SECONDS", "180"))
POLL_INTERVAL = float(os.getenv("POLL_INTERVAL", "2.0"))
MAX_ATTEMPTS = 3


def claim_next_job() -> Optional[Dict[str, Any]]:
    """Short transaction using FOR UPDATE SKIP LOCKED to safely claim one job."""
    now = datetime.now(timezone.utc)
    lease_token = uuid.uuid4()
    lease_until = now + timedelta(seconds=LEASE_SECONDS)

    with SessionLocal() as db:
        job = (
            db.query(WorkflowJob)
            .filter(
                or_(
                    and_(WorkflowJob.state == "queued", WorkflowJob.next_attempt_at <= now),
                    and_(WorkflowJob.state == "leased", WorkflowJob.lease_until < now),
                )
            )
            .order_by(WorkflowJob.next_attempt_at.asc())
            .with_for_update(skip_locked=True)
            .first()
        )
        if not job:
            return None

        job.state = "leased"
        job.lease_token = lease_token
        job.lease_until = lease_until
        job.attempt_count += 1

        run = db.query(WorkflowRun).filter(WorkflowRun.id == job.run_id).first()
        run.status = "running"
        run.updated_at = now
        snapshot = dict(run.input_snapshot)
        run_id = job.run_id
        job_id = job.id
        db.commit()

        return {
            "job_id": job_id,
            "run_id": run_id,
            "lease_token": lease_token,
            "snapshot": snapshot,
        }


def get_completed_step(run_id: uuid.UUID, role: str, iteration: int) -> Optional[Dict[str, Any]]:
    """Skip already completed steps on crash recovery."""
    with SessionLocal() as db:
        step = (
            db.query(WorkflowStep)
            .filter(
                WorkflowStep.run_id == run_id,
                WorkflowStep.role == role,
                WorkflowStep.iteration == iteration,
                WorkflowStep.status == "succeeded",
            )
            .first()
        )
        return step.output if step else None


def record_step(
    run_id: uuid.UUID,
    role: str,
    iteration: int,
    attempt: int,
    status_str: str,
    started: datetime,
    output: Optional[Dict[str, Any]] = None,
    error_code: Optional[str] = None,
):
    with SessionLocal() as db:
        db.add(
            WorkflowStep(
                run_id=run_id,
                role=role,
                iteration=iteration,
                attempt=attempt,
                status=status_str,
                output=output,
                error_code=error_code,
                started_at=started,
                finished_at=datetime.now(timezone.utc),
            )
        )
        db.commit()


def complete_job_with_token(
    job_id: uuid.UUID,
    run_id: uuid.UUID,
    lease_token: uuid.UUID,
    final_status: str,
    result: Optional[Dict[str, Any]],
):
    """Fencing check: only commit completion if this worker still holds the lease_token."""
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        updated = (
            db.query(WorkflowJob)
            .filter(WorkflowJob.id == job_id, WorkflowJob.lease_token == lease_token)
            .update(
                {
                    "state": "done" if final_status != "failed" else "failed",
                    "lease_until": None,
                }
            )
        )
        if updated == 0:
            print(f"[worker] Lost lease for job {job_id}; skipping conflicting write.")
            return

        run = db.query(WorkflowRun).filter(WorkflowRun.id == run_id).first()
        if run:
            run.status = final_status
            run.result = result
            run.updated_at = now
        db.commit()


async def call_agent_with_retry(
    run_id: uuid.UUID,
    role: str,
    endpoint: str,
    payload: Dict[str, Any],
    iteration: int,
    correlation_id: str,
) -> Dict[str, Any]:
    # 1. Resume check: skip if step already succeeded in a previous attempt/worker
    cached = get_completed_step(run_id, role, iteration)
    if cached is not None:
        print(f"[worker] Skipping completed step {role} (iter={iteration}) for run {run_id}")
        return cached

    headers = {
        "X-Correlation-ID": correlation_id,
        "X-Internal-Service-Key": INTERNAL_SERVICE_KEY,
    }
    url = f"{AGENT_BASE_URL}{endpoint}"
    last_error = "unknown"

    for attempt in range(1, MAX_ATTEMPTS + 1):
        started = datetime.now(timezone.utc)
        try:
            async with httpx.AsyncClient(timeout=180.0) as client:
                resp = await client.post(url, json=payload, headers=headers)
                resp.raise_for_status()
                data = resp.json()

            record_step(run_id, role, iteration, attempt, "succeeded", started, output=data)
            return data
        except httpx.HTTPError as exc:
            last_error = (
                f"{exc} | body={exc.response.text}"
                if isinstance(exc, httpx.HTTPStatusError)
                else str(exc)
            )
            record_step(
                run_id, role, iteration, attempt, "failed", started, error_code=type(exc).__name__
            )
            await asyncio.sleep(min(2 ** attempt, 8))

    raise RuntimeError(f"Step '{role}' failed after {MAX_ATTEMPTS} attempts: {last_error}")


async def process_job(claimed: Dict[str, Any]):
    job_id = claimed["job_id"]
    run_id = claimed["run_id"]
    lease_token = claimed["lease_token"]
    snapshot = claimed["snapshot"]
    prompt = snapshot["prompt"]
    image_path = snapshot["image_path"]
    correlation_id = snapshot.get("correlation_id", str(uuid.uuid4()))

    print(f"[worker] Processing run={run_id} job={job_id} corr={correlation_id}")

    try:
        analysis = await call_agent_with_retry(
            run_id, "analyzer_prompt", "/agents/analyze-prompt", {"prompt": prompt}, 1, correlation_id
        )
        if not analysis.get("in_scope", False):
            complete_job_with_token(job_id, run_id, lease_token, "needs_input", {"analysis": analysis})
            return

        image_b64 = base64.b64encode(Path(image_path).read_bytes()).decode("utf-8")

        revision_instructions: Optional[str] = None
        final_status = "needs_review"
        final_plan: Dict[str, Any] = {}
        final_vision: Dict[str, Any] = {}
        final_review: Dict[str, Any] = {}

        for iteration in (1, 2):
            final_plan = await call_agent_with_retry(
                run_id,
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
                run_id,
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
                run_id,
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

        result = {
            "analysis": analysis,
            "plan": final_plan,
            "vision_output": final_vision,
            "review": final_review,
        }
        complete_job_with_token(job_id, run_id, lease_token, final_status, result)
        print(f"[worker] Finished run={run_id} status={final_status}")

    except Exception as exc:
        print(f"[worker] Failed run={run_id}: {exc}")
        complete_job_with_token(job_id, run_id, lease_token, "failed", {"error": str(exc)})


async def main_loop():
    print("[worker] Durable CAD/BOM worker started (SKIP LOCKED + leases).")
    while True:
        claimed = claim_next_job()
        if claimed:
            await process_job(claimed)
        else:
            await asyncio.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    asyncio.run(main_loop())
