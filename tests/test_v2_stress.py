"""压力 / 并发 / 长稳测试 v2。

目标不是微基准，而是拦截：
1. 并发下的额度超发、重复生效、状态覆盖；
2. 真实 HTTP 服务（uvicorn）下的错误率与尾延迟；
3. 大数据量下的算法级性能退化；
4. 长时间循环后的连接/临时文件/线程泄漏。

运行（真实服务端口自动选择，不占用 8000）：
    python -m pytest tests/test_v2_stress.py -q
"""
from __future__ import annotations

import gc
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from tests import matrix_support as sup
from tests import v2_support as v2


@pytest.fixture()
def env(tmp_path, monkeypatch):
    sup.reset_caches()
    sup.configure(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "db_synchronous", "OFF")
    monkeypatch.setattr(settings, "dev_mode", True)
    sup.init_and_seed_admin()
    yield tmp_path
    from app.repository import db
    try:
        db.dispose()
    except Exception:
        pass
    sup.reset_caches()


@pytest.fixture()
def client(env):
    from app.main import create_app
    c = TestClient(create_app())
    assert sup.login(c).json()["ok"] is True
    return c


def _bulk_invoices(n, status="NORMAL", prefix="STRESS"):
    from app.repository import db
    with db.tx() as conn:
        conn.executemany(
            "INSERT INTO invoice (file_hash, file_type, invoice_no, invoice_date,"
            " buyer_name, seller_name, amount, tax_amount, total_amount, status,"
            " parse_engine, parse_confidence) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [(f"{prefix}-{uuid.uuid4().hex}", "xml", f"{prefix}{i:08d}",
              "2026-09-01", "北京示例科技有限公司", "压测供应商",
              "10.00", "0.00", "10.00", status, "xml", 1.0)
             for i in range(n)])


def _run_threads(fn, n, timeout=120):
    barrier = threading.Barrier(n)
    errors = []

    def wrapper(i):
        try:
            barrier.wait(timeout=30)
            fn(i)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=wrapper, args=(i,), daemon=True) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout)
    assert not errors, errors[:3]
    assert all(not t.is_alive() for t in threads), "存在未结束的线程"


