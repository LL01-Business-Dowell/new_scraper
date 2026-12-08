import os
import json
import uuid
import time
import datetime
import logging
import tempfile
import subprocess
import requests as http_requests
import torch
from .gemini_sentiment_analysis import analyze_sentiment, calculate_fused_metrics

from fastapi import APIRouter, UploadFile, File, Form, HTTPException, Request, BackgroundTasks
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)
if not logger.handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
logger.setLevel(logging.INFO)

router = APIRouter()

CRUD_BASE_URL = os.getenv("CRUD_BASE_URL", "https://datacube.uxlivinglab.online/api/v2")
CRUD_API_KEY = os.getenv("FEEDBACK_CRUD_API_KEY", "")
MASTER_DATABASE_ID = "695ce92eff84eaf663c457c2"
SPEECH_TRANSCRIPTION_API_URL = os.getenv(
    "SPEECH_TRANSCRIPTION_API_URL",
    "http://text-analysis:8004/text-analysis/transcribe/"
)
AUDIO_ANALYSIS_API_URL = "http://audio-analysis:8003/api/analyze-audio/"
TEXT_ANALYSIS_METADATA_API_URL = os.getenv(
    "TEXT_ANALYSIS_METADATA_API_URL",
    "http://text-analysis:8004/text-analysis/feedback-metadata/"
)


def _resolve_collection_by_qr_id(qr_id: str, default_client: str = "") -> str:
    """
    Extracts the first 4 characters/digits from the QR ID to serve as the collection name.
    Example: '100935c2f1ffd5d5' -> '1009'
    """
    if qr_id and len(qr_id.strip()) >= 4:
        return qr_id.strip()[:4]

    if qr_id and qr_id.strip():
        return qr_id.strip()

    if default_client and default_client.strip():
        return default_client.lower().strip().replace(" ", "_")

    return "0000"


def _convert_webm_to_wav(webm_bytes: bytes) -> tuple[bytes, str]:
    file_id = f"product-feedback-{uuid.uuid4().hex[:12]}"
    tmp_dir = tempfile.gettempdir()
    in_path = os.path.join(tmp_dir, f"{file_id}.webm")
    out_path = os.path.join(tmp_dir, f"{file_id}.wav")

    try:
        with open(in_path, "wb") as f:
            f.write(webm_bytes)

        result = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                in_path,
                "-ar",
                "16000",
                "-ac",
                "1",
                "-f",
                "wav",
                out_path,
            ],
            capture_output=True,
            timeout=30,
        )

        if result.returncode != 0:
            logger.error(f"[PRODUCT_FEEDBACK] ffmpeg error: {result.stderr.decode()}")
            raise RuntimeError(
                f"ffmpeg conversion failed: {result.stderr.decode()[:200]}"
            )

        with open(out_path, "rb") as f:
            wav_bytes = f.read()

        logger.info(
            f"[PRODUCT_FEEDBACK] Converted webm ({len(webm_bytes)} bytes) -> wav ({len(wav_bytes)} bytes) for file_id={file_id}"
        )
        return wav_bytes, file_id

    finally:
        for path in [in_path, out_path]:
            try:
                os.remove(path)
            except Exception:
                pass


def _upload_file_to_gridfs(wav_bytes: bytes, filename: str) -> str:
    """
    Uploads audio binary directly to DataCube GridFS storage via POST /api/v2/files/
    """
    if not CRUD_API_KEY:
        logger.warning("[PRODUCT_FEEDBACK] API Key missing, skipping GridFS upload")
        return ""

    files_url = f"{CRUD_BASE_URL.rstrip('/')}/files/"
    headers = {"Authorization": f"Api-Key {CRUD_API_KEY}"}

    try:
        resp = http_requests.post(
            files_url,
            headers=headers,
            files={"file": (f"{filename}.wav", wav_bytes, "audio/wav")},
            timeout=30,
        )
        if resp.status_code in (200, 201):
            res_data = resp.json()
            if res_data.get("success"):
                gridfs_id = res_data.get("file_id", "")
                logger.info(f"[PRODUCT_FEEDBACK] Uploaded audio to GridFS: {gridfs_id}")
                return gridfs_id
        logger.warning(
            f"[PRODUCT_FEEDBACK] GridFS upload failed {resp.status_code}: {resp.text[:200]}"
        )
    except Exception as e:
        logger.error(f"[PRODUCT_FEEDBACK] GridFS upload error: {e}")

    return ""


