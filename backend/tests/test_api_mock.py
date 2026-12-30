from __future__ import annotations

import os
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _make_client(tmp_path: Path) -> TestClient:
    os.environ["RESTORE_API_ENV"] = "test"
    settings = Settings(
        env="test",
        db_path=tmp_path / "test_restore.db",
        mock_mode=True,
        frontend_dist_dir=tmp_path / "no_dist",
    )
    app = create_app(settings)
    return TestClient(app)


def test_health_and_connection_flow(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        r = client.get("/api/health")
        assert r.status_code == 200
        assert r.json()["mock_mode"] is True

        r = client.put(
            "/api/connection",
            json={
                "host": "srv-implantacao-dblnx-hom-01-tf",
                "port": 22,
                "username": "ubuntu",
                "key_path": "C:/chaves/minha.ppk",
                "passphrase": "segredo-em-memoria",
            },
        )
        assert r.status_code == 200
        data = r.json()
        assert data["host"] == "srv-implantacao-dblnx-hom-01-tf"
        assert data["has_passphrase_in_memory"] is True

        r = client.post("/api/connection/test")
        assert r.status_code == 200
        test_data = r.json()
        assert test_data["ok"] is True
        assert test_data["sudo_ok"] is True
        assert test_data["disk"]["uploads"]["free_gb"] > 0


def test_upload_and_restore_full_flow_mock(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        # 1. Rejeita extensao invalida
        bad = client.post(
            "/api/jobs/upload",
            content=b"abc",
            headers={
                "Content-Type": "application/octet-stream",
                "X-Filename": "backup.zip",
            },
        )
        assert bad.status_code == 400

        # 2. Upload valido (.001) em streaming bruto
        filename = "MUNIAO.0.db2inst1.DBPART000.20261215100000.001"
        up = client.post(
            "/api/jobs/upload",
            content=b"0" * 4096,
            headers={
                "Content-Type": "application/octet-stream",
                "X-Filename": filename,
            },
        )
        assert up.status_code == 201
        job = up.json()
        assert job["status"] == "uploaded"
        assert job["upload_percent"] == 100.0
        job_id = job["id"]

        # 3. Bloqueia banco protegido
        prot = client.post(
            f"/api/jobs/{job_id}/start",
            json={"db_name": "PROD", "keep_backup": False},
        )
        assert prot.status_code == 400

        # 4. Dispara restore valido
        start = client.post(
            f"/api/jobs/{job_id}/start",
            json={"db_name": "muniao", "keep_backup": True},
        )
        assert start.status_code == 200
        assert start.json()["db_name"] == "MUNIAO"
        assert start.json()["status"] == "running"

        # 5. Aguarda conclusao no modo mock
        final_job = None
        for _ in range(50):
            res = client.get(f"/api/jobs/{job_id}")
            assert res.status_code == 200
            final_job = res.json()
            if final_job["status"] in ("succeeded", "failed", "cancelled"):
                break
            time.sleep(0.05)

        assert final_job is not None
        assert final_job["status"] == "succeeded"
        assert final_job["exit_code"] == 0
        assert final_job["remote_log_path"] == "/db2/scripts/logs/restore_MUNIAO_mock.log"

        # 6. Confere streaming SSE do log concluido
        with client.stream("GET", f"/api/jobs/{job_id}/logs") as stream:
            body = "".join(stream.iter_text())
        assert "event: log" in body
        assert "Restauracao via redirect concluida com sucesso" in body
        assert "event: done" in body

        # 7. Historico lista o job e permite deletar apos conclusao
        hist = client.get("/api/jobs")
        assert hist.status_code == 200
        assert len(hist.json()) == 1

        deleted = client.delete(f"/api/jobs/{job_id}")
        assert deleted.status_code == 204


def test_existing_db_check_and_overwrite_guard(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        # 1. Pre-checagem identifica banco existente (TESTEX no mock) e banco novo (NOVODB)
        chk_ex = client.get("/api/system/check-db", params={"name": "testex"})
        assert chk_ex.status_code == 200
        assert chk_ex.json()["exists"] is True
        assert chk_ex.json()["dir_exists"] is True
        assert chk_ex.json()["catalog_exists"] is True

        chk_new = client.get("/api/system/check-db", params={"name": "novodb"})
        assert chk_new.status_code == 200
        assert chk_new.json()["exists"] is False

        # 2. Upload de backup para testar o bloqueio sem overwrite
        up = client.post(
            "/api/jobs/upload",
            content=b"0" * 2048,
            headers={
                "Content-Type": "application/octet-stream",
                "X-Filename": "TESTEX.0.db2inst1.DBPART000.20261230120000.001",
            },
        )
        assert up.status_code == 201
        job_id = up.json()["id"]

        # 3. Sem overwrite=True, o backend BLOQUEIA com 409 Conflict
        blocked = client.post(
            f"/api/jobs/{job_id}/start",
            json={"db_name": "TESTEX", "keep_backup": False, "overwrite": False},
        )
        assert blocked.status_code == 409
        assert blocked.json()["detail"]["code"] == "db_already_exists"

        # 4. Com overwrite=True, o restore e liberado
        allowed = client.post(
            f"/api/jobs/{job_id}/start",
            json={"db_name": "TESTEX", "keep_backup": False, "overwrite": True},
        )
        assert allowed.status_code == 200
        assert allowed.json()["status"] == "running"