# =====================================================================
# 一、并发正确性
# =====================================================================
class TestConcurrency:
    def test_trial_quota_never_oversold(self, env, monkeypatch):
        from app.infra import machine as machine_mod
        from app.service import license_service as lic
        monkeypatch.setattr(settings, "dev_mode", False)
        machine_mod.save_guard({"trial_used": 0, "trial_locked": True})
        total = int(settings.trial_invoice_quota)
        ok, denied = [], []
        lock = threading.Lock()

        def worker(_):
            try:
                lic.consume_invoice_quota(1)
                with lock:
                    ok.append(1)
            except lic.QuotaExceeded:
                with lock:
                    denied.append(1)

        _run_threads(worker, total + 15)
        assert len(ok) == total
        assert len(denied) == 15
        assert lic.quota_status()["used"] == total

    def test_concurrent_manual_create_all_persist(self, env):
        from app.service import invoice_service
        ids, lock = [], threading.Lock()

        def worker(i):
            r = invoice_service.manual_create({
                "invoice_no": f"CONC-{i:05d}", "invoice_date": sup.today_str(),
                "buyer_name": "并发", "seller_name": "并发",
                "amount": "10.00", "tax_amount": "0.00", "total_amount": "10.00"})
            assert r["ok"], r
            with lock:
                ids.append(r["invoice_id"])

        _run_threads(worker, 40)
        assert len(set(ids)) == 40
        assert sup.count_rows("invoice", "invoice_no LIKE 'CONC-%'") == 40

    def test_same_invoice_delete_only_once(self, env):
        from app.service import invoice_service
        iid = sup.seed_raw_invoice("CONC-DEL-1", status="NORMAL", tax="0.00")
        success, lock = [], threading.Lock()

        def worker(_):
            r = invoice_service.delete_invoice(iid)
            if r.get("ok"):
                with lock:
                    success.append(1)

        _run_threads(worker, 12)
        assert len(success) == 1
        assert sup.count_rows("invoice", "id=? AND deleted_at IS NOT NULL", (iid,)) == 1

    def test_matching_globally_serialized(self, env):
        from app.service import match_service, invoice_service, reimburse_service
        for i in range(100):
            invoice_service.manual_create({
                "invoice_no": f"SER-{i:04d}", "invoice_date": sup.today_str(),
                "amount": "10.00", "tax_amount": "0", "total_amount": "10.00"})
            reimburse_service.manual_create({
                "reimburse_no": f"BX-SER-{i:04d}", "amount": "10.00",
                "reimburse_date": sup.today_str()})
        ok, busy, lock = [], [], threading.Lock()

        def worker(_):
            try:
                match_service.run_matching(wait_seconds=0)
                with lock:
                    ok.append(1)
            except match_service.MatchBusy:
                with lock:
                    busy.append(1)

        _run_threads(worker, 12)
        assert len(ok) == 1, f"同时进入匹配 {len(ok)} 个"
        assert len(busy) == 11

    def test_same_version_category_only_one_wins(self, env):
        from app.service import invoice_service
        iid = sup.seed_raw_invoice("VER-1", status="NORMAL", tax="0.00")
        detail = invoice_service.invoice_detail(iid)
        version = int(detail.get("category_version") or detail.get("version") or 0)
        results, lock = [], threading.Lock()

        def worker(i):
            r = invoice_service.set_invoice_category(
                iid, "差旅费" if i % 2 else "办公费", "admin", False, version)
            with lock:
                results.append(r)

        _run_threads(worker, 10)
        wins = [r for r in results if r.get("ok")]
        assert len(wins) == 1, f"同版本并发成功 {len(wins)} 次"
        assert sum(1 for r in results if r.get("stale")) == 9

    def test_same_file_concurrent_import_inserts_once(self, env):
        from app.service import invoice_service
        content = v2.xml_invoice("RACE-1", "10.00")
        successes, skipped, lock = [], [], threading.Lock()

        def worker(i):
            r = invoice_service.import_files([(f"race{i}.xml", "", content)])[0]
            with lock:
                (successes if r.get("ok") and not r.get("skipped") else skipped).append(r)

        _run_threads(worker, 8)
        assert len(successes) == 1
        assert len(skipped) == 7
        assert sup.count_rows("invoice", "invoice_no='RACE-1'") == 1

    def test_concurrent_list_reads_healthy(self, env, client):
        statuses, lock = [], threading.Lock()

        def worker(_):
            for _ in range(3):
                r = client.get("/invoices?range=all&page_size=50")
                with lock:
                    statuses.append(r.status_code)

        _run_threads(worker, 10)
        assert statuses and all(s == 200 for s in statuses)