def _save_to_datacube(
    id_param: str,
    batch_id: str,
    product_name: str,
    description: str,
    rating: int,
    file_id: str,
    gridfs_file_id: str = "",
    client_name: str = "",
    room: str = "",
    location: dict = None,
    emotion_metrics: dict = None,
    raw_emotion_distribution: dict = None,
    fused_metrics: dict = None,
    transcript: str = "",
    transcript_turns: list = None,
    transcript_analysis: dict = None,
) -> str:
    if not CRUD_API_KEY or not MASTER_DATABASE_ID:
        logger.warning("[PRODUCT_FEEDBACK] Datacube credentials missing, skipping save")
        return ""

    collection_name = _resolve_collection_by_qr_id(
        qr_id=id_param, default_client=client_name
    )

    try:
        doc_data = {
            "type": "product_feedback",
            "qr_id": id_param,
            "client_name": client_name,
            "product_name": product_name,
            "batch_id": batch_id,
            "room": room,
            "rating": rating,
            "description": description,
            "location": location or {},
            "transcript": transcript,
            "transcript_turns": transcript_turns or [],
            "transcript_analysis": transcript_analysis or {},
            "audio_file": f"{file_id}.wav",
            "gridfs_file_id": gridfs_file_id,
            "audio_analysis": emotion_metrics or {},
            "raw_emotion_distribution": raw_emotion_distribution or {},
            "dashboard_metrics": fused_metrics or {},
            "submitted_at": datetime.datetime.now(datetime.timezone.utc).isoformat()
            + "Z",
        }

        target_url = f"{CRUD_BASE_URL.rstrip('/')}/crud/"

        resp = http_requests.post(
            target_url,
            json={
                "database_id": MASTER_DATABASE_ID,
                "collection_name": collection_name,
                "documents": [doc_data],
            },
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Api-Key {CRUD_API_KEY}",
            },
            timeout=10,
        )

        res_data = resp.json() if resp.status_code in (200, 201) else {}
        if resp.status_code in (200, 201) and res_data.get("success", True):
            inserted_ids = res_data.get("inserted_ids", [])
            doc_id = inserted_ids[0] if inserted_ids else ""
            logger.info(
                f"[PRODUCT_FEEDBACK] Saved initial Datacube doc_id={doc_id} in collection={collection_name}"
            )
            return doc_id
        else:
            logger.warning(
                f"[PRODUCT_FEEDBACK] Datacube save failed {resp.status_code}: {resp.text[:200]}"
            )
            return ""
    except Exception as e:
        logger.error(f"[PRODUCT_FEEDBACK] Datacube save error: {e}")
        return ""


def _update_datacube_transcription(
    id_param: str,
    doc_id: str,
    transcript: str,
    transcript_analysis: dict,
    client_name: str = "",
    transcript_turns: list = None,
    fused_metrics: dict = None,
    emotion_metrics: dict = None,
    raw_emotion_distribution: dict = None,
) -> bool:
    if not CRUD_API_KEY or not MASTER_DATABASE_ID or not doc_id:
        logger.warning("[PRODUCT_FEEDBACK] Missing parameters for Datacube update")
        return False

    collection_name = _resolve_collection_by_qr_id(
        qr_id=id_param, default_client=client_name
    )

    try:
        target_url = f"{CRUD_BASE_URL.rstrip('/')}/crud/"

        update_fields = {
            "transcript": transcript,
            "transcript_turns": transcript_turns or [],
            "transcript_analysis": transcript_analysis,
        }
        if fused_metrics:
            update_fields["dashboard_metrics"] = fused_metrics
        if emotion_metrics:
            update_fields["audio_analysis"] = emotion_metrics
        if raw_emotion_distribution:
            update_fields["raw_emotion_distribution"] = raw_emotion_distribution

        payload = {
            "database_id": MASTER_DATABASE_ID,
            "collection_name": collection_name,
            "filters": {"_id": doc_id},
            "update_data": update_fields,
            "update_all_fields": False,
            "update_many": False,
            "upsert": False,
        }

        resp = http_requests.put(
            target_url,
            json=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Api-Key {CRUD_API_KEY}",
            },
            timeout=10,
        )

        success = bool(resp.status_code in (200, 201) and resp.json().get("success"))
        if success:
            logger.info(
                f"[PRODUCT_FEEDBACK] Datacube updated for doc_id={doc_id} | transcript_len={len(transcript)} | turns={len(transcript_turns or [])}"
            )
        else:
            logger.warning(
                f"[PRODUCT_FEEDBACK] Datacube update failed {resp.status_code} for doc_id={doc_id}: {resp.text[:200]}"
            )
        return success

    except Exception as e:
        logger.error(f"[PRODUCT_FEEDBACK] Datacube update error: {e}")
        return False


