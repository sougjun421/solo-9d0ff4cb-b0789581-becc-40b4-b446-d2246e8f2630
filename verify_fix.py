#!/usr/bin/env python3
"""修复验收脚本：原子卷切换 + 一致性快照读 的端到端自测。

覆盖四类场景（与任务要求逐条对应）：

  1. HTTP 并发读取：gunicorn 单 worker + 8 线程（与 Dockerfile CMD 一致），
     10 个读线程持续 GET /api/state 与 GET / 并校验快照自洽，主控循环
     并发执行 /reset、/demo/1、/demo/2、/gc、/write；不得出现 5xx、
     连接错误或“页/映射/计数/GC 进度不属于同一份完整卷”的快照。
  2. 杀进程重启续跑：单进程 Werkzeug 服务载入样例 2 并回收 3 步后
     SIGKILL，重启同一 DB，确认 GC 仍停在 B0 next_off=3，续跑搬迁+擦除，
     16 个逻辑页内容全部正确。
  3. 切换中途进程退出：独立子进程在原子切换事务内（样例写到第 12 次）
     os._exit(137)；重开库后旧卷（第 2 代 demo2、GC next_off=3、
     搬迁计数 1）原样保留，并能续跑完成。
  4. Docker Compose 配置核对：有 docker 则 `docker compose config`；
     无 docker 则解析 YAML 并说明已用相同 gunicorn 命令等价验证。

用法：
  python verify_fix.py            # 跑全部阶段（自动选择 gunicorn）
  python verify_fix.py --quick   # 缩短并发压测时长
  python verify_fix.py _crash_worker <db> <prepare|crash|verify>   # 内部子命令
"""
from __future__ import annotations

import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
WORK_DIR = Path(os.environ.get("VERIFY_WORKDIR", "/tmp/flash-verify"))

# 阶段 1 优先用 Dockerfile 同款 gunicorn；环境没有 gunicorn 时退回 Flask 内置
# 多线程服务（存储层的并发安全不依赖服务器）。
HAS_GUNICORN = importlib.util.find_spec("gunicorn") is not None
DEFAULT_SERVER_MODE = "gunicorn" if HAS_GUNICORN else "werkzeug"

# ---- HTTP 小工具 -----------------------------------------------------------
def _request(base: str, path: str, data: dict | None = None, method: str | None = None):
    url = base + path
    body = None
    headers = {"Accept": "application/json"}
    if data is not None:
        body = urllib.parse.urlencode(data).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        method = method or "POST"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode()
            return resp.status, raw
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def get_json(base: str, path: str = "/api/state"):
    code, raw = _request(base, path, method="GET")
    return code, json.loads(raw)


def post_json(base: str, path: str, data: dict):
    code, raw = _request(base, path, data=data)
    try:
        return code, json.loads(raw)
    except json.JSONDecodeError:
        return code, {"ok": False, "error": f"non-json response: {raw[:200]}"}


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_ready(base: str, timeout: float = 40.0, log_path: Path | None = None) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            code, _ = get_json(base)
            if code == 200:
                return
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.3)
    tail = ""
    if log_path and log_path.exists():
        tail = log_path.read_text(errors="replace")[-2000:]
    raise RuntimeError(f"server not ready at {base}: {last}\n--- server log ---\n{tail}")


