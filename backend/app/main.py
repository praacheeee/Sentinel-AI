from contextlib import asynccontextmanager
import threading

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.routes.predict import router as predict_router
from app.services.yolo_service import get_model_status, warmup_model


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Warm up the YOLO model in the background so Uvicorn binds $PORT immediately
    # and /healthz answers without waiting for heavy PyTorch/model initialization.
    threading.Thread(target=warmup_model, daemon=True, name="yolo-warmup").start()
    yield


app = FastAPI(
    title="Sentinel AI Backend",
    version="1.0.0",
    lifespan=lifespan,
)

# Allow local dev, Vercel deployments, and custom production domains
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(predict_router)


@app.get("/")
async def root():
    return {
        "message": "Sentinel AI Backend Running",
        "status": "healthy",
        **get_model_status(),
    }


@app.get("/healthz")
async def healthz():
    return {
        "status": "ok",
        **get_model_status(),
    }
