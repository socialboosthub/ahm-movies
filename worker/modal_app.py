# Health verification enabled in the deployment workflow.
# Redeploy marker: refresh Modal containers after R2 secret rotation.
# Redeploy marker: restart worker after recap visual-matching pipeline changes.
# Redeploy to expose complete worker-side processing errors in Modal logs.
"""Modal deployment for AHM Movies.

The HTTP API handles uploads/status requests. Each movie is processed by a separate
Modal function invocation so long-running FFmpeg/transcription work does not depend
on the lifetime of an HTTP response or FastAPI BackgroundTasks.
"""
from pathlib import Path
import asyncio
import traceback
import time
import uuid
import modal

WORKER_DIR = Path(__file__).resolve().parent

worker_image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("ffmpeg", "fonts-dejavu-core", "libgomp1", "espeak-ng")
    .pip_install_from_requirements(str(WORKER_DIR / "requirements.txt"))
    .add_local_file(
        str(WORKER_DIR / "movie_api.py"),
        remote_path="/root/movie_api.py",
    )
)

# Keep the API container small and fast to cold-start; heavy movie libraries
# (Whisper, FFmpeg and Edge TTS) are installed only in the processing image.
api_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install(
        "fastapi==0.115.14",
        "uvicorn[standard]==0.34.3",
        "boto3==1.38.46",
        "httpx==0.28.1",
        "requests==2.32.4",
        "python-multipart==0.0.20",
    )
    .add_local_file(
        str(WORKER_DIR / "movie_api.py"),
        remote_path="/root/movie_api.py",
    )
)

# Separate long-running visual inspection from the short HTTP request lifecycle.
app = modal.App("ahm-movies-worker")
worker_secrets = [modal.Secret.from_name("ahm-movies-secrets")]


@app.function(
    image=worker_image,
    secrets=worker_secrets,
    cpu=1,
    memory=4096,
    timeout=86400,
    max_containers=4,
)
def process_movie(job_id: str, payload: dict):
    """Run one movie recap independently of the web API container."""
    from movie_api import load_job, process

    # Rehydrate the queued job from R2 into this fresh function container.
    if load_job(job_id) is None:
        raise RuntimeError(f"Queued job {job_id} was not found in persistent storage.")
    asyncio.run(process(job_id, payload))



@app.function(
    image=worker_image,
    secrets=worker_secrets,
    cpu=4,
    memory=16384,
    timeout=3600,
    max_containers=1,
)
def create_movie_contact_sheet(job_id: str):
    """Inspect a stored movie in the background without routing video through Vercel."""
    from movie_api import build_contact_sheet
    return build_contact_sheet(job_id)


@app.function(
    image=worker_image,
    secrets=worker_secrets,
    cpu=1,
    memory=1024,
    timeout=300,
)
def get_movie_contact_sheet_url(job_id: str):
    """Return a short-lived read URL for an already generated diagnostic image."""
    import json
    import os
    from movie_api import store

    client = store()
    bucket = os.environ["R2_BUCKET"]
    state_obj = client.get_object(
        Bucket=bucket,
        Key=f"diagnostics/{job_id}/status.json",
    )
    state = json.loads(state_obj["Body"].read().decode("utf-8"))
    if state.get("status") != "completed" or not state.get("contact_sheet_key"):
        return {"ok": False, "status": state.get("status", "missing"), "job_id": job_id}
    url = client.generate_presigned_url(
        "get_object",
        Params={"Bucket": bucket, "Key": state["contact_sheet_key"], "ResponseContentType": "image/jpeg"},
        ExpiresIn=1800,
    )
    return {"ok": True, "job_id": job_id, "duration_seconds": state.get("duration_seconds"), "frames_sampled": state.get("frames_sampled"), "download_url": url, "expires_in_seconds": 1800}


@app.function(
    image=api_image,
    secrets=worker_secrets,
    cpu=1,
    memory=2048,
    timeout=300,
    max_containers=4,
)
def get_movie_story_review(job_id: str):
    """Export saved recap script and visual timeline for review."""
    from movie_api import load_job
    job = load_job(job_id, refresh=True)
    if not job:
        raise RuntimeError("Movie job not found.")
    return {
        "job_id": job_id,
        "status": job.get("status"),
        "stage": job.get("stage"),
        "progress": job.get("progress"),
        "error": job.get("error"),
        "episodes": job.get("episodes"),
        "detected_language": job.get("detected_language"),
        "transcript_segments": job.get("transcript_segments"),
        "recap_script": job.get("recap_script"),
        "visual_timeline": job.get("visual_timeline"),
        "visual_diagnostics": job.get("visual_diagnostics"),
    }


