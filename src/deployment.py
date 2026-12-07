"""Flask application: upload a drawing, get a priced estimate.

Endpoints
---------
``GET  /``                             web UI
``GET  /health``                       service health
``GET  /api/markets``                  available rate markets
``POST /api/upload``                   direct multipart upload (local/self-hosted)
``POST /api/upload-url``               presigned R2 PUT URL for large uploads
``POST /api/analyse``                  analyse a PDF already uploaded to R2
``GET  /api/job/<job_id>``             job progress
``GET  /api/result/<job_id>``          full estimate payload
``GET  /api/download/<job_id>/<fmt>``  download the CSV or PDF report
``GET  /api/page/<job_id>/<page>``     annotated page image
"""

from __future__ import annotations

import logging
import os
import re
import threading
import traceback
import uuid
from pathlib import Path
from typing import Any

from flask import (
    Flask,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
)
from werkzeug.utils import secure_filename

from .config import get_config
from .pipeline import EstimationPipeline
from .pricing import load_markets as load_pricing_markets
from .rates import AVAILABLE_MARKETS, MARKET_LABELS
from .storage import R2Storage, StorageError

logger = logging.getLogger(__name__)

CFG = get_config()
CFG.ensure_dirs()

WEB_ROOT = CFG.root / "web"

# Vercel freezes the instance as soon as the HTTP response is sent, so a
# background worker thread would never finish. On that host the job runs
# inline and the result travels back with the upload response.
_SERVERLESS = bool(os.environ.get("VERCEL"))

# Vercel rejects request bodies above 4.5 MB before Flask ever runs, so cap
# the app-side limit too. The upload form reads this value and refuses the
# file client-side with a clear message instead of a platform 413.
_UPLOAD_LIMIT_MB = int(CFG.get("deployment.upload_limit_mb", 80))
_MAX_CONTENT_BYTES = _UPLOAD_LIMIT_MB * 1024 * 1024
if _SERVERLESS:
    _UPLOAD_LIMIT_MB = min(_UPLOAD_LIMIT_MB, 4)
    # Leave a little room for multipart boundaries and headers.
    _MAX_CONTENT_BYTES = 4_500_000

app = Flask(
    __name__,
    template_folder=str(WEB_ROOT / "templates"),
    static_folder=str(WEB_ROOT / "static"),
)
app.config["MAX_CONTENT_LENGTH"] = _MAX_CONTENT_BYTES
app.config["JSON_SORT_KEYS"] = False

UPLOAD_DIR = CFG.path("paths.uploads")
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

_jobs: dict[str, dict[str, Any]] = {}
_jobs_lock = threading.Lock()
_pipeline = EstimationPipeline(CFG)
STORAGE = R2Storage(CFG)

# Analyse one drawing at a time by default. A multi-page set already peaks near
# 600 MB, so running two concurrently is what actually takes the free tier down.
_MAX_CONCURRENT_JOBS = max(1, int(CFG.get("deployment.max_concurrent_jobs", 1)))
_job_slots = threading.Semaphore(_MAX_CONCURRENT_JOBS)


# --------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------- #
def _set_job(job_id: str, **fields: Any) -> None:
    with _jobs_lock:
        job = _jobs.setdefault(job_id, {"job_id": job_id})
        job.update(fields)


def _get_job(job_id: str) -> dict[str, Any] | None:
    with _jobs_lock:
        return _jobs.get(job_id)


# Display currencies exposed in the UI.  The market's own currency is the
# default; FX conversion is for display only.
DISPLAY_CURRENCIES = ["USD", "INR", "GBP", "AED"]


def _market_catalog() -> dict[str, str]:
    """Return ``{market_key: label}`` for legacy and JSON-backed markets."""
    catalog = {
        key: MARKET_LABELS.get(key, key.replace("_", " ").title())
        for key in AVAILABLE_MARKETS
    }
    catalog.update(
        {
            key: str(market.get("label") or key)
            for key, market in load_pricing_markets().items()
        }
    )
    return catalog