# ---- 快照一致性校验 --------------------------------------------------------
def validate_snapshot(s: dict) -> list[str]:
    """任何一份 /api/state 快照都必须是自洽的完整卷。"""
    problems: list[str] = []
    geom = s.get("geometry", {})
    block_count = geom.get("block_count", 6)
    ppb = geom.get("pages_per_block", 4)

    state_counter = Counter(p["state"] for b in s["blocks"] for p in b["pages"])
    if s["stats"]["free_pages"] != state_counter.get("FREE", 0):
        problems.append(
            f"free_pages 计数 {s['stats']['free_pages']} 与实际 FREE 页数 "
            f"{state_counter.get('FREE', 0)} 不一致"
        )
    total_pages = sum(len(b["pages"]) for b in s["blocks"])
    if total_pages != block_count * ppb:
        problems.append(f"物理页总数 {total_pages} != {block_count * ppb}")

    page_by_ppn = {p["ppn"]: p for b in s["blocks"] for p in b["pages"]}
    mapping_ppn = {m["lpn"]: m["ppn"] for m in s["mappings"]}
    for l in s["lpns"]:
        lpn = l["lpn"]
        if (l["ppn"] or None) != mapping_ppn.get(lpn):
            problems.append(f"LPN{lpn} 逻辑表 ppn={l['ppn']} 与 mappings 表 "
                            f"ppn={mapping_ppn.get(lpn)} 不一致")
        if l["ppn"] is not None:
            p = page_by_ppn.get(l["ppn"])
            if p is None:
                problems.append(f"LPN{lpn} 映射到不存在的 PPN{l['ppn']}")
                continue
            if p["state"] != "VALID":
                problems.append(f"LPN{lpn} 映射 PPN{l['ppn']} 状态为 {p['state']}（应为 VALID）")
            if p["lpn"] != lpn:
                problems.append(f"PPN{l['ppn']} 归属 LPN{p['lpn']} 与映射 LPN{lpn} 不一致")
            if p["content"] != l["content"]:
                problems.append(f"LPN{lpn} 页内容与映射页内容不一致")

    gc = s["gc"]
    if gc["active"]:
        bid = gc["block_id"]
        if bid is None or not (0 <= bid < block_count):
            problems.append(f"GC block_id 非法：{bid}")
        if not (0 <= gc["next_off"] <= ppb):
            problems.append(f"GC next_off 越界：{gc['next_off']}")
        b = next((b for b in s["blocks"] if b["block_id"] == gc["block_id"]), None)
        if b is None:
            problems.append(f"GC 回收块 B{gc['block_id']} 不存在")
    vol = s.get("volume", {})
    if vol.get("kind") not in ("blank", "demo1", "demo2", "legacy"):
        problems.append(f"volume.kind 非法：{vol.get('kind')!r}")
    if not isinstance(vol.get("generation"), int) or vol["generation"] < 1:
        problems.append(f"volume.generation 非法：{vol.get('generation')!r}")
    return problems