@app.function(
    image=api_image,
    secrets=worker_secrets,
    cpu=1,
    memory=2048,
    timeout=3600,
    startup_timeout=300,
    scaledown_window=120,
)
@modal.concurrent(max_inputs=20)
@modal.asgi_app()
def fastapi_app():
    # Keep a tiny health responder independent from movie_api imports. The previous
    # health checks hung while the API container initialized, so this dispatcher
    # loads the full routes only when an actual API path is requested.
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse

    health_app = FastAPI(title="AHM Movies Worker Health")

    @health_app.get("/")
    @health_app.get("/health")
    async def health():
        os = __import__("os")
        required = ["R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET", "RECAP_WORKER_TOKEN"]
        configured = all(os.getenv(key, "").strip() for key in required)
        storage_reachable = False
        storage_error = None
        if configured:
            try:
                # A health check must verify credentials and the actual bucket,
                # not only that environment variables exist.
                from movie_api import store
                store().head_bucket(Bucket=os.environ["R2_BUCKET"])
                storage_reachable = True
            except Exception as exc:
                storage_error = f"{type(exc).__name__}: {str(exc)[:180]}"
                print("AHM_HEALTH_R2_PROBE_FAILED", storage_error, flush=True)
        healthy = configured and storage_reachable
        return JSONResponse({
            "ok": healthy,
            "service": "ahm-movies-worker",
            "storage_configured": all(os.getenv(key, "").strip() for key in required[:4]),
            "storage_reachable": storage_reachable,
            "storage_error": storage_error,
            "worker_token_configured": bool(os.getenv("RECAP_WORKER_TOKEN", "").strip()),
            "llm_configured": bool(os.getenv("GROQ_API_KEY", "").strip()),
        }, status_code=200 if healthy else 503)

    api_holder = {"app": None}

    async def dispatch(scope, receive, send):
        if scope.get("type") == "http" and scope.get("path") in ("/", "/health"):
            await health_app(scope, receive, send)
            return
        if api_holder["app"] is None:
            try:
                from movie_api import app as api
                api.state.dispatch_job = lambda job_id, payload: process_movie.spawn(job_id, payload)
                api.state.dispatch_diagnostic = lambda job_id: create_movie_contact_sheet.spawn(job_id)
                api_holder["app"] = api
                print("AHM_API_LAZY_IMPORT_READY", flush=True)
            except Exception as exc:
                print("AHM_API_LAZY_IMPORT_FAILED", type(exc).__name__, str(exc)[:1500], flush=True)
                traceback.print_exc()
                from fastapi.responses import JSONResponse
                response = JSONResponse({"ok": False, "error": "Worker API initialization failed", "detail": f"{type(exc).__name__}: {str(exc)[:1000]}"}, status_code=503)
                await response(scope, receive, send)
                return
        await api_holder["app"](scope, receive, send)

    return dispatch


@app.function(
    image=worker_image,
    secrets=worker_secrets,
    cpu=1,
    memory=2048,
    timeout=300,
)
def start_fresh_staging_recap(source_job_id: str):
    """Create a NEW staging job from an existing upload without altering its original job."""
    from movie_api import load_job, save_job
    source = load_job(source_job_id, refresh=True)
    if not source:
        raise RuntimeError("Source movie job was not found in R2.")
    payload = source.get("payload")
    if not isinstance(payload, dict) or not (payload.get("object_key") or payload.get("segment_keys")):
        raise RuntimeError("Source job does not contain reusable original upload keys.")
    new_job_id = uuid.uuid4().hex
    fresh = {
        "id": new_job_id,
        "status": "queued",
        "stage": "Fresh staging recap queued from existing original upload",
        "progress": 0,
        "created_at": time.time(),
        "payload": payload,
        "source_job_id": source_job_id,
    }
    save_job(new_job_id, fresh)
    call = process_movie.spawn(new_job_id, payload)
    return {
        "ok": True,
        "source_job_id": source_job_id,
        "new_job_id": new_job_id,
        "modal_call_id": getattr(call, "object_id", None),
        "status": "queued",
        "staging_only": True,
    }