def _publish_outputs(job_id: str, output: Any) -> dict[str, Any]:
    """Upload reports and annotated pages to R2 so downloads bypass Vercel."""
    keys: dict[str, Any] = {}
    if not STORAGE.enabled:
        return keys

    def upload(path: str, content_type: str) -> str | None:
        try:
            key = STORAGE.output_key(job_id, Path(path).name)
            STORAGE.upload_file(path, key, content_type)
            return key
        except Exception as exc:
            logger.warning("Could not publish %s for job %s: %s", path, job_id, exc)
            return None

    if output.csv_path:
        key = upload(output.csv_path, "text/csv")
        if key:
            keys["csv_key"] = key
    if output.pdf_path:
        key = upload(output.pdf_path, "application/pdf")
        if key:
            keys["pdf_key"] = key

    for page in output.pages:
        annotated = page.get("annotated_path")
        original = page.get("image_path")
        if annotated and Path(annotated).exists():
            key = upload(annotated, "image/jpeg")
            if key:
                page["annotated_key"] = key
        elif original and Path(original).exists():
            key = upload(original, "image/jpeg")
            if key:
                page["image_key"] = key
    return keys


def _attach_storage_urls(job: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Add fresh presigned URLs so a result survives an instance recycle."""
    if not STORAGE.enabled:
        return payload
    try:
        if job.get("csv_key"):
            payload["csv_url"] = STORAGE.presign_download(
                job["csv_key"], filename=Path(job["csv_key"]).name
            )
        if job.get("pdf_key"):
            payload["pdf_url"] = STORAGE.presign_download(
                job["pdf_key"], filename=Path(job["pdf_key"]).name
            )
        for page in payload.get("pages", []) or []:
            key = page.get("annotated_key") or page.get("image_key")
            if key:
                page["image_url"] = STORAGE.presign_download(key)
    except Exception as exc:  # a download URL must not hide the result
        logger.warning("Could not presign storage URLs: %s", exc)
    return payload


def _job_response(job_id: str):
    """Return the same payload shape for direct and R2-backed uploads."""
    job = _get_job(job_id) or {}
    status = job.get("status", "queued")
    if status == "error":
        return jsonify({"error": job.get("error", "Analysis failed.")}), 500

    payload: dict[str, Any] = {
        "job_id": job_id,
        "status": status,
        "filename": job.get("filename"),
    }
    if status == "done":
        payload.update(
            {
                "result": job.get("result"),
                "pages": job.get("pages", []),
                "elapsed_seconds": job.get("elapsed"),
            }
        )
        _attach_storage_urls(job, payload)
        return jsonify(payload), 200

    payload["stage"] = job.get("stage", "")
    payload["progress"] = job.get("progress", 0.0)
    return jsonify(payload), 202


def _start_job(
    job_id: str,
    target: Path,
    scale_override: float | None,
    market: str | None,
    project_name: str,
    consent: bool,
    filename: str,
    display_currency: str | None = None,
):
    """Queue a job, or run it inline on Vercel where threads are frozen."""
    existing = _get_job(job_id)
    if existing and existing.get("status") in ("queued", "running", "done"):
        return _job_response(job_id)

    _set_job(
        job_id,
        status="queued",
        stage="Queued",
        progress=0.0,
        filename=filename,
        result=None,
        pages=None,
        csv_path=None,
        pdf_path=None,
        csv_key=None,
        pdf_key=None,
        manifest_path=None,
        elapsed=None,
        error=None,
        publish_error=None,
    )

    if _SERVERLESS:
        _run_job(job_id, target, scale_override, market, project_name, consent, display_currency)
        return _job_response(job_id)

    thread = threading.Thread(
        target=_run_job,
        args=(job_id, target, scale_override, market, project_name, consent, display_currency),
        daemon=True,
    )
    thread.start()
    return _job_response(job_id)


def _run_job(
    job_id: str,
    pdf_path: Path,
    scale_override: float | None,
    market: str | None,
    project_name: str,
    consent: bool = False,
    display_currency: str | None = None,
) -> None:
    acquired = False
    try:
        # Queue rather than run everything at once: concurrent jobs multiply
        # peak memory, and memory is the binding constraint on a small instance.
        _set_job(job_id, status="queued", stage="Waiting for a free worker", progress=0.0)
        _job_slots.acquire()
        acquired = True
        _set_job(job_id, status="running", stage="Starting", progress=0.0)

        def progress(stage: str, pct: float) -> None:
            _set_job(job_id, stage=stage, progress=round(pct, 3), status="running")

        output = _pipeline.run(
            pdf_path,
            job_id=job_id,
            upload_path=pdf_path,
            consent=consent,
            scale_override=scale_override,
            market=market,
            display_currency=display_currency,
            project_name=project_name,
            progress=progress,
        )
        published: dict[str, Any] = {}
        if STORAGE.enabled:
            try:
                published = _publish_outputs(job_id, output)
            except Exception as exc:
                # The estimate is still useful without downloadable reports.
                logger.warning("Could not publish job %s outputs to R2: %s", job_id, exc)
                published = {"publish_error": str(exc)}

        _set_job(
            job_id,
            status="done",
            stage="Done",
            progress=1.0,
            result=output.result.to_dict(),
            pages=output.pages,
            csv_path=output.csv_path,
            pdf_path=output.pdf_path,
            manifest_path=output.manifest_path,
            elapsed=output.elapsed,
            **published,
        )
        logger.info("Job %s completed", job_id)
    except MemoryError:
        # Python-level allocation failure. An OOM kill takes the whole process
        # down before we get here, so this is the recoverable half of the story.
        logger.exception("Job %s ran out of memory", job_id)
        _set_job(
            job_id,
            status="error",
            stage="Failed",
            error=(
                "This server ran out of memory analysing the drawing. Try a PDF "
                "with fewer pages, or lower the render resolution "
                "(CAE_MAX_RENDER_DIMENSION). Large multi-page sets are better run "
                "locally with python main.py --serve."
            ),
        )
    except Exception as exc:
        logger.error("Job %s failed: %s", job_id, exc)
        logger.debug(traceback.format_exc())
        _set_job(job_id, status="error", stage="Failed", error=str(exc))
    finally:
        if acquired:
            _job_slots.release()


# --------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------- #
@app.get("/")
def index():
    storage_ready = STORAGE.enabled
    return render_template(
        "index.html",
        markets=_market_catalog(),
        default_market=CFG.get("rates.market", "india_urban"),
        default_scale=CFG.get("scale.default", 100),
        currency=CFG.get("rates.currency_symbol", "₹"),
        display_currencies=DISPLAY_CURRENCIES,
        upload_limit=STORAGE.max_upload_mb if storage_ready else _UPLOAD_LIMIT_MB,
        storage_mode="r2" if storage_ready else "direct",
        version=CFG.get("project.version", "2.0.0"),
    )


@app.get("/health")
def health():
    return jsonify(
        {
            "status": "ok",
            "version": CFG.get("project.version", "2.0.0"),
            "yolo_available": _pipeline.detector.yolo_available,
            "storage": "r2" if STORAGE.enabled else "local",
            "jobs": len(_jobs),
        }
    )


@app.get("/api/markets")
def markets():
    catalog = _market_catalog()
    return jsonify(
        {
            "markets": list(catalog),
            "labels": catalog,
            "default": CFG.get("rates.market"),
        }
    )


@app.post("/api/upload")
def upload():
    if "pdf" not in request.files:
        return jsonify({"error": "No PDF file was uploaded."}), 400

    file = request.files["pdf"]
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        return jsonify({"error": "Only PDF drawings are supported."}), 400

    filename = secure_filename(file.filename)
    if not filename:
        return jsonify({"error": "Invalid file name."}), 400

    job_id = uuid.uuid4().hex[:12]
    target = UPLOAD_DIR / f"{job_id}_{filename}"
    file.save(str(target))

    try:
        scale_override = float(request.form.get("scale") or 0) or None
    except ValueError:
        scale_override = None
    market = request.form.get("market") or None
    display_currency = (request.form.get("display_currency") or "").strip().upper() or None
    project_name = (request.form.get("project_name") or "").strip()
    consent = (request.form.get("consent") or "").strip().lower() in ("1", "true", "yes", "on")

    return _start_job(
        job_id,
        target,
        scale_override,
        market,
        project_name,
        consent,
        filename,
        display_currency,
    )


@app.post("/api/upload-url")
def upload_url():
    """Return a presigned R2 PUT URL for a large PDF.

    The browser sends the file straight to R2, so the Vercel 4.5 MB request
    body limit never applies. The returned ``job_id`` and ``key`` are passed
    back to ``/api/analyse`` once the upload finishes.
    """
    if not STORAGE.enabled:
        return (
            jsonify(
                {
                    "error": (
                        "Cloudflare R2 is not configured. Set R2_BUCKET, "
                        "R2_ENDPOINT, R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY."
                    )
                }
            ),
            501,
        )

    data = request.get_json(silent=True) or {}
    filename = secure_filename(str(data.get("filename") or ""))
    try:
        size = int(data.get("size") or 0)
    except (TypeError, ValueError):
        size = 0

    if not filename or not filename.lower().endswith(".pdf"):
        return jsonify({"error": "Only PDF drawings are supported."}), 400
    if size <= 0:
        return jsonify({"error": "The uploaded file is empty."}), 400
    if size > STORAGE.max_upload_bytes:
        return (
            jsonify(
                {
                    "error": (
                        f"File is too large. This deployment accepts PDFs up to "
                        f"{STORAGE.max_upload_mb} MB."
                    )
                }
            ),
            413,
        )

    job_id = uuid.uuid4().hex[:12]
    key = STORAGE.upload_key(job_id, filename)
    try:
        url = STORAGE.presign_upload(key)
    except StorageError as exc:
        return jsonify({"error": str(exc)}), 503
    except Exception as exc:
        logger.exception("Could not presign R2 upload for %s", filename)
        return jsonify({"error": f"Could not prepare the R2 upload: {exc}"}), 502

    return jsonify(
        {
            "job_id": job_id,
            "key": key,
            "upload_url": url,
            "expires_in": STORAGE.upload_ttl,
            "max_bytes": STORAGE.max_upload_bytes,
        }
    )


@app.post("/api/analyse")
def analyse_upload():
    """Download a PDF from R2 and run the estimation pipeline."""
    if not STORAGE.enabled:
        return jsonify({"error": "Cloudflare R2 is not configured."}), 501

    data = request.get_json(silent=True) or {}
    job_id = str(data.get("job_id") or "").strip()
    key = str(data.get("key") or "").strip()
    if not job_id or not key:
        return jsonify({"error": "Missing job_id or object key."}), 400
    if not re.fullmatch(r"[a-f0-9]{12}", job_id):
        return jsonify({"error": "Invalid job id."}), 400
    if not key.startswith(STORAGE.upload_prefix(job_id)):
        return jsonify({"error": "Invalid object key for this job."}), 400

    # A retry should return the running/finished job instead of downloading
    # the object again (it is deleted after a successful download).
    existing = _get_job(job_id)
    if existing and existing.get("status") in ("queued", "running", "done"):
        return _job_response(job_id)

    try:
        meta = STORAGE.head(key)
    except StorageError as exc:
        return jsonify({"error": str(exc)}), 503
    except Exception as exc:
        logger.exception("Could not inspect R2 object %s", key)
        return jsonify({"error": f"Could not read the uploaded PDF: {exc}"}), 502

    if meta is None:
        return jsonify({"error": "The uploaded PDF was not found in R2."}), 404
    size = int(meta.get("ContentLength", 0) or 0)
    if size <= 0:
        return jsonify({"error": "The uploaded PDF is empty."}), 400
    if size > STORAGE.max_upload_bytes:
        STORAGE.delete(key)
        return (
            jsonify(
                {
                    "error": (
                        f"File is too large. This deployment accepts PDFs up to "
                        f"{STORAGE.max_upload_mb} MB."
                    )
                }
            ),
            413,
        )

    filename = secure_filename(Path(key).name) or "drawing.pdf"
    target = UPLOAD_DIR / f"{job_id}_{filename}"
    try:
        STORAGE.download_to(key, target)
    except Exception as exc:
        # Keep the object so a transient download failure can be retried.
        logger.exception("Could not download R2 object %s", key)
        return jsonify({"error": f"Could not download the uploaded PDF: {exc}"}), 502

    # The local copy is what the pipeline reads; do not keep a second copy.
    STORAGE.delete(key)

    try:
        scale_override = float(data.get("scale") or 0) or None
    except (TypeError, ValueError):
        scale_override = None
    market = data.get("market") or None
    display_currency = str(data.get("display_currency") or "").strip().upper() or None
    project_name = (data.get("project_name") or "").strip()
    consent_raw = data.get("consent")
    consent = consent_raw is True or str(consent_raw).lower() in ("1", "true", "yes", "on")

    return _start_job(
        job_id,
        target,
        scale_override,
        market,
        project_name,
        consent,
        filename,
        display_currency,
    )


@app.get("/api/job/<job_id>")
def job_status(job_id: str):
    job = _get_job(job_id)
    if job is None:
        return jsonify({"error": "Unknown job"}), 404
    payload = {
        "job_id": job_id,
        "status": job.get("status", "queued"),
        "stage": job.get("stage", ""),
        "progress": job.get("progress", 0.0),
    }
    if job.get("error"):
        payload["error"] = job["error"]
    return jsonify(payload)


@app.get("/api/result/<job_id>")
def job_result(job_id: str):
    job = _get_job(job_id)
    if job is None:
        return jsonify({"error": "Unknown job"}), 404
    if job.get("status") != "done":
        return jsonify({"status": job.get("status", "queued"), "progress": job.get("progress", 0.0)}), 202
    payload = {
        "result": job.get("result"),
        "pages": job.get("pages", []),
        "elapsed_seconds": job.get("elapsed"),
    }
    return jsonify(_attach_storage_urls(job, payload))


@app.get("/api/download/<job_id>/<fmt>")
def download(job_id: str, fmt: str):
    job = _get_job(job_id)
    if job is None:
        return jsonify({"error": "Unknown job"}), 404

    key_name = {"csv": "csv_key", "pdf": "pdf_key"}.get(fmt.lower())
    path_name = {"csv": "csv_path", "pdf": "pdf_path"}.get(fmt.lower())
    if key_name is None or path_name is None:
        return jsonify({"error": "Unknown format"}), 400

    stored_key = job.get(key_name)
    if STORAGE.enabled and stored_key:
        try:
            return redirect(
                STORAGE.presign_download(
                    stored_key,
                    filename=Path(stored_key).name,
                )
            )
        except Exception as exc:
            logger.warning("Could not presign %s download for %s: %s", fmt, job_id, exc)

    path = job.get(path_name)
    if not path or not Path(path).exists():
        return jsonify({"error": f"{fmt.upper()} report not available"}), 404
    return send_file(path, as_attachment=True, download_name=Path(path).name)


@app.get("/api/page/<job_id>/<int:page_no>")
def page_image(job_id: str, page_no: int):
    job = _get_job(job_id)
    if job is None:
        return jsonify({"error": "Unknown job"}), 404
    for page in job.get("pages", []):
        if page.get("index") == page_no:
            stored_key = page.get("annotated_key") or page.get("image_key")
            if STORAGE.enabled and stored_key:
                try:
                    return redirect(STORAGE.presign_download(stored_key))
                except Exception as exc:
                    logger.warning("Could not presign page image for %s: %s", job_id, exc)
            annotated = page.get("annotated_path")
            if annotated and Path(annotated).exists():
                return send_file(annotated, mimetype="image/jpeg")
            original = page.get("image_path")
            if original and Path(original).exists():
                return send_file(original, mimetype="image/jpeg")
    return jsonify({"error": "Page not found"}), 404


@app.errorhandler(413)
def too_large(_error):
    return jsonify({"error": f"File is too large. Maximum upload size is {_UPLOAD_LIMIT_MB} MB."}), 413


def main() -> None:
    # Render / Railway / Fly inject PORT; fall back to config for local use.
    host = os.environ.get("HOST") or CFG.get("deployment.api_host", "127.0.0.1")
    port = int(os.environ.get("PORT") or CFG.get("deployment.api_port", 8000))
    debug = os.environ.get("FLASK_DEBUG", "").lower() in ("1", "true", "yes") or (
        "FLASK_DEBUG" not in os.environ and bool(CFG.get("deployment.debug", False))
    )
    # The auto-reloader forks a second process and reloads open browser tabs
    # mid-request, so it stays off unless explicitly requested.
    reload = os.environ.get("FLASK_RELOAD", "").lower() in ("1", "true", "yes") or (
        "FLASK_RELOAD" not in os.environ and bool(CFG.get("deployment.reload", False))
    )
    print(f"\n  Construction AI Estimation  ->  http://{host}:{port}\n")
    app.run(host=host, port=port, debug=debug, threaded=True, use_reloader=reload)


if __name__ == "__main__":
    main()