def _normalize_urgency_status(raw_urgency: str) -> str:
    """Normalizes urgency_status to match MetaDataSerializer choices: ['high', 'medium', 'low']."""
    val = str(raw_urgency or "").strip().lower()
    if val in {"high", "medium", "low"}:
        return val
    return "low"


def _call_feedback_metadata_api(
    qr_id: str,
    client: str,
    feedback_id: str,
    room_number: str,
    urgency_status: str,
):
    """
    Hits the text-analysis feedback-metadata endpoint after feedback is saved.
    """
    normalized_urgency = _normalize_urgency_status(urgency_status)
    payload = {
        "qrId": (qr_id or "0000").strip(),
        "client": (client or "unknown").strip(),
        "feedback_id": str(feedback_id).strip(),
        "room_number": (room_number or "N/A").strip(),
        "urgency_status": normalized_urgency,
        "is_resolved": False,
    }

    try:
        resp = http_requests.post(
            TEXT_ANALYSIS_METADATA_API_URL,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=15,
        )
        if resp.status_code in (200, 201):
            logger.info(
                f"[PRODUCT_FEEDBACK] Feedback metadata recorded successfully for feedback_id={feedback_id} | urgency={normalized_urgency}"
            )
        else:
            logger.warning(
                f"[PRODUCT_FEEDBACK] Metadata API failed {resp.status_code} | payload={payload} | response={resp.text[:300]}"
            )
    except Exception as e:
        logger.error(f"[PRODUCT_FEEDBACK] Metadata API error: {e}")


