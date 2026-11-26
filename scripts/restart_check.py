"""跨重启场景：制造缺箱 -> 重启 -> 调度确认退回；再做 DB 级不变量检查。"""
import json
import os
import signal
import subprocess
import time
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:8778"
DB = "/tmp/smoke/restart.db"
DISPATCH = {"X-Dispatch-Token": "dispatch-secret"}


def call(method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def st(code):
    return {"X-Station-Code": code}


env = {**os.environ, "DB_PATH": DB,
       "PYTHONPATH": "/workspace/.pydeps:/workspace"}
Path(DB).unlink(missing_ok=True)

proc = subprocess.Popen(
    ["/workspace/.pydeps/bin/uvicorn", "app.main:app",
     "--app-dir", "/workspace", "--port", "8778"],
    env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(30):
        try:
            urllib.request.urlopen(BASE + "/health")
            break
        except OSError:
            time.sleep(0.3)

    call("POST", "/api/dispatch/stations",
         {"code": "S1", "name": "一"}, DISPATCH)
    call("POST", "/api/dispatch/stations",
         {"code": "S2", "name": "二"}, DISPATCH)
    call("POST", "/api/dispatch/boxes",
         {"code": "B1", "station_code": "S1"}, DISPATCH)
    _, mf = call("POST", "/api/station/manifests",
                 {"from_station": "S1", "to_station": "S2",
                  "boxes": [{"box_code": "B1", "seal_no": "S"}]}, st("S1"))
    mf_id = mf["id"]
    s, op = call("POST", f"/api/station/manifests/{mf_id}/opening",
                 {"scans": []}, st("S2"))
    assert s == 201 and op["missing"] == ["B1"]
    print("before restart: B1 missing on", mf_id)
finally:
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=10)

# 重启
proc = subprocess.Popen(
    ["/workspace/.pydeps/bin/uvicorn", "app.main:app",
     "--app-dir", "/workspace", "--port", "8778"],
    env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(30):
        try:
            urllib.request.urlopen(BASE + "/health")
            break
        except OSError:
            time.sleep(0.3)

    s, detail = call("GET", f"/api/station/manifests/{mf_id}",
                     headers=st("S2"))
    assert detail["status"] == "OPENED"
    assert detail["lines"][0]["status"] == "MISSING"

    s, res = call("POST", "/api/dispatch/confirm-return",
                  {"manifest_id": mf_id, "box_code": "B1",
                   "reason": "重启后调度核实实物已退回 S1"}, DISPATCH)
    assert s == 200, res
    s, avail = call("GET", "/api/station/availability", headers=st("S1"))
    assert avail["boxes"] == ["B1"], avail
    print("after restart: return-confirm processed, B1 back at S1")
finally:
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=10)

# DB 级不变量检查
import sqlite3
conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row
dup_avail = conn.execute(
    "SELECT code, COUNT(*) c FROM boxes WHERE state='AVAILABLE' GROUP BY code"
    " HAVING c > 1").fetchall()
assert not dup_avail
multi_open = conn.execute(
    "SELECT manifest_id, COUNT(*) c FROM openings GROUP BY manifest_id"
    " HAVING c > 1").fetchall()
assert not multi_open
# 每个 AVAILABLE 箱必须且只能归属一个站
bad = conn.execute(
    "SELECT * FROM boxes WHERE state='AVAILABLE' AND station_code IS NULL"
).fetchall()
assert not bad
# 非 AVAILABLE 箱不应挂在任何站上
bad2 = conn.execute(
    "SELECT * FROM boxes WHERE state<>'AVAILABLE' AND station_code IS NOT NULL"
).fetchall()
assert not bad2
print("DB invariants OK: no duplicate available rows, single opening per"
      " manifest, station linkage consistent")