# =====================================================================
# 二、真实 uvicorn 服务：混合负载 / 尾延迟
# =====================================================================
class TestRealServerLoad:
    def test_mixed_workload_under_concurrency(self, env):
        import uvicorn
        from app.main import create_app

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        app = create_app()
        server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="warning", access_log=False))
        thread = threading.Thread(target=server.run, daemon=True, name="uvicorn-stress")
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    if httpx.get(base + "/health", timeout=1).status_code == 200:
                        break
                except Exception:
                    time.sleep(0.1)
            else:
                pytest.fail("uvicorn 未在 20s 内就绪")

            read_paths = ["/invoices?range=all&page_size=20",
                          "/api/report/data", "/api/audit?page=1&page_size=10",
                          "/api/recycle-bin", "/api/categories",
                          "/api/settings/companies", "/health"]
            latencies, statuses = [], []
            lock = threading.Lock()

            def worker(idx):
                with httpx.Client(base_url=base, timeout=30) as c:
                    r = c.post("/api/auth/login", json={
                        "username": sup.ADMIN_USER, "password": sup.ADMIN_PWD})
                    assert r.status_code == 200 and r.json()["ok"], r.text
                    for j in range(12):
                        t0 = time.perf_counter()
                        if j % 4 == 3:
                            resp = c.post("/api/invoices/manual", data={
                                "invoice_no": f"LOAD-{idx:02d}-{j:02d}",
                                "invoice_date": sup.today_str(),
                                "amount": "10.00", "tax_amount": "0",
                                "total_amount": "10.00"})
                        else:
                            resp = c.get(read_paths[(idx + j) % len(read_paths)])
                        dt = time.perf_counter() - t0
                        with lock:
                            latencies.append(dt)
                            statuses.append(resp.status_code)
                        assert resp.status_code < 500, (resp.status_code, resp.text[:200])

            _run_threads(worker, 24, timeout=180)
            assert len(latencies) == 24 * 12
            assert all(s < 500 for s in statuses)
            assert sum(1 for s in statuses if s >= 400) == 0, "存在 4xx 业务失败"
            latencies.sort()
            p95 = latencies[int(len(latencies) * 0.95) - 1]
            p50 = latencies[len(latencies) // 2]
            print(f"\n[负载] n={len(latencies)} p50={p50*1000:.0f}ms "
                  f"p95={p95*1000:.0f}ms max={latencies[-1]*1000:.0f}ms")
            assert p95 < 2.0, f"p95 {p95:.2f}s"
            assert sup.count_rows("invoice", "invoice_no LIKE 'LOAD-%'") == 24 * 3
        finally:
            server.should_exit = True
            thread.join(timeout=15)


# =====================================================================
# 三、大数据量性能（宽松上限，只拦截数量级退化）
# =====================================================================
class TestLargeVolume:
    def test_list_5000_rows_first_page(self, env, client):
        _bulk_invoices(5000, prefix="PERF")
        t0 = time.perf_counter()
        r = client.get("/invoices?range=all&page_size=50")
        dt = time.perf_counter() - t0
        assert r.status_code == 200 and "共 5000 条" in r.text
        assert dt < 3.0, f"5000 行首屏 {dt:.2f}s"

    def test_custom_page_size_1000(self, env, client):
        _bulk_invoices(3000, prefix="PAGE")
        t0 = time.perf_counter()
        r = client.get("/invoices?range=all&page_size=1000")
        dt = time.perf_counter() - t0
        assert r.status_code == 200 and "第 1 / 3 页" in r.text
        assert dt < 6.0, f"每页 1000 行 {dt:.2f}s"

    def test_export_2000_rows(self, env, client):
        _bulk_invoices(2000, prefix="EXP")
        t0 = time.perf_counter()
        r = client.get("/api/invoices/export")
        dt = time.perf_counter() - t0
        assert r.status_code == 200 and r.content[:2] == b"PK"
        assert dt < 25.0, f"导出 2000 行 {dt:.2f}s"

    def test_report_payload_1200(self, env, client):
        _bulk_invoices(1000, status="ABNORMAL", prefix="RPTA")
        _bulk_invoices(200, status="NORMAL", prefix="RPTN")
        t0 = time.perf_counter()
        payload = client.get("/api/report/data").json()["data"]
        dt = time.perf_counter() - t0
        assert payload["stats"]["invoice_total"] >= 1200
        assert dt < 5.0, f"报告数据包 {dt:.2f}s"

    def test_audit_20k_deep_page(self, env, client):
        from app.repository import db
        with db.tx() as conn:
            conn.executemany(
                "INSERT INTO audit_log (action, target_type, target_id, target_label,"
                " operator, detail) VALUES (?,?,?,?,?,?)",
                [("delete", "invoice", str(i), f"INV{i}", "admin", "压测")
                 for i in range(20000)])
        t0 = time.perf_counter()
        first = client.get("/api/audit?page=1&page_size=20").json()["data"]
        t1 = time.perf_counter()
        deep = client.get("/api/audit?page=900&page_size=20").json()["data"]
        t2 = time.perf_counter()
        assert first["total"] >= 20000
        assert len(first["items"]) == 20 and len(deep["items"]) == 20
        assert t1 - t0 < 2.0 and t2 - t1 < 2.0
        assert first["items"][0]["id"] > deep["items"][0]["id"]

    def test_batch_delete_500(self, env, client):
        from app.repository import db
        _bulk_invoices(500, prefix="DELB")
        with db.read() as conn:
            ids = [r["id"] for r in conn.execute(
                "SELECT id FROM invoice WHERE invoice_no LIKE 'DELB%'")]
        t0 = time.perf_counter()
        r = client.post("/api/invoices/batch-delete",
                        data={"ids": ",".join(map(str, ids))}).json()["data"]
        dt = time.perf_counter() - t0
        assert r["ok"] is True
        assert dt < 20.0, f"批量删除 500 条 {dt:.2f}s"

    def test_match_500_invoices_100_reimburses(self, env):
        from app.service import match_service
        _bulk_invoices(500, prefix="MBIG")
        from app.repository import db
        with db.tx() as conn:
            conn.executemany(
                "INSERT INTO reimburse (batch_id, reimburse_no, submitter,"
                " reimburse_date, biz_date, amount, row_index, template_id)"
                " VALUES (?,?,?,?,?,?,?,?)",
                [("stress-big", f"BX-BIG-{i:04d}", "张三", "2026-09-01",
                  "2026-09-01", "10.00", i + 1, None) for i in range(100)])
        t0 = time.perf_counter()
        match_service.run_matching(wait_seconds=30)
        dt = time.perf_counter() - t0
        assert dt < 60.0, f"500x100 匹配 {dt:.2f}s"


# =====================================================================
# 四、长稳 / 泄漏
# =====================================================================
class TestSoakAndLeak:
    def test_300_cycles_no_leak(self, env, client):
        from app.repository import db
        from app.service import task_service
        gc.collect()
        base_threads = threading.active_count()
        cycles = 300
        for i in range(cycles):
            r = v2.create_invoice(client, f"SOAK-{i:04d}", "10.00")
            assert r["ok"] is True
            rid = v2.create_reimburse(client, f"BX-SOAK-{i:04d}", "10.00")
            assert rid["ok"] is True
            client.post(f"/api/invoices/{r['invoice_id']}/delete")
            client.post(f"/api/reimburses/{sup.reimburse_id_of(f'BX-SOAK-{i:04d}')}/delete")
        gc.collect()
        assert db.active_connection_count() == 0, "数据库连接未释放"
        leftovers = list((env / "temp_uploads").glob("*")) if (env / "temp_uploads").exists() else []
        assert leftovers == [], f"临时上传文件残留 {leftovers[:3]}"
        assert threading.active_count() <= base_threads + 6, "线程数持续增长"
        assert sup.count_rows("invoice") == cycles
        assert sup.count_rows("reimburse") == cycles

    def test_task_registry_bounded(self, env):
        from app.service import task_service
        for i in range(50):
            task_service.create_task("clean", lambda on_progress=None: {"ok": True})
        time.sleep(0.5)
        assert len(task_service._tasks) <= task_service._MAX_TASKS

    def test_cleanup_temp_uploads_removes_old_only(self, env, monkeypatch):
        from app.service import backup_service
        tmp_dir = env / "temp_uploads"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        old = tmp_dir / "old.zip"
        new = tmp_dir / "new.zip"
        old.write_bytes(b"x")
        new.write_bytes(b"x")
        import os
        old_time = time.time() - 48 * 3600
        os.utime(old, (old_time, old_time))
        backup_service.cleanup_temp_uploads(max_age_hours=24)
        assert not old.exists()
        assert new.exists()

    def test_repeat_backup_no_temp_residue(self, env, client):
        v2.create_invoice(client, "BK-SOAK-1", "10.00")
        for _ in range(3):
            r = client.get("/api/backup")
            assert r.status_code == 200 and r.content[:2] == b"PK"
        temp_backup = env / "temp_backup"
        assert not temp_backup.exists() or not list(temp_backup.glob("*.db*"))