def _process_audio_pipeline_async(
    id_param: str,
    client_name: str,
    batch_id: str,
    product_name: str,
    description: str,
    room: str,
    rating: int,
    user_location: dict,
    final_file_id: str,
    webm_bytes: bytes,
    wav_bytes: bytes,
):
    """
    Background worker that handles GridFS upload, initial Datacube save, emotion analysis,
    transcription via text-analysis service, sentiment analysis, updates Datacube, and hits the metadata API.
    """
    pipeline_start = time.monotonic()
    logger.info(
        f"[PRODUCT_FEEDBACK] [START] Async pipeline started | file_id={final_file_id} | qr_id={id_param} | client={client_name} | product={product_name} | batch={batch_id}"
    )

    # 1. Upload Audio Binary directly to DataCube GridFS (Async Background)
    logger.info(f"[PRODUCT_FEEDBACK] [STEP 1/8] Uploading WAV ({len(wav_bytes)} bytes) to GridFS...")
    gridfs_file_id = _upload_file_to_gridfs(wav_bytes, final_file_id)

    # 2. Save Initial Record into DataCube (Async Background)
    logger.info(f"[PRODUCT_FEEDBACK] [STEP 2/8] Saving initial document to Datacube...")
    doc_id = _save_to_datacube(
        id_param=id_param,
        batch_id=batch_id,
        product_name=product_name,
        description=description,
        room=room,
        rating=rating,
        client_name=client_name,
        location=user_location,
        file_id=final_file_id,
        gridfs_file_id=gridfs_file_id,
    )

    # 3. Audio Emotion Analysis
    emotion_data = None
    raw_emotions = None
    logger.info(f"[PRODUCT_FEEDBACK] [STEP 3/8] Calling audio emotion API: {AUDIO_ANALYSIS_API_URL}")
    try:
        t0 = time.monotonic()
        feedback_resp = http_requests.post(
            AUDIO_ANALYSIS_API_URL,
            files={"audio_file": (f"{final_file_id}.wav", wav_bytes, "audio/wav")},
            timeout=120,
        )
        elapsed = time.monotonic() - t0
        if feedback_resp.status_code == 200:
            res_json = feedback_resp.json()
            if res_json.get("status") == "success":
                emotion_data = res_json.get("dashboard_metrics")
                raw_emotions = res_json.get("raw_emotion_distribution")
                logger.info(
                    f"[PRODUCT_FEEDBACK] [STEP 3/8] Audio emotion OK ({elapsed:.2f}s) | dominant={emotion_data.get('dominant_emotion') if emotion_data else None}"
                )
            else:
                logger.warning(f"[PRODUCT_FEEDBACK] [STEP 3/8] Audio emotion non-success payload ({elapsed:.2f}s): {res_json}")
        else:
            logger.warning(
                f"[PRODUCT_FEEDBACK] [STEP 3/8] Audio emotion HTTP {feedback_resp.status_code} ({elapsed:.2f}s): {feedback_resp.text[:200]}"
            )
    except Exception as e:
        logger.warning(f"[PRODUCT_FEEDBACK] [STEP 3/8] Async Audio analysis error: {e}")

    # 4. Audio Transcription (POST multipart/form-data WAV to text-analysis service)
    transcript = ""
    transcript_turns = []
    logger.info(
        f"[PRODUCT_FEEDBACK] [STEP 4/8] Calling transcription API: {SPEECH_TRANSCRIPTION_API_URL} | file={final_file_id}.wav ({len(wav_bytes)} bytes) | mode=verbatim | diarization=true"
    )
    try:
        t0 = time.monotonic()
        trans_resp = http_requests.post(
            SPEECH_TRANSCRIPTION_API_URL,
            files={"audio": (f"{final_file_id}.wav", wav_bytes, "audio/wav")},
            data={
                "mode": "verbatim",
                "diarization": "true",
            },
            timeout=120,
        )
        elapsed = time.monotonic() - t0
        logger.info(
            f"[PRODUCT_FEEDBACK] [STEP 4/8] Transcription API responded HTTP {trans_resp.status_code} in {elapsed:.2f}s"
        )
        if trans_resp.status_code in (200, 201):
            trans_json = trans_resp.json()
            trans_data = trans_json.get("data") if isinstance(trans_json.get("data"), dict) else trans_json

            transcript = (trans_data.get("transcript") or "").strip()
            transcript_turns = trans_data.get("turns") or []
            lang_codes = trans_data.get("language_codes") or []
            mode_used = trans_data.get("mode") or ""
            preview = (transcript[:120] + "...") if len(transcript) > 120 else transcript
            logger.info(
                f"[PRODUCT_FEEDBACK] [STEP 4/8] Transcription SUCCESS | mode={mode_used} | languages={lang_codes} | turns={len(transcript_turns)} | chars={len(transcript)} | preview='{preview}'"
            )
            if not transcript:
                logger.warning(
                    f"[PRODUCT_FEEDBACK] [STEP 4/8] Transcription returned 200 OK but 'transcript' is empty! Full response: {trans_json}"
                )
        else:
            logger.error(
                f"[PRODUCT_FEEDBACK] [STEP 4/8] Transcription FAILED HTTP {trans_resp.status_code}: {trans_resp.text[:500]}"
            )
    except Exception as e:
        logger.exception(f"[PRODUCT_FEEDBACK] [STEP 4/8] Async Transcription exception: {e}")

    # 5. Sentiment Analysis
    transcript_analysis = {}
    if transcript:
        logger.info(f"[PRODUCT_FEEDBACK] [STEP 5/8] Running sentiment analysis on transcript ({len(transcript)} chars)...")
        try:
            gemini_api_key = os.getenv("DOWELL_GEMINI_KEY") or os.getenv("GEMINI_KEY_2") or os.getenv("GEMINI_KEY_1")
            transcript_analysis = analyze_sentiment(gemini_api_key, transcript)
            logger.info(
                f"[PRODUCT_FEEDBACK] [STEP 5/8] Sentiment OK | label={transcript_analysis.get('label')} | score={transcript_analysis.get('confidence_score')}"
            )
        except Exception as e:
            logger.error(f"[PRODUCT_FEEDBACK] [STEP 5/8] Sentiment analysis error: {e}")
            transcript_analysis = {
                "label": "NEUTRAL",
                "confidence_score": 0.5,
                "error": str(e),
            }
    else:
        logger.warning("[PRODUCT_FEEDBACK] [STEP 5/8] Skipping sentiment analysis because transcript is empty")

    # 6. Metric Fusion
    fused_metrics = calculate_fused_metrics(
        text_sentiment=transcript_analysis.get("label", "NEUTRAL"),
        text_score=transcript_analysis.get("confidence_score", 0.0),
        audio_emotion=(
            emotion_data.get("dominant_emotion", "calm") if emotion_data else "calm"
        ),
        audio_score=emotion_data.get("audio_score", 0.0) if emotion_data else 0.0,
    )
    urgency_status = _normalize_urgency_status(fused_metrics.get("urgency_status"))
    fused_metrics["urgency_status"] = urgency_status
    logger.info(
        f"[PRODUCT_FEEDBACK] [STEP 6/8] Metric fusion complete | urgency={urgency_status}"
    )

    # 7. Update Datacube record with analysis results
    if doc_id:
        logger.info(f"[PRODUCT_FEEDBACK] [STEP 7/8] Updating Datacube doc_id={doc_id} with transcript & metrics...")
        _update_datacube_transcription(
            id_param=id_param,
            doc_id=doc_id,
            transcript=transcript,
            transcript_turns=transcript_turns,
            transcript_analysis=transcript_analysis,
            client_name=client_name,
            fused_metrics=fused_metrics,
            emotion_metrics=emotion_data,
            raw_emotion_distribution=raw_emotions,
        )

        # 8. Post Metadata Record to Text Analysis service
        logger.info(
            f"[PRODUCT_FEEDBACK] [STEP 8/8] Posting metadata to {TEXT_ANALYSIS_METADATA_API_URL} with urgency_status={urgency_status}..."
        )
        _call_feedback_metadata_api(
            qr_id=id_param,
            client=client_name,
            feedback_id=doc_id,
            room_number=room,
            urgency_status=urgency_status,
        )

        total_elapsed = time.monotonic() - pipeline_start
        logger.info(
            f"[PRODUCT_FEEDBACK] [DONE] Async processing complete for doc_id={doc_id} in {total_elapsed:.2f}s"
        )
    else:
        logger.error("[PRODUCT_FEEDBACK] [ABORT] Skipping Datacube update & metadata post because initial doc_id is empty")


