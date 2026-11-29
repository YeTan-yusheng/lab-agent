import os
import time
import uuid
from pathlib import Path
 
from fastapi import APIRouter, Depends, File, UploadFile

from app.core.exceptions import BusinessException
from app.core.response import Response
from app.config import MAX_FILE_SIZE, ALLOWED_EXTENSIONS, UPLOAD_DIR
from app.schemas.file import FileResponse
from app.dependencies.auth import get_current_user
from app.models.user import User

router = APIRouter(prefix="/files", tags=["文件管理"])
CHUNK_SIZE = 1024 * 1024


@router.post("/upload")
def upload(
    file: UploadFile = File(...), current_user: User = Depends(get_current_user)
):
    if not file.filename:
        raise BusinessException(code=422, message="文件名不能为空")

    orignal_name = os.path.basename(file.filename)
    ext = Path(orignal_name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise BusinessException(message=f"不支持文件后缀： {ext}")

    if file.size and file.size > MAX_FILE_SIZE:
        raise BusinessException(
            code=413,
            message=f"文件大小不能超过： {MAX_FILE_SIZE//1024//1024} MB",
        )

    disk_name = f"{int(time.time()*1000)}_{uuid.uuid4().hex[:8]}{ext}"
    save_path = UPLOAD_DIR / disk_name
    total_size = 0

    try:
        with open(save_path, "wb") as target:
            while True:
                chunk = file.file.read(CHUNK_SIZE)
                if not chunk:
                    break
                total_size += len(chunk)
                if total_size > MAX_FILE_SIZE:
                    raise BusinessException(
                        code=413,
                        message=f"文件大小不能超过： {MAX_FILE_SIZE//1024//1024} MB",
                    )
                target.write(chunk)
    except Exception:
        save_path.unlink(missing_ok=True)
        raise

    return Response.success(
        data=FileResponse(
            orignal_name=orignal_name,
            disk_name=disk_name,
            size=total_size,
            url=f"/uploads/{disk_name}",
        )
    )
