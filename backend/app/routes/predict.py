import io
import time

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.concurrency import run_in_threadpool
from PIL import Image, ImageOps, UnidentifiedImageError

from app.services.yolo_service import detect_damage

router = APIRouter()


def _decode_and_predict(image_bytes: bytes, conf: float, iou: float) -> dict:
    """
    Synchronous worker executed in FastAPI's threadpool so image decoding and
    CPU-bound YOLO inference never block the asyncio event loop or /healthz.
    """
    t0 = time.perf_counter()
    try:
        with Image.open(io.BytesIO(image_bytes)) as opened:
            transposed = ImageOps.exif_transpose(opened)
            image = transposed.convert("RGB")
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError(f"Invalid or unsupported image file: {exc}") from exc

    decode_ms = round((time.perf_counter() - t0) * 1000, 1)
    result = detect_damage(image, conf=conf, iou=iou)
    total_ms = round((time.perf_counter() - t0) * 1000, 1)

    timings = {
        "decodeMs": decode_ms,
        "inferenceMs": result.get("timings", {}).get("inferenceMs", 0.0),
        "postprocessMs": result.get("timings", {}).get("postprocessMs", 0.0),
        "totalMs": total_ms,
    }

    return {
        "width": image.width,
        "height": image.height,
        "detections": result["detections"],
        "count": result["count"],
        "summary": result["summary"],
        "timings": timings,
    }


@router.post("/predict")
async def predict(
    file: UploadFile = File(...),
    conf: float = Query(0.10, ge=0.01, le=1.0, description="Pothole detection confidence threshold"),
    iou: float = Query(0.45, ge=0.01, le=1.0, description="NMS IoU threshold"),
):
    try:
        image_bytes = await file.read()
        if not image_bytes:
            raise HTTPException(status_code=400, detail="Uploaded image file is empty.")

        payload = await run_in_threadpool(_decode_and_predict, image_bytes, conf, iou)
        t = payload["timings"]
        print(
            f"[Predict] file={file.filename} bytes={len(image_bytes)} "
            f"dim={payload['width']}x{payload['height']} "
            f"decode={t['decodeMs']}ms infer={t['inferenceMs']}ms "
            f"post={t['postprocessMs']}ms total={t['totalMs']}ms count={payload['count']}"
        )

        return {
            "status": "success",
            "filename": file.filename,
            "width": payload["width"],
            "height": payload["height"],
            "detections": payload["detections"],
            "count": payload["count"],
            "summary": payload["summary"],
            "timings": payload["timings"],
        }

    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