# ---- 服务进程管理 ----------------------------------------------------------
class Server:
    def __init__(self, db_path: Path, port: int, mode: str = "gunicorn", tag: str = ""):
        self.db_path = db_path
        self.port = port
        self.mode = mode
        self.tag = tag
        self.proc: subprocess.Popen | None = None
        self.log_path = WORK_DIR / f"server-{tag or port}.log"
        self._log_fh = None

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "Server":
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        self._log_fh = open(self.log_path, "wb")
        env = os.environ.copy()
        env["FLASH_DB"] = str(self.db_path)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(PROJECT_DIR) + (os.pathsep + existing_pp if existing_pp else "")
        if self.mode == "gunicorn":
            cmd = [
                sys.executable, "-m", "gunicorn",
                "--bind", f"127.0.0.1:{self.port}",
                "--workers", "1", "--threads", "8",
                "--timeout", "120", "app:app",
            ]
        elif self.mode == "werkzeug":
            cmd = [
                sys.executable, "-c",
                "from app import app; "
                f"app.run(host='127.0.0.1', port={self.port}, threaded=True)",
            ]
        else:
            raise ValueError(self.mode)
        self.proc = subprocess.Popen(
            cmd, cwd=str(PROJECT_DIR), env=env,
            stdout=self._log_fh, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        wait_ready(self.base, log_path=self.log_path)
        return self

    def stop(self, hard: bool = False) -> None:
        if self.proc is None:
            return
        sig = signal.SIGKILL if hard else signal.SIGTERM
        try:
            os.killpg(os.getpgid(self.proc.pid), sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.proc.wait(timeout=10)
        if self._log_fh:
            self._log_fh.close()
            self._log_fh = None
        self.proc = None

    def log_tail(self, n: int = 1500) -> str:
        try:
            return self.log_path.read_text(errors="replace")[-n:]
        except OSError:
            return ""


# ---- 阶段 1：HTTP 并发读取 + 并发切换 --------------------------------------
def phase_concurrency(quick: bool) -> tuple[bool, list[str]]:
    duration = 10 if quick else 18
    n_readers = 8 if quick else 10
    db = WORK_DIR / "concurrency.db"
    if db.exists():
        db.unlink()
    for ext in ("-wal", "-shm"):
        p = Path(str(db) + ext)
        if p.exists():
            p.unlink()
    port = free_port()
    mode = DEFAULT_SERVER_MODE
    mode_desc = ("gunicorn（Dockerfile 同款 CMD：1 worker / 8 threads）"
                 if mode == "gunicorn" else "Flask 内置 threaded 服务（未安装 gunicorn 的等价回退）")
    lines = [f"启动 {mode_desc} @ {port}，"
             f"并发压测 {duration}s / {n_readers} 读线程"]
    srv = Server(db, port, mode=mode, tag="concurrency").start()
    failures: list[str] = []
    try:
        code, j = post_json(srv.base, "/demo/2", {})
        if code != 200 or not j.get("ok"):
            return False, lines + [f"预置样例2失败：{code} {j}"]

        counters = Counter()
        counter_lock = threading.Lock()
        stop = threading.Event()
        error_samples: list[str] = []

        def bump(key: str) -> None:
            with counter_lock:
                counters[key] += 1

        def reader(rid: int) -> None:
            while not stop.is_set():
                try:
                    code, payload = get_json(srv.base)
                    if code != 200:
                        bump("state_http_error")
                        with counter_lock:
                            if len(error_samples) < 10:
                                error_samples.append(f"reader{rid}: /api/state HTTP {code}")
                        continue
                    s = payload["state"]
                    probs = validate_snapshot(s)
                    if probs:
                        bump("snapshot_inconsistent")
                        with counter_lock:
                            if len(error_samples) < 10:
                                error_samples.append(f"reader{rid}: {probs[0]}")
                    else:
                        bump("state_snapshots_ok")
                    if rid % 3 == 0:
                        hcode, html = _request(srv.base, "/", method="GET")
                        if hcode == 200 and "虚拟闪存卷" in html:
                            bump("html_ok")
                        else:
                            bump("html_bad")
                            with counter_lock:
                                error_samples.append(f"reader{rid}: GET / -> {hcode}")
                    if rid % 2 == 0:
                        rc, rj = post_json(srv.base, "/read", {"lpn": str(rid % 16)})
                        if rc == 200 and rj.get("ok"):
                            bump("read_ok")
                        elif rc == 409:
                            bump("read_business_reject")  # 切换到 blank/空间态的正常业务报错
                        else:
                            bump("read_error")
                            with counter_lock:
                                error_samples.append(f"reader{rid}: /read -> {rc} {rj}")
                except Exception as exc:  # noqa: BLE001
                    bump("reader_exception")
                    with counter_lock:
                        if len(error_samples) < 10:
                            error_samples.append(f"reader{rid} exception: {exc!r}")

        threads = [threading.Thread(target=reader, args=(i,), daemon=True)
                   for i in range(n_readers)]
        for t in threads:
            t.start()

        actions = [
            ("/reset", {}),
            ("/demo/1", {}),
            ("/demo/2", {}),
            ("/gc", {}),
            ("/write", {"lpn": "5", "content": "concurrent-write"}),
            ("/write", {"lpn": "12", "content": "another-write"}),
        ]
        end = time.time() + duration
        i = 0
        while time.time() < end:
            path, data = actions[i % len(actions)]
            i += 1
            try:
                code, j = post_json(srv.base, path, data)
                if code == 200 and j.get("ok"):
                    bump("controller_ok")
                elif code == 409:
                    bump("controller_business_409")  # 准入拒绝是正确行为
                else:
                    bump("controller_5xx")
                    with counter_lock:
                        if len(error_samples) < 10:
                            error_samples.append(f"controller {path}: HTTP {code} {str(j)[:200]}")
            except Exception as exc:  # noqa: BLE001
                bump("controller_exception")
                error_samples.append(f"controller {path} exception: {exc!r}")
            time.sleep(0.05)

        stop.set()
        for t in threads:
            t.join(timeout=20)
        time.sleep(0.5)

        lines.append(
            f"  快照校验通过 {counters['state_snapshots_ok']} 次；"
            f"不一致 {counters['snapshot_inconsistent']} 次；"
            f"GET / 200 {counters['html_ok']} / 异常 {counters['html_bad']}；"
            f"/read 成功 {counters['read_ok']}、业务拒绝 {counters['read_business_reject']}、"
            f"异常 {counters['read_error']}"
        )
        lines.append(
            f"  主控动作成功 {counters['controller_ok']} 次、业务 409 "
            f"{counters['controller_business_409']} 次、5xx "
            f"{counters['controller_5xx']} 次、连接异常 {counters['controller_exception']} 次；"
            f"读线程异常 {counters['reader_exception']} 次；state HTTP 错误 "
            f"{counters['state_http_error']} 次"
        )
        if error_samples:
            lines.append("  错误样例：")
            lines.extend("    - " + e for e in error_samples[:8])
            failures.extend(error_samples)
        fatal = (
            counters["snapshot_inconsistent"]
            + counters["state_http_error"]
            + counters["html_bad"]
            + counters["read_error"]
            + counters["reader_exception"]
            + counters["controller_5xx"]
            + counters["controller_exception"]
        )
        ok = fatal == 0
        lines.append("  结论：" + ("PASS —— 并发读取始终落在同一份完整卷，切换无 5xx/报错"
                                  if ok else "FAIL —— 发现并发一致性/可用性问题"))
        if not ok:
            lines.append(srv.log_tail())
        return ok, lines
    finally:
        srv.stop()


# ---- 阶段 2：HTTP 真实 SIGKILL + 重启续跑 ----------------------------------
def phase_restart_drill() -> tuple[bool, list[str]]:
    db = WORK_DIR / "restart.db"
    if db.exists():
        db.unlink()
    for ext in ("-wal", "-shm"):
        p = Path(str(db) + ext)
        if p.exists():
            p.unlink()
    port = free_port()
    lines = [f"单进程 Werkzeug 服务（等价 `python app.py`）DB={db} 端口 {port}"]
    srv = Server(db, port, mode="werkzeug", tag="restart-a").start()
    try:
        post_json(srv.base, "/demo/2", {})
        for _ in range(3):
            post_json(srv.base, "/gc", {})
        code, payload = get_json(srv.base)
        s = payload["state"]
        lines.append(f"  杀进程前：gc={s['gc']} host={s['stats']['host_writes']} "
                     f"reloc={s['stats']['relocation_writes']}")
        if not (s["gc"]["active"] and s["gc"]["block_id"] == 0 and s["gc"]["next_off"] == 3):
            return False, lines + ["FAIL: 预置回收进度不是 B0 next_off=3"]
    finally:
        srv.stop(hard=True)  # SIGKILL，模拟容器/进程中途退出
    time.sleep(1.0)

    srv2 = Server(db, port, mode="werkzeug", tag="restart-b").start()
    try:
        code, payload = get_json(srv2.base)
        s = payload["state"]
        lines.append(f"  重启后：gen={s['volume']['generation']} kind={s['volume']['kind']} "
                     f"gc={s['gc']} host={s['stats']['host_writes']} "
                     f"reloc={s['stats']['relocation_writes']}")
        if not (s["gc"]["active"] and s["gc"]["block_id"] == 0 and s["gc"]["next_off"] == 3):
            lines.append("FAIL: 重启后原回收进度未恢复")
            return False, lines
        last = None
        for _ in range(6):
            code, j = post_json(srv2.base, "/gc", {})
            last = j.get("info", {})
            if last.get("action") in ("erased", "idle_no_candidate"):
                break
        lines.append(f"  续跑末步：{last.get('action')} — {last.get('message')}")
        code, payload = get_json(srv2.base)
        s = payload["state"]
        if s["gc"]["active"] or s["blocks"][0]["erases"] != 1 or s["stats"]["relocation_writes"] != 2:
            lines.append(f"FAIL: 续跑完成状态错误 gc={s['gc']} B0 erases={s['blocks'][0]['erases']} "
                         f"reloc={s['stats']['relocation_writes']}")
            return False, lines
        expected = {0: "v0-new", 1: "v1-new"}
        bad = []
        for lpn in range(16):
            code, j = post_json(srv2.base, "/read", {"lpn": str(lpn)})
            content = j.get("result", {}).get("content") if j.get("ok") else None
            want = expected.get(lpn, f"v{lpn}")
            if content != want:
                bad.append(f"LPN{lpn}={content!r}!={want!r}")
        if bad:
            lines.append("FAIL: 逻辑页内容校验失败：" + "; ".join(bad))
            return False, lines
        lines.append("  16 个逻辑页重启续跑后全部可读且内容正确；B0 擦除 1 次、搬迁 2 页")
        lines.append("  结论：PASS —— 进程被 SIGKILL 后重启，原回收进度可续跑到完成")
        return True, lines
    finally:
        srv2.stop()


# ---- 阶段 3：切换事务中途 os._exit（子进程），旧卷保留 + 续跑 --------------
def _crash_worker(db: str, mode: str) -> int:
    sys.path.insert(0, str(PROJECT_DIR))
    from storage import FlashStorage  # noqa: E402

    if mode == "prepare":
        st = FlashStorage(db)
        st.seed_demo_2()
        for _ in range(3):
            st.gc_step()
        s = st.state()
        print(json.dumps({"mode": "prepare", "gen": s["volume"]["generation"],
                          "kind": s["volume"]["kind"], "gc": s["gc"],
                          "host": s["stats"]["host_writes"],
                          "reloc": s["stats"]["relocation_writes"]}))
        st.close()
        return 0

    if mode == "crash":
        st = FlashStorage(db)
        orig = FlashStorage._write_host_c
        calls = {"n": 0}

        def crashing(self, c, lpn, content, *, commit):
            calls["n"] += 1
            if calls["n"] == 12:
                print(f"crash-worker: hard exit after {calls['n']} seed writes "
                      f"inside switch transaction", flush=True)
                os._exit(137)
            return orig(self, c, lpn, content, commit=commit)

        FlashStorage._write_host_c = crashing
        st.switch_volume("demo1")
        return 0  # 不会到达

    if mode == "verify":
        st = FlashStorage(db)
        s = st.state()
        report = {"gen": s["volume"]["generation"], "kind": s["volume"]["kind"],
                  "gc": s["gc"], "stats": s["stats"]}
        ok = (
            s["volume"]["generation"] == 2
            and s["volume"]["kind"] == "demo2"
            and s["gc"]["active"] and s["gc"]["block_id"] == 0 and s["gc"]["next_off"] == 3
            and s["stats"]["host_writes"] == 18 and s["stats"]["relocation_writes"] == 1
        )
        if ok:
            r1 = st.gc_step()
            r2 = st.gc_step()
            report["resume"] = [r1.get("action"), r2.get("action")]
            s2 = st.state()
            ok = (r2.get("action") == "erased" and not s2["gc"]["active"]
                  and s2["blocks"][0]["erases"] == 1)
            expected = {0: "v0-new", 1: "v1-new"}
            for lpn in range(16):
                got = st.read_page(lpn)["content"]
                if got != expected.get(lpn, f"v{lpn}"):
                    ok = False
                    report.setdefault("bad", []).append(f"LPN{lpn}:{got!r}")
        print(json.dumps(report, ensure_ascii=False))
        st.close()
        return 0 if ok else 1

    print(f"unknown worker mode {mode}", file=sys.stderr)
    return 2


def phase_crash_switch() -> tuple[bool, list[str]]:
    db = WORK_DIR / "crash-switch.db"
    if db.exists():
        db.unlink()
    for ext in ("-wal", "-shm"):
        p = Path(str(db) + ext)
        if p.exists():
            p.unlink()
    worker = [sys.executable, str(Path(__file__).resolve()), "_crash_worker", str(db)]
    lines = [f"原子切换中断测试 DB={db}"]

    p = subprocess.run(worker + ["prepare"], capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        return False, lines + [f"prepare 失败 rc={p.returncode}", p.stdout, p.stderr]
    lines.append("  旧卷：" + p.stdout.strip().splitlines()[-1])

    p = subprocess.run(worker + ["crash"], capture_output=True, text=True, timeout=60)
    lines.append(f"  切换子进程退出码：{p.returncode}（期望 137 = 中途硬退出）；"
                 f"worker 输出：{p.stdout.strip()[-160:]}")
    if p.returncode != 137:
        return False, lines + ["FAIL: 崩溃子进程未按预期硬退出"]

    p = subprocess.run(worker + ["verify"], capture_output=True, text=True, timeout=60)
    lines.append("  重启核验：" + p.stdout.strip().splitlines()[-1])
    if p.stderr.strip():
        lines.append("  stderr: " + p.stderr.strip()[-300:])
    ok = p.returncode == 0
    lines.append("  结论：" + ("PASS —— 新卷提交前进程退出，旧卷与原 GC 进度完整保留，重启续跑完成"
                              if ok else "FAIL —— 旧卷保留/续跑校验失败"))
    return ok, lines


# ---- 阶段 4：Compose 配置 --------------------------------------------------
def phase_compose() -> tuple[bool, list[str]]:
    lines = ["Docker Compose 配置核对"]
    docker = subprocess.run(["which", "docker"], capture_output=True, text=True)
    if docker.returncode == 0:
        p = subprocess.run(["docker", "compose", "config"], cwd=str(PROJECT_DIR),
                           capture_output=True, text=True, timeout=60)
        if p.returncode == 0:
            lines.append("  PASS：`docker compose config` 通过（本环境有 Docker，"
                         "可用 `docker compose up --build` 启动并在浏览器演示）")
            return True, lines
        lines.append("  `docker compose config` 失败：" + p.stderr[-500:])
        return False, lines
    lines.append("  当前环境未安装 Docker 引擎（无 docker 命令 / 无 /var/run/docker.sock），"
                 "无法实际 `docker compose up --build`。")
    try:
        import yaml  # type: ignore
        cfg = yaml.safe_load((PROJECT_DIR / "docker-compose.yml").read_text())
        svc = cfg["services"]["flash-ssd"]
        assert svc["build"] == "." and svc["ports"] == ["5000:5000"]
        assert svc["environment"]["FLASH_DB"] == "/data/flash.db"
        assert "flash-data" in cfg["volumes"]
        lines.append("  PASS：docker-compose.yml YAML 结构与端口/卷/环境变量配置正确；"
                     + ("阶段 1 已用 Dockerfile 中完全相同的 gunicorn 命令"
                        "（1 worker、8 threads、app:app）完成等价 HTTP 验证。"
                        if HAS_GUNICORN else
                        "本环境未安装 gunicorn，阶段 1 改用 Flask threaded 服务完成"
                        "等价 HTTP 验证；Docker 内仍以 Dockerfile 的 gunicorn CMD 启动。"))
        return True, lines
    except ImportError:
        text = (PROJECT_DIR / "docker-compose.yml").read_text()
        ok = all(token in text for token in
                 ("build: .", '"5000:5000"', "FLASH_DB: /data/flash.db", "flash-data:"))
        lines.append("  " + ("PASS" if ok else "FAIL") +
                     "：docker-compose.yml 关键配置项存在（未安装 PyYAML，仅文本核对）")
        return ok, lines
    except Exception as exc:  # noqa: BLE001
        return False, lines + [f"compose 解析失败：{exc!r}"]


def main() -> int:
    quick = "--quick" in sys.argv
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    report: list[str] = [
        "=" * 72,
        "闪存卷复位/样例载入 原子切换修复 —— 验收自测报告",
        f"时间：{time.strftime('%Y-%m-%d %H:%M:%S')}  Python：{sys.version.split()[0]}",
        f"工作目录：{WORK_DIR}  项目：{PROJECT_DIR}",
        "=" * 72,
    ]
    phases = [
        ("1/4 HTTP 并发读取 vs 复位/样例切换", lambda: phase_concurrency(quick)),
        ("2/4 SIGKILL 后重启续跑（HTTP）", phase_restart_drill),
        ("3/4 切换中途进程退出的原子回滚", phase_crash_switch),
        ("4/4 Docker Compose 配置", phase_compose),
    ]
    results = []
    for title, fn in phases:
        report.append("")
        report.append(f"【阶段 {title}】")
        t0 = time.time()
        try:
            ok, lines = fn()
        except Exception as exc:  # noqa: BLE001
            ok, lines = False, [f"阶段异常：{exc!r}", ]
            import traceback
            lines.append(traceback.format_exc())
        lines.append(f"  耗时 {time.time() - t0:.1f}s")
        report.extend(lines)
        results.append((title, ok))
        print("\n".join(lines), flush=True)

    report.append("")
    report.append("=" * 72)
    report.append("汇总：")
    all_ok = True
    for title, ok in results:
        report.append(f"  [{'PASS' if ok else 'FAIL'}] {title}")
        all_ok = all_ok and ok
    report.append("总体：" + ("全部通过 ✅" if all_ok else "存在失败项 ❌"))
    report.append("=" * 72)
    out = "\n".join(report)
    print("\n" + out)
    (WORK_DIR / "verify-report.txt").write_text(out, encoding="utf-8")
    return 0 if all_ok else 1


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "_crash_worker":
        raise SystemExit(_crash_worker(sys.argv[2], sys.argv[3]))
    raise SystemExit(main())
