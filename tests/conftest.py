"""pytest 公共夹具：每个测试使用独立临时 SQLite 库与 TestClient。"""

import os
import sys
import pathlib

import pytest
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test_kiln.db"
    monkeypatch.setenv("APP_DB", str(db_file))
    from app import db

    db.init_db()
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client
