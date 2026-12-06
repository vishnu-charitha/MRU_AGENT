from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
import logging
from dotenv import load_dotenv
load_dotenv()
from .routes import chat, students
from .services.rag_service import get_rag_service
from .database import init_db

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("api")

# Initialize database schema
init_db()

app = FastAPI(title="MRDU Knowledge Base RAG API")

import os

origins = [
    "http://localhost:3000",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
    "http://localhost:5175",
    "http://127.0.0.1:5175",
]

frontend_url = os.getenv("FRONTEND_URL")
if frontend_url:
    for url in frontend_url.split(","):
        cleaned = url.strip().rstrip("/")
        if cleaned and cleaned not in origins:
            origins.append(cleaned)

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(students.router, prefix="/api")
app.include_router(chat.router, prefix="/api")

@app.get("/health")
def health_check():
    return {"status": "ok"}

@app.get("/api/health")
def api_health_check():
    try:
        service = get_rag_service()
        if getattr(service, 'qdrant_client', None) is None and getattr(service, 'qdrant_url', None) and getattr(service, 'qdrant_key', None):
            service._connect_qdrant()
        if getattr(service, 'qdrant_client', None) is not None:
            service.qdrant_client.get_collection(service.qdrant_collection)
            return {"status": "ok", "qdrant": "connected"}
        return {"status": "error", "message": "Qdrant client is not initialized", "qdrant": "disconnected"}
    except Exception as e:
        logger.error(f"Health check failed: {e}")
        return {"status": "error", "message": str(e), "qdrant": "disconnected"}
