"""pytest 夹具：每个用例一个临时库 + TestClient。"""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main import create_app  # noqa: E402

DISPATCH = {"X-Dispatch-Token": "dispatch-secret"}


def station(code: str) -> dict:
    return {"X-Station-Code": code}


@pytest.fixture()
def client(tmp_path):
    db_file = str(tmp_path / "test.db")
    app = create_app(db_file)
    with TestClient(app) as c:
        yield c, db_file


def setup_two_stations(client_fixture):
    c, _ = client_fixture
    c.post("/api/dispatch/stations", json={"code": "S1", "name": "一站"},
           headers=DISPATCH)
    c.post("/api/dispatch/stations", json={"code": "S2", "name": "二站"},
           headers=DISPATCH)
    c.post("/api/dispatch/stations", json={"code": "S3", "name": "三站"},
           headers=DISPATCH)


def seed_box(c, code, st):
    r = c.post("/api/dispatch/boxes",
               json={"code": code, "station_code": st}, headers=DISPATCH)
    assert r.status_code == 201, r.text