@router.post("/submit")
async def submit_product_feedback(
    request: Request,
    background_tasks: BackgroundTasks,
    audio: UploadFile = File(...),
    batch_id: str = Form(default=""),
    product_name: str = Form(default=""),
    description: str = Form(default=""),
    room: str = Form(default=""),
    rating: int = Form(default=0),
    client_name: str = Form(default=""),
    file_id: str = Form(default=""),
    latitude: str = Form(default=None),
    longitude: str = Form(default=None),
):
    try:
        id_param = request.query_params.get("id", "")

        if not client_name:
            client_name = request.query_params.get(
                "client", ""
            ) or request.query_params.get("client_name", "")

        webm_bytes = await audio.read()
        logger.info(
            f"[PRODUCT_FEEDBACK] /submit received | filename={audio.filename} | content_type={audio.content_type} | size={len(webm_bytes)} bytes | qr_id={id_param} | product={product_name}"
        )
        if not webm_bytes:
            raise HTTPException(status_code=400, detail="No audio data received")

        wav_bytes, new_file_id = _convert_webm_to_wav(webm_bytes)
        final_file_id = file_id or new_file_id

        user_location = None
        if latitude and longitude:
            try:
                user_location = {
                    "latitude": float(latitude),
                    "longitude": float(longitude),
                }
            except ValueError:
                logger.warning("[PRODUCT_FEEDBACK] Invalid location received")

        # Queue ALL database insertions, GridFS uploads, and analytics as background tasks
        background_tasks.add_task(
            _process_audio_pipeline_async,
            id_param=id_param,
            client_name=client_name,
            batch_id=batch_id,
            product_name=product_name,
            description=description,
            room=room,
            rating=rating,
            user_location=user_location,
            final_file_id=final_file_id,
            webm_bytes=webm_bytes,
            wav_bytes=wav_bytes,
        )

        logger.info(f"[PRODUCT_FEEDBACK] Queued background task for file_id={final_file_id}")

        # Immediate response to user (< 0.2s)
        return JSONResponse(
            {
                "success": True,
                "message": "Product feedback received successfully.",
                "file_id": final_file_id,
                "rating": rating,
            }
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"[PRODUCT_FEEDBACK] Submit error: {e}")
        raise HTTPException(status_code=500, detail=str(e))