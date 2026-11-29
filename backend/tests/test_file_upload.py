import io
from types import SimpleNamespace

import pytest
from fastapi import UploadFile

from app.api import files
from app.core.exceptions import BusinessException


def test_upload_rejects_actual_size_over_limit(monkeypatch, tmp_path):
    monkeypatch.setattr(files, "UPLOAD_DIR", tmp_path)
    monkeypatch.setattr(files, "MAX_FILE_SIZE", 10)
    upload = UploadFile(
        filename="oversized.pdf",
        file=io.BytesIO(b"12345678901"),
        size=None,
    )

    with pytest.raises(BusinessException) as exc:
        files.upload(upload, current_user=SimpleNamespace(id=1))

    assert exc.value.code == 413
    assert list(tmp_path.iterdir()) == []


def test_upload_uses_actual_size(monkeypatch, tmp_path):
    monkeypatch.setattr(files, "UPLOAD_DIR", tmp_path)
    upload = UploadFile(
        filename="small.pdf",
        file=io.BytesIO(b"12345"),
        size=None,
    )

    result = files.upload(upload, current_user=SimpleNamespace(id=1))

    assert result.data.size == 5
    assert (tmp_path / result.data.disk_name).read_bytes() == b"12345"