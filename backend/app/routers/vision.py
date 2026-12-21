"""
Vision (OCR/VLM) API - v2

Provides a stable v2 endpoint for image/PDF analysis so the frontend does not rely on legacy v1 routes.
"""

import logging
import uuid
from io import BytesIO
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from PIL import Image

from ..agents.vision import VisionAgent
from ..auth.rbac import analysis_creator
from ..config import settings as app_settings
from ..middleware.rate_limit import limiter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v2/vision", tags=["vision"])

# 40 megapixels: cobre fotos de celular atuais; acima disso é abuso ou erro.
MAX_IMAGE_PIXELS = 40_000_000


@router.post("/analyze")
@limiter.limit("15/minute")
async def analyze_vision(
    request: Request,
    file: UploadFile = File(...),
    current_user: Optional[str] = Depends(analysis_creator),
) -> Dict[str, Any]:
    """
    Analyze an uploaded image/PDF and extract medication information.

    Requires an active user with ANALYSIS_CREATE (dependency analysis_creator).
    Anonymous access is allowed only when explicitly enabled, never in production.
    """
    session_id = str(uuid.uuid4())
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty file")

    content_type = (file.content_type or "").lower()
    filename = (file.filename or "").lower()
    is_pdf = "pdf" in content_type or filename.endswith(".pdf")
    file_type = "pdf" if is_pdf else "image"

    # Validate extension (best-effort; do not trust it alone)
    allowed_exts = set(getattr(app_settings, "allowed_extensions", []) or [])
    ext = filename.rsplit(".", 1)[-1] if "." in filename else ""
    if allowed_exts and ext and ext not in allowed_exts:
        raise HTTPException(status_code=415, detail="Unsupported file extension")

    # Validate size
    if len(raw) > int(app_settings.max_upload_size):
        raise HTTPException(status_code=413, detail="File too large")

    # Validate magic bytes / actual content (do not rely on Content-Type)
    if is_pdf:
        if not raw.startswith(b"%PDF-"):
            raise HTTPException(status_code=400, detail="Invalid PDF file")
    else:
        try:
            with Image.open(BytesIO(raw)) as img:
                # Dimensões vêm do cabeçalho (sem decodificar): recusa imagens
                # que estourariam memória ao serem abertas/enviadas ao VLM.
                width, height = img.size
                if width * height > MAX_IMAGE_PIXELS:
                    raise HTTPException(
                        status_code=413, detail="Image dimensions too large"
                    )
                img.verify()  # raises if corrupt/invalid
                if img.format not in {"JPEG", "PNG"}:
                    raise HTTPException(
                        status_code=415, detail="Unsupported image format"
                    )
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid image file")

    agent = VisionAgent()
    result = await agent.analyze_document(
        image_data={
            "file_type": file_type,
            "file_size": len(raw),
            "image_bytes": raw,
            "filename": file.filename,
            "content_type": file.content_type,
        },
        session_id=session_id,
    )

    # Falha do OCR/VLM é erro de gateway, não um resultado: antes voltava HTTP
    # 200 e a tela dizia "texto extraído, mas medicamento não identificado".
    if isinstance(result, dict) and result.get("status") == "error":
        raise HTTPException(
            status_code=502, detail="Document analysis is unavailable. Try again."
        )

    return result
