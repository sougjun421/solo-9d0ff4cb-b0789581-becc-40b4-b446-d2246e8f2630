"""自测：回收中改写、空间不足拒绝、重启续跑等关键路径。

运行：python -m unittest -v tests.py
（无需外部依赖，Flask 不可用时自动降级为直接测存储层）
"""
import os
import tempfile
import threading
import time
import unittest
from collections import Counter

try:
    from flask import Flask  # noqa: F401
    HAVE_FLASK = True
except ImportError:  # 极简环境下仍可验证存储层逻辑
    HAVE_FLASK = False

from storage import (
    BLOCK_COUNT,
    FREE,
    FREE_FLOOR,
    INVALID,
    LPN_COUNT,
    PAGES_PER_BLOCK,
    TOTAL_PAGES,
    VALID,
    FlashError,
    FlashStorage,
)


class StorageCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "test.db")
        self.st = FlashStorage(self.db)

    def tearDown(self):
        self.st.close()
        self.tmp.cleanup()

    def _page(self, ppn):
        return self.st.conn.execute(
            "SELECT * FROM pages WHERE ppn=?", (ppn,)
        ).fetchone()

    def _state(self):
        return self.st.state()

    def _finish_gc(self):
        """把当前回收流程走完（最多一个块的页数 + 选块一步）。"""
        steps = []
        for _ in range(PAGES_PER_BLOCK + 1):
            r = self.st.gc_step()
            steps.append(r)
            if r.get("action") == "erased" or r.get("action") == "idle_no_candidate":
                break
        return steps

    # 1. 初始几何 ----------------------------------------------------------
    def test_01_initial_geometry(self):
        s = self._state()
        self.assertEqual(len(s["blocks"]), BLOCK_COUNT)
        self.assertEqual(s["stats"]["free_pages"], TOTAL_PAGES)
        self.assertEqual(s["stats"]["host_writes"], 0)
        self.assertEqual(s["stats"]["relocation_writes"], 0)
        self.assertEqual(s["stats"]["total_erases"], 0)
        self.assertFalse(s["gc"]["active"])
        for ppn in range(TOTAL_PAGES):
            self.assertEqual(self._page(ppn)["state"], FREE)

    # 2. 写入 out-of-place 更新、读回最近成功内容 ---------------------------
    def test_02_write_invalidate_and_read(self):
        self.st.write_host(0, "hello")
        self.assertEqual(self._page(0)["state"], VALID)
        info = self.st.write_host(0, "world")
        self.assertEqual(info["old_ppn"], 0)
        self.assertEqual(self._page(0)["state"], INVALID)  # 旧页失效
        self.assertEqual(self._page(info["ppn"])["state"], VALID)
        r = self.st.read_page(0)
        self.assertEqual(r["content"], "world")           # 读回最近成功写入
        self.assertEqual(r["ppn"], info["ppn"])
        self.assertEqual(self._state()["stats"]["host_writes"], 2)

    # 3. 平时 4 空白页底线：触及底线拒绝、原值保留 --------------------------
    def test_03_free_floor_rejection_preserves_value(self):
        # 20 次写：16 次首写 + 4 次改写，写完剩 24-20 = 4 个空白页
        for lpn in range(LPN_COUNT):
            self.st.write_host(lpn, f"v{lpn}")
        for lpn in range(4):
            self.st.write_host(lpn, f"u{lpn}")
        self.assertEqual(self._state()["stats"]["free_pages"], FREE_FLOOR)
        with self.assertRaises(FlashError) as ctx:
            self.st.write_host(5, "should-fail")
        self.assertIn("至少保留", str(ctx.exception))
        # 原值保留，统计不增
        self.assertEqual(self.st.read_page(5)["content"], "v5")
        self.assertEqual(self._state()["stats"]["host_writes"], 20)
        self.assertEqual(self._state()["stats"]["free_pages"], FREE_FLOOR)

    # 4. 样例2：混合块回收，搬迁 2 页后才允许擦除 ---------------------------
    def test_04_gc_relocation_then_erase(self):
        self.st.seed_demo_2()
        s = self._state()
        # B0: PPN0/1 INVALID, PPN2/3 VALID(LPN2,LPN3)
        self.assertEqual(self._page(0)["state"], INVALID)
        self.assertEqual(self._page(1)["state"], INVALID)
        self.assertEqual(self._page(2)["state"], VALID)
        self.assertEqual(self._page(3)["state"], VALID)
        self.assertEqual(s["stats"]["free_pages"], 6)

        r1 = self.st.gc_step()  # 选块 + 处理 offset0（失效页跳过）
        self.assertTrue(self._state()["gc"]["active"])
        self.assertEqual(r1["block_id"], 0)
        self.assertEqual(r1["action"], "skipped_invalid")

        r2 = self.st.gc_step()  # offset1 失效页跳过
        self.assertEqual(r2["action"], "skipped_invalid")

        r3 = self.st.gc_step()  # offset2 有效页 LPN2 搬迁
        self.assertEqual(r3["action"], "relocated")
        self.assertEqual(r3["lpn"], 2)
        self.assertNotEqual(self.st.read_page(2)["ppn"], 2)
        self.assertEqual(self.st.read_page(2)["content"], "v2")
        self.assertEqual(self._page(2)["state"], INVALID)

        r4 = self.st.gc_step()  # offset3 有效页 LPN3 搬迁
        self.assertEqual(r4["action"], "relocated")
        r5 = self.st.gc_step()  # 4 页处理完毕，块内无有效页，擦除
        self.assertEqual(r5["action"], "erased")
        self.assertEqual(r5["erases"], 1)
        for ppn in range(4):
            self.assertEqual(self._page(ppn)["state"], FREE)
        s = self._state()
        self.assertFalse(s["gc"]["active"])
        self.assertEqual(s["stats"]["relocation_writes"], 2)
        self.assertEqual(s["blocks"][0]["erases"], 1)
        # 搬迁后逻辑读仍然正确
        for lpn in range(LPN_COUNT):
            self.assertEqual(self.st.read_page(lpn)["content"],
                             "v0-new" if lpn == 0 else
                             "v1-new" if lpn == 1 else f"v{lpn}")

    # 5. 回收中改写：保证迁完的写受理，不能保证的拒绝并保留原值 -------------
    def test_05_write_during_gc_admission(self):
        self.st.seed_demo_2()
        self.st.gc_step()  # 选 B0，跳过 PPN0
        self.st.gc_step()  # 跳过 PPN1
        self.st.gc_step()  # 搬迁 LPN2 (PPN2 -> 块外)
        # 此刻 B0 只剩 LPN3(PPN3) 一个有效页；块外空白页从 8 降到 6
        s = self._state()
        self.assertEqual(s["gc"]["block_id"], 0)

        # 把块外空白页消耗到只剩 1 个（块外共 6 个空白页，写 5 次）
        targets = [l for l in range(LPN_COUNT)
                   if l not in (3,)]  # LPN3 的有效页在回收块内，先避开
        used = 0
        for lpn in targets:
            if len(self.st._free_pages(exclude_block=0)) <= 1:
                break
            self.st.write_host(lpn, f"tight-{lpn}")
            used += 1
        self.assertEqual(len(self.st._free_pages(exclude_block=0)), 1)

        before = self.st.read_page(5)
        # 外部 LPN 的写：需求 = 剩余有效1 + 新写1 = 2 > 空白1 => 拒绝
        with self.assertRaises(FlashError) as ctx:
            self.st.write_host(5, "must-be-rejected")
        self.assertIn("空间不足", str(ctx.exception))
        self.assertEqual(self.st.read_page(5), before)  # 原值保留

        # 回收块内 LPN3 的写：旧页即剩余的那 1 个有效页，需求 = 1，受理
        info = self.st.write_host(3, "lpn3-rewrite")
        self.assertEqual(info["accepted"], True)
        self.assertEqual(self.st.read_page(3)["content"], "lpn3-rewrite")
        self.assertEqual(self._page(3)["state"], INVALID)
        # B0 已无有效页：处理完 offset3（失效跳过），再一步擦除
        r = self.st.gc_step()
        self.assertEqual(r["action"], "skipped_invalid")
        r = self.st.gc_step()
        self.assertEqual(r["action"], "erased")

    # 6. 回收中所有落点都在回收块之外 --------------------------------------
    def test_06_writes_never_land_in_reclaim_block(self):
        self.st.seed_demo_2()
        self.st.gc_step()
        reclaim = self._state()["gc"]["block_id"]
        info = self.st.write_host(8, "outside-only")
        self.assertNotEqual(info["block_id"], reclaim)
        # 搬迁落点同样在块外
        r = self.st.gc_step()  # skip PPN1
        r = self.st.gc_step()  # relocate LPN2
        self.assertEqual(r["action"], "relocated")
        self.assertNotEqual(r["new_ppn"] // PAGES_PER_BLOCK, reclaim)

    # 7. 重启续跑：重新打开同一个 DB，回收状态保留并可继续 ------------------
    def test_07_resume_after_restart(self):
        self.st.seed_demo_2()
        self.st.gc_step()  # 选 B0
        self.st.gc_step()  # 跳过 PPN1
        self.st.gc_step()  # 搬迁 LPN2
        gc_before = self._state()["gc"]
        rel_before = self._state()["stats"]["relocation_writes"]
        host_before = self._state()["stats"]["host_writes"]
        self.st.close()

        st2 = FlashStorage(self.db)  # 模拟进程重启
        try:
            s2 = st2.state()
            self.assertTrue(s2["gc"]["active"])
            self.assertEqual(s2["gc"]["block_id"], gc_before["block_id"])
            self.assertEqual(s2["gc"]["next_off"], gc_before["next_off"])
            self.assertEqual(s2["stats"]["relocation_writes"], rel_before)
            self.assertEqual(s2["stats"]["host_writes"], host_before)
            r = st2.gc_step()  # offset3：搬迁 LPN3
            self.assertEqual(r["action"], "relocated")
            self.assertEqual(r["lpn"], 3)
            r = st2.gc_step()  # 哨兵步骤：无有效页，擦除
            self.assertEqual(r["action"], "erased")
            self.assertEqual(st2.read_page(2)["content"], "v2")
            self.assertEqual(st2.read_page(3)["content"], "v3")
        finally:
            st2.close()

    # 8. 选块策略：失效页最多优先，同数取最小块号；无候选时空转 ------------
    def test_08_block_selection_policy(self):
        self.st.seed_demo_1()  # B0/B1 各 4 个失效页
        r = self.st.gc_step()
        self.assertEqual(r["block_id"], 0)
        self._finish_gc()
        r = self.st.gc_step()
        self.assertEqual(r["block_id"], 1)
        self._finish_gc()
        r = self.st.gc_step()
        self.assertEqual(r["action"], "idle_no_candidate")

    # 9. 擦除次数按块累计，擦除后空白页可重新分配 ---------------------------
    def test_09_erase_counts_and_page_reuse(self):
        self.st.seed_demo_1()
        self._finish_gc()  # 擦 B0
        self._finish_gc()  # 擦 B1
        s = self._state()
        self.assertEqual(s["blocks"][0]["erases"], 1)
        self.assertEqual(s["blocks"][1]["erases"], 1)
        self.assertEqual(s["stats"]["total_erases"], 2)
        # 低号空白页优先复用：再次写入应落回 PPN0
        info = self.st.write_host(0, "reuse-test")
        self.assertEqual(info["ppn"], 0)
        self.assertEqual(self.st.read_page(0)["content"], "reuse-test")

    # 10. 无失效页时不能回收；未写入逻辑页读取报错 --------------------------
    def test_10_edge_cases(self):
        self.st.write_host(0, "x")
        r = self.st.gc_step()
        self.assertEqual(r["action"], "idle_no_candidate")
        with self.assertRaises(FlashError):
            self.st.read_page(15)
        with self.assertRaises(FlashError):
            self.st.write_host(99, "bad-lpn")
        with self.assertRaises(FlashError):
            self.st.write_host(0, "   ")

    # 11. 空间压力下端到端：拒绝 -> 回收腾出空间 -> 重新可写 ----------------
    def test_11_pressure_then_gc_frees_space(self):
        for lpn in range(LPN_COUNT):
            self.st.write_host(lpn, f"v{lpn}")
        for lpn in range(4):
            self.st.write_host(lpn, f"u{lpn}")  # 4 空白页，B0 全失效
        with self.assertRaises(FlashError):
            self.st.write_host(10, "blocked")
        self._finish_gc()  # B0 全失效，无搬迁直接擦除，回到 8 空白页
        self.assertEqual(self._state()["stats"]["free_pages"], 8)
        info = self.st.write_host(10, "now-ok")
        self.assertTrue(info["accepted"])
        self.assertEqual(self.st.read_page(10)["content"], "now-ok")

    # 12. 原子切换中途报错：事务回滚，旧卷（含 GC 进度/计数）完整保留 ------
    def test_12_switch_failure_preserves_old_volume_and_gc(self):
        self.st.seed_demo_2()
        self.st.gc_step()  # 选 B0 + 跳过 PPN0
        self.st.gc_step()  # 跳过 PPN1
        self.st.gc_step()  # 搬迁 LPN2，next_off=3，relocation=1

        orig = FlashStorage._write_host_c
        calls = {"n": 0}

        def boom(self, c, lpn, content, *, commit):
            calls["n"] += 1
            if calls["n"] == 7:  # 在建样例事务中途注入错误
                raise RuntimeError("injected switch failure")
            return orig(self, c, lpn, content, commit=commit)

        FlashStorage._write_host_c = boom
        try:
            with self.assertRaises(RuntimeError):
                self.st.switch_volume("demo1")
        finally:
            FlashStorage._write_host_c = orig

        # 新卷未生效：仍是第 2 代 demo2，原回收进度与计数都在
        s = self._state()
        self.assertEqual(s["volume"]["generation"], 2)
        self.assertEqual(s["volume"]["kind"], "demo2")
        self.assertTrue(s["gc"]["active"])
        self.assertEqual(s["gc"]["block_id"], 0)
        self.assertEqual(s["gc"]["next_off"], 3)
        self.assertEqual(s["stats"]["host_writes"], 18)
        self.assertEqual(s["stats"]["relocation_writes"], 1)
        self.assertEqual(self._page(0)["state"], INVALID)
        self.assertEqual(self._page(2)["state"], INVALID)  # LPN2 已搬迁的旧页
        self.assertEqual(self._page(3)["state"], VALID)

        # 连接在回滚后仍可继续原回收流程
        r = self.st.gc_step()
        self.assertEqual(r["action"], "relocated")
        self.assertEqual(r["lpn"], 3)
        r = self.st.gc_step()
        self.assertEqual(r["action"], "erased")
        self.assertEqual(self.st.read_page(3)["content"], "v3")

    # 13. 切换成功后新卷持久化；重新打开（重启）仍是新卷；复位进入新一代 ----
    def test_13_successful_switch_persists_across_restart(self):
        self.assertEqual(self._state()["volume"]["generation"], 1)
        self.assertEqual(self._state()["volume"]["kind"], "blank")

        info = self.st.seed_demo_2()
        self.assertEqual(info["generation"], 2)
        self.assertEqual(self._state()["volume"]["kind"], "demo2")
        self.st.close()

        st2 = FlashStorage(self.db)  # 模拟进程重启
        try:
            s2 = st2.state()
            self.assertEqual(s2["volume"]["generation"], 2)
            self.assertEqual(s2["volume"]["kind"], "demo2")
            self.assertEqual(st2.read_page(0)["content"], "v0-new")

            info = st2.reset()
            self.assertEqual(info["generation"], 3)
            s3 = st2.state()
            self.assertEqual(s3["volume"]["generation"], 3)
            self.assertEqual(s3["volume"]["kind"], "blank")
            self.assertEqual(s3["stats"]["host_writes"], 0)
            self.assertEqual(s3["stats"]["relocation_writes"], 0)
            self.assertEqual(s3["stats"]["total_erases"], 0)
            self.assertEqual(s3["stats"]["free_pages"], TOTAL_PAGES)
            self.assertFalse(s3["gc"]["active"])
            self.assertEqual(len(s3["mappings"]), 0)
            for b in s3["blocks"]:
                self.assertEqual(b["erases"], 0)
                for p in b["pages"]:
                    self.assertEqual(p["state"], FREE)
        finally:
            st2.close()

    # 14. 并发读 vs 反复切换：每次快照都必须是自洽的完整卷 ------------------
    def test_14_concurrent_snapshot_reads_during_switches(self):
        self.st.seed_demo_2()
        errors: list[str] = []
        stop = threading.Event()

        def reader():
            while not stop.is_set():
                try:
                    s = self.st.state()  # 独立快照连接
                    cnt = Counter(p["state"] for b in s["blocks"] for p in b["pages"])
                    self.assertEqual(s["stats"]["free_pages"], cnt[FREE])
                    page_by_ppn = {p["ppn"]: p for b in s["blocks"] for p in b["pages"]}
                    for l in s["lpns"]:
                        if l["ppn"] is not None:
                            p = page_by_ppn[l["ppn"]]
                            self.assertEqual(p["state"], VALID)
                            self.assertEqual(p["lpn"], l["lpn"])
                            self.assertEqual(p["content"], l["content"])
                    if s["gc"]["active"]:
                        self.assertIn(s["gc"]["block_id"], range(BLOCK_COUNT))
                        self.assertGreaterEqual(s["gc"]["next_off"], 0)
                        self.assertLessEqual(s["gc"]["next_off"], PAGES_PER_BLOCK)
                    self.assertIn(
                        s["volume"]["kind"],
                        ("blank", "demo1", "demo2", "legacy"),
                    )
                except Exception as exc:  # noqa: BLE001
                    errors.append(repr(exc))
                    stop.set()
                    return
                time.sleep(0.002)  # 模拟浏览器轮询节奏，避免无意义的线程风暴

        readers = [threading.Thread(target=reader, daemon=True) for _ in range(5)]
        for t in readers:
            t.start()

        kinds = ["blank", "demo1", "demo2", "demo1", "blank", "demo2"]
        for i in range(50):
            self.st.switch_volume(kinds[i % len(kinds)])
            if stop.is_set():
                break
        stop.set()
        for t in readers:
            t.join(timeout=15)
        self.assertEqual(errors, [], f"并发读取发现不一致：{errors[:3]}")

    # 15. 切换期间并发 read_page：要么读到某份完整卷上的合法值，要么报
    #     “未写入”业务错误，绝不能抛 NoneType/游标等底层异常或返回错位页
    def test_15_concurrent_read_page_during_switch(self):
        self.st.seed_demo_2()
        errors: list[str] = []
        stop = threading.Event()

        def reader(thread_lpn: int):
            while not stop.is_set():
                try:
                    r = self.st.read_page(thread_lpn)
                    if not (0 <= r["ppn"] < TOTAL_PAGES) or not isinstance(r["content"], str):
                        errors.append(f"bad read result {r!r}")
                        stop.set()
                        return
                except FlashError:
                    # 切换到 blank 后该 LPN 可能已无映射：业务报错可以接受
                    pass
                except Exception as exc:  # noqa: BLE001
                    errors.append(repr(exc))
                    stop.set()
                    return

        readers = [
            threading.Thread(target=reader, args=(lpn,), daemon=True)
            for lpn in (0, 3, 7, 15)
        ]
        for t in readers:
            t.start()
        for i in range(60):
            self.st.switch_volume("demo2" if i % 2 else "blank")
            if stop.is_set():
                break
        stop.set()
        for t in readers:
            t.join(timeout=15)
        self.assertEqual(errors, [], f"并发读页异常：{errors[:3]}")

        # 切换风暴结束后，最终卷上所有已映射 LPN 的读值必须与状态快照一致
        final = self._state()
        kind = final["volume"]["kind"]
        if kind == "demo2":
            for lpn in range(LPN_COUNT):
                self.assertEqual(
                    self.st.read_page(lpn)["content"], final["lpns"][lpn]["content"]
                )
        else:
            self.assertEqual(kind, "blank")
            with self.assertRaises(FlashError):
                self.st.read_page(0)


@unittest.skipUnless(HAVE_FLASK, "环境未安装 Flask，跳过 HTTP 层测试")
class HttpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "http.db")
        from app import create_app

        self.app = create_app(self.db)
        self.client = self.app.test_client()

    def tearDown(self):
        self.app.extensions["storage"].close()
        self.tmp.cleanup()

    def test_http_write_read_gc_and_reject(self):
        r = self.client.post("/write", data={"lpn": "0", "content": "web-hello"})
        self.assertEqual(r.status_code, 302)
        r = self.client.post("/read", data={"lpn": "0"})
        self.assertEqual(r.status_code, 302)
        # JSON API 路径
        r = self.client.post(
            "/write",
            data={"lpn": "0", "content": "web-world"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])
        r = self.client.get("/api/state")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["state"]["stats"]["host_writes"], 2)
        # 演练样例 + 回收 API
        r = self.client.post("/demo/2", headers={"Accept": "application/json"})
        self.assertEqual(r.status_code, 200)
        for _ in range(7):
            r = self.client.post("/gc", headers={"Accept": "application/json"})
            self.assertEqual(r.status_code, 200)
            if r.get_json()["info"].get("action") == "erased":
                break
        else:
            self.fail("回收未在预期步数内擦除")
        s = self.client.get("/api/state").get_json()["state"]
        self.assertFalse(s["gc"]["active"])
        self.assertEqual(s["stats"]["relocation_writes"], 2)
        # 拒绝写入返回 409
        for lpn in range(LPN_COUNT):
            self.client.post("/write", data={"lpn": str(lpn), "content": "x"})
        for lpn in range(4):
            self.client.post("/write", data={"lpn": str(lpn), "content": "y"})
        r = self.client.post(
            "/write",
            data={"lpn": "5", "content": "no-room"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r.status_code, 409)
        self.assertFalse(r.get_json()["ok"])

    def test_http_index_renders(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("虚拟闪存卷", r.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
