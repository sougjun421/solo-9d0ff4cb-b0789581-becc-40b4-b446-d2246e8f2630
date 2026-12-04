"""虚拟闪存卷核心存储层。

几何参数：6 个擦除块 × 每块 4 页 = 24 个物理页，16 个逻辑页。
所有状态持久化在 SQLite 中，进程重启后可继续未完成的回收。

原子卷切换（网页“复位”与“载入样例”的统一实现）
---------------------------------------------------
一次切换把「清空旧表 → 重建几何/计数/GC 进度 → 写入样例数据」放进
*同一个* SQLite 事务（``BEGIN IMMEDIATE`` … ``COMMIT``）：

- 提交点之前发生任何业务错误、SQL 错误或进程被杀死，事务整体回滚，
  当前生效的旧卷（页状态、映射、计数、回收块与 next_off）原样保留，
  重启后仍可从原进度继续回收；
- 提交是唯一生效点：提交后新卷一次性对外完整可见，之后的读写与回收
  全部落在新卷，进程/容器重启后打开同一个库仍然是新卷；
- 读路径（``read_page`` / ``state``）每次都在*独立连接*的单个读事务
  （一致性快照）内取数，因此一次刷新看到的页内容、LPN→PPN 映射、
  统计计数和 GC 进度永远对应同一份已提交的完整卷，绝不会读到切换
  中途的半成品，也不会因共享连接上的中间状态报错。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime

# ---- 卷几何参数 -----------------------------------------------------------
BLOCK_COUNT = 6
PAGES_PER_BLOCK = 4
TOTAL_PAGES = BLOCK_COUNT * PAGES_PER_BLOCK          # 24
LPN_COUNT = 16                                       # 开放的逻辑页数
FREE_FLOOR = 4                                       # 平时至少保留的空白页数
MAX_CONTENT = 4096
LOG_LIMIT = 200

# 物理页状态
FREE = "FREE"
VALID = "VALID"
INVALID = "INVALID"

# 可切换的卷类型
VOLUME_BLANK = "blank"
VOLUME_DEMO_1 = "demo1"
VOLUME_DEMO_2 = "demo2"
SWITCH_KINDS = (VOLUME_BLANK, VOLUME_DEMO_1, VOLUME_DEMO_2)

VOLUME_LABELS = {
    VOLUME_BLANK: "复位后的空白卷",
    VOLUME_DEMO_1: "演练样例 1（B0/B1 全失效块）",
    VOLUME_DEMO_2: "演练样例 2（B0 混合块搬迁）",
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS blocks (
    block_id INTEGER PRIMARY KEY,
    erases   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pages (
    ppn           INTEGER PRIMARY KEY,
    block_id      INTEGER NOT NULL,
    page_in_block INTEGER NOT NULL,
    state         TEXT NOT NULL,
    lpn           INTEGER,
    content       TEXT
);
CREATE TABLE IF NOT EXISTS mappings (
    lpn INTEGER PRIMARY KEY,
    ppn INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS gc_status (
    id        INTEGER PRIMARY KEY CHECK (id = 1),
    active    INTEGER NOT NULL,
    block_id  INTEGER,
    next_off  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS stats (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS logs (
    id  INTEGER PRIMARY KEY AUTOINCREMENT,
    ts  TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL
);
-- 当前生效卷的代际元数据：每次成功切换 +1，供状态快照与前端跨标签页识别
CREATE TABLE IF NOT EXISTS volume_meta (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    generation  INTEGER NOT NULL DEFAULT 1,
    kind        TEXT NOT NULL DEFAULT 'blank',
    note        TEXT NOT NULL DEFAULT '',
    switched_at TEXT NOT NULL DEFAULT ''
);
"""


class FlashError(Exception):
    """业务层面的可预期错误（如空间不足拒绝写入、非法切换类型）。"""


class FlashStorage:
    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or os.environ.get(
            "FLASH_DB",
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "flash.db"),
        )
        db_dir = os.path.dirname(os.path.abspath(self.db_path))
        os.makedirs(db_dir, exist_ok=True)
        # 进程内写操作互斥（app 层另有一把 write_lock 覆盖 HTTP 路由；
        # 这里再兜底，保证直接使用存储层的多线程调用也不会交叉写事务）。
        self._lock = threading.RLock()
        # 唯一的写连接；所有变更方法在 self._lock 内使用它并显式提交。
        # 读路径不使用它，而是每次开独立快照连接，避免跨线程读到未提交中间态。
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL").fetchone()
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    # ---- 时间 -------------------------------------------------------------
    @staticmethod
    def _now_full() -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _now_log() -> str:
        return datetime.now().strftime("%H:%M:%S")

    # ---- 建表 / 初始卷 ----------------------------------------------------
    def _init_schema(self) -> None:
        c = self.conn
        c.executescript(SCHEMA_SQL)
        fresh = c.execute("SELECT COUNT(*) FROM pages").fetchone()[0] == 0
        if fresh:
            # 全新数据库：写入 6 个块、24 个空白页、初始统计与第 1 代空白卷
            for b in range(BLOCK_COUNT):
                c.execute("INSERT INTO blocks(block_id) VALUES (?)", (b,))
                for k in range(PAGES_PER_BLOCK):
                    ppn = b * PAGES_PER_BLOCK + k
                    c.execute(
                        "INSERT INTO pages(ppn, block_id, page_in_block, state)"
                        " VALUES (?,?,?,?)",
                        (ppn, b, k, FREE),
                    )
            c.execute("INSERT INTO gc_status(id, active, next_off) VALUES (1,0,0)")
            c.execute("INSERT INTO stats(key,value) VALUES ('host_writes',0)")
            c.execute("INSERT INTO stats(key,value) VALUES ('relocation_writes',0)")
            c.execute(
                "INSERT INTO volume_meta(id, generation, kind, note, switched_at)"
                " VALUES (1, 1, 'blank', ?, ?)",
                ("初始空白卷", self._now_full()),
            )
            self._log_c(c, "INIT", "虚拟闪存卷初始化：6 块 × 4 页，16 个逻辑页")
        else:
            # 兼容旧版本数据库（没有 volume_meta）：沿用现有卷，标记为迁移代际
            c.execute(
                "INSERT OR IGNORE INTO volume_meta(id, generation, kind, note, switched_at)"
                " VALUES (1, 1, 'legacy', '由旧版本数据库迁移，沿用现有卷与回收进度', ?)",
                (self._now_full(),),
            )
        c.commit()

    # ---- 读快照连接 -------------------------------------------------------
    def _connect_read(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def _snapshot(self):
        """在单个读事务中返回一份一致性快照连接。

        WAL 下读事务在第一条读语句时确定快照点，之后本事务内所有查询
        （blocks/pages/mappings/gc_status/stats/logs/volume_meta）都看到
        同一个已提交版本；切换事务的提交对快照内读取不可见。
        """
        conn = self._connect_read()
        try:
            conn.execute("BEGIN")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    # ---- 小工具（均接受显式连接，便于把整次切换包进一个事务） -------------
    def _log_c(self, c: sqlite3.Connection, kind: str, message: str) -> None:
        c.execute(
            "INSERT INTO logs(ts, kind, message) VALUES (?,?,?)",
            (self._now_log(), kind, message),
        )
        c.execute(
            "DELETE FROM logs WHERE id NOT IN "
            "(SELECT id FROM logs ORDER BY id DESC LIMIT ?)",
            (LOG_LIMIT,),
        )

    def _stat_c(self, c: sqlite3.Connection, key: str) -> int:
        row = c.execute("SELECT value FROM stats WHERE key=?", (key,)).fetchone()
        return row[0] if row else 0

    def _bump_stat_c(self, c: sqlite3.Connection, key: str, delta: int = 1) -> None:
        c.execute(
            "INSERT INTO stats(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=value+excluded.value",
            (key, delta),
        )

    def _gc_c(self, c: sqlite3.Connection) -> sqlite3.Row | None:
        return c.execute("SELECT * FROM gc_status WHERE id=1").fetchone()

    def _free_pages_c(
        self, c: sqlite3.Connection, exclude_block: int | None = None
    ) -> list[sqlite3.Row]:
        """返回空白物理页（可排除回收块），按 ppn 升序，即最先分配低号页。"""
        if exclude_block is None:
            return c.execute(
                "SELECT * FROM pages WHERE state=? ORDER BY ppn", (FREE,)
            ).fetchall()
        return c.execute(
            "SELECT * FROM pages WHERE state=? AND block_id<>? ORDER BY ppn",
            (FREE, exclude_block),
        ).fetchall()

    def _valid_count_in_block_c(self, c: sqlite3.Connection, block_id: int) -> int:
        return c.execute(
            "SELECT COUNT(*) FROM pages WHERE block_id=? AND state=?",
            (block_id, VALID),
        ).fetchone()[0]

    # 以下无连接参数的包装保留给既有自测/外部脚本直接调用
    def _gc(self) -> sqlite3.Row | None:
        return self._gc_c(self.conn)

    def _free_pages(self, exclude_block: int | None = None) -> list[sqlite3.Row]:
        return self._free_pages_c(self.conn, exclude_block)

    def _valid_count_in_block(self, block_id: int) -> int:
        return self._valid_count_in_block_c(self.conn, block_id)

    def _stat(self, key: str) -> int:
        return self._stat_c(self.conn, key)

    # ---- 读：始终从一份完整的已提交卷取值 --------------------------------
    def read_page(self, lpn: int) -> dict:
        self._check_lpn(lpn)
        with self._snapshot() as c:
            row = c.execute(
                "SELECT p.ppn, p.content, p.state FROM mappings m "
                "JOIN pages p ON p.ppn = m.ppn WHERE m.lpn=?",
                (lpn,),
            ).fetchone()
            if row is None:
                raise FlashError(f"逻辑页 {lpn} 尚未写入，无内容可读")
            if row["state"] != VALID:
                # 理论上不会发生：映射始终指向 VALID 页
                raise FlashError(f"逻辑页 {lpn} 的映射不一致（物理页状态 {row['state']}）")
            return {"lpn": lpn, "ppn": row["ppn"], "content": row["content"]}

    # ---- 主机写核心 --------------------------------------------------------
    def write_host(self, lpn: int, content: str) -> dict:
        """主机写：成功返回落点信息；空间不足则拒绝且保留原值。"""
        with self._lock:
            try:
                return self._write_host_c(self.conn, lpn, content, commit=True)
            except BaseException:
                # 拒绝路径已自行提交审计日志；其余异常确保写事务回滚
                if self.conn.in_transaction:
                    self.conn.rollback()
                raise

    def _write_host_c(
        self,
        c: sqlite3.Connection,
        lpn: int,
        content: str,
        *,
        commit: bool,
    ) -> dict:
        """主机写逻辑。commit=False 时不提交（供原子切换在同一事务内建样例）。"""
        self._check_lpn(lpn)
        if not isinstance(content, str):
            raise FlashError("内容必须是文本")
        content = content.strip()
        if not content:
            raise FlashError("写入内容不能为空")
        if len(content) > MAX_CONTENT:
            raise FlashError(f"内容过长，上限 {MAX_CONTENT} 字符")

        gc = self._gc_c(c)
        gc_active = bool(gc["active"])
        reclaim_block = gc["block_id"] if gc_active else None

        # 块外空白页（回收中的搬迁和新写都不允许落在回收块内）
        free_outside = self._free_pages_c(c, exclude_block=reclaim_block)
        f_out = len(free_outside)

        old = c.execute(
            "SELECT m.ppn, p.block_id, p.state FROM mappings m "
            "JOIN pages p ON p.ppn=m.ppn WHERE m.lpn=?",
            (lpn,),
        ).fetchone()
        old_in_reclaim = bool(
            gc_active and old is not None and old["block_id"] == reclaim_block
        )

        # ---- 准入判断：保证回收块剩余有效页一定能迁完 --------------------
        if gc_active:
            v_left = self._valid_count_in_block_c(c, reclaim_block)
            # 若本 LPN 的旧有效页就在回收块，本次写会让待迁有效页少 1
            need = v_left if old_in_reclaim else v_left + 1
            if f_out < need:
                self._log_c(
                    c,
                    "WRITE-REJECT",
                    f"主机写 LPN{lpn} 被拒绝：块外空白页 {f_out} < 需求 {need}"
                    f"（回收块 B{reclaim_block} 剩余有效页 {v_left}），原值保留",
                )
                if commit:
                    c.commit()
                raise FlashError(
                    f"空间不足，写入被拒绝：回收块 B{reclaim_block} 还有 {v_left} 个"
                    f"有效页待搬迁，块外空白页仅 {f_out} 个，需求 {need} 个。"
                    "原内容保持不变。"
                )
        else:
            # 平时：写完后至少保留 4 个空白页
            if f_out < FREE_FLOOR + 1:
                self._log_c(
                    c,
                    "WRITE-REJECT",
                    f"主机写 LPN{lpn} 被拒绝：当前空白页 {f_out}，"
                    f"需保留 {FREE_FLOOR} 个空白页，原值保留",
                )
                if commit:
                    c.commit()
                raise FlashError(
                    f"空间不足，写入被拒绝：当前空白页仅 {f_out} 个，"
                    f"平时至少保留 {FREE_FLOOR} 个空白页。原内容保持不变。"
                )

        # ---- 落实写入：分配块外最低号空白页 ------------------------------
        dest = free_outside[0]
        old_ppn = old["ppn"] if old is not None else None
        c.execute(
            "UPDATE pages SET state=?, lpn=?, content=? WHERE ppn=?",
            (VALID, lpn, content, dest["ppn"]),
        )
        c.execute(
            "INSERT INTO mappings(lpn,ppn) VALUES(?,?) "
            "ON CONFLICT(lpn) DO UPDATE SET ppn=excluded.ppn",
            (lpn, dest["ppn"]),
        )
        if old_ppn is not None:
            c.execute(
                "UPDATE pages SET state=?, lpn=NULL, content=NULL WHERE ppn=?",
                (INVALID, old_ppn),
            )
        self._bump_stat_c(c, "host_writes")
        self._log_c(
            c,
            "HOST-WRITE",
            f"主机写 LPN{lpn} -> PPN{dest['ppn']}(B{dest['block_id']})"
            + (f"，旧页 PPN{old_ppn} 失效" if old_ppn is not None else "（首次写）"),
        )
        if commit:
            c.commit()
        return {
            "accepted": True,
            "lpn": lpn,
            "ppn": dest["ppn"],
            "block_id": dest["block_id"],
            "old_ppn": old_ppn,
            "free_after": len(self._free_pages_c(c, reclaim_block)),
        }

    # ---- 回收 ------------------------------------------------------------
    def _pick_reclaim_block_c(self, c: sqlite3.Connection) -> sqlite3.Row | None:
        """挑选含失效页的块：失效页最多优先，同数取块号最小。"""
        return c.execute(
            "SELECT block_id, COUNT(*) AS invalid_n FROM pages "
            "WHERE state=? GROUP BY block_id "
            "HAVING invalid_n > 0 ORDER BY invalid_n DESC, block_id ASC LIMIT 1",
            (INVALID,),
        ).fetchone()

    def gc_step(self) -> dict:
        """推进一步回收；空闲时自动挑选含失效页的块并处理第 1 页。"""
        with self._lock:
            try:
                return self._gc_step_c(self.conn)
            except BaseException:
                if self.conn.in_transaction:
                    self.conn.rollback()
                raise

    def _gc_step_c(self, c: sqlite3.Connection) -> dict:
        gc = self._gc_c(c)

        # 空闲：先选块
        if not gc["active"]:
            cand = self._pick_reclaim_block_c(c)
            if cand is None:
                self._log_c(c, "GC", "回收请求：没有含失效页的块，无需回收")
                c.commit()
                return {"action": "idle_no_candidate", "message": "没有含失效页的块，无需回收"}
            block_id = cand["block_id"]
            valid_n = self._valid_count_in_block_c(c, block_id)
            f_out = len(self._free_pages_c(c, exclude_block=block_id))
            if f_out < valid_n:
                # 防御性检查：按既有准入不变量不会发生
                raise FlashError(
                    f"无法回收 B{block_id}：块外空白页 {f_out} < 待迁有效页 {valid_n}"
                )
            c.execute(
                "UPDATE gc_status SET active=1, block_id=?, next_off=0 WHERE id=1",
                (block_id,),
            )
            self._log_c(
                c,
                "GC-START",
                f"选定回收块 B{block_id}（含 {cand['invalid_n']} 个失效页、"
                f"{valid_n} 个有效页），块外空白页 {f_out} 个",
            )
            gc = self._gc_c(c)

        block_id = gc["block_id"]
        offset = gc["next_off"]

        # 哨兵步骤：4 页已处理完，本步专门做“无有效页才能擦除”的检查
        if offset >= PAGES_PER_BLOCK:
            return self._erase_reclaim_block_c(c, block_id)

        page = c.execute(
            "SELECT * FROM pages WHERE block_id=? AND page_in_block=?",
            (block_id, offset),
        ).fetchone()
        result = {"block_id": block_id, "offset": offset, "ppn": page["ppn"]}

        if page["state"] == VALID:
            # 搬迁：目标必须是回收块之外的空白页
            free_outside = self._free_pages_c(c, exclude_block=block_id)
            if not free_outside:
                raise FlashError("回收块外已无空白页，无法搬迁（不应发生，写入准入应已拦截）")
            dest = free_outside[0]
            c.execute(
                "UPDATE pages SET state=?, lpn=?, content=? WHERE ppn=?",
                (VALID, page["lpn"], page["content"], dest["ppn"]),
            )
            c.execute(
                "UPDATE mappings SET ppn=? WHERE lpn=?",
                (dest["ppn"], page["lpn"]),
            )
            c.execute(
                "UPDATE pages SET state=?, lpn=NULL, content=NULL WHERE ppn=?",
                (INVALID, page["ppn"]),
            )
            self._bump_stat_c(c, "relocation_writes")
            result.update(
                action="relocated",
                lpn=page["lpn"],
                new_ppn=dest["ppn"],
                message=(
                    f"搬迁 LPN{page['lpn']}：PPN{page['ppn']}(B{block_id}) "
                    f"-> PPN{dest['ppn']}(B{dest['block_id']})"
                ),
            )
            self._log_c(c, "GC-MOVE", result["message"])
        elif page["state"] == INVALID:
            result.update(action="skipped_invalid",
                          message=f"PPN{page['ppn']} 是失效页，直接跳过")
            self._log_c(c, "GC-SKIP", result["message"])
        else:  # FREE：候选块尾部可能有从未写入的空白页
            result.update(action="skipped_free",
                          message=f"PPN{page['ppn']} 本就是空白页，跳过")
            self._log_c(c, "GC-SKIP", result["message"])

        next_off = offset + 1
        c.execute(
            "UPDATE gc_status SET next_off=? WHERE id=1", (next_off,)
        )
        if next_off >= PAGES_PER_BLOCK:
            # 4 页已逐页处理完：记录哨兵位置，下一步再做擦除检查
            result.update(finished_pages=True, next_off=next_off,
                          message=result["message"] + "；4 页已全部处理完，下一步执行擦除检查")
        else:
            result.update(finished=False, next_off=next_off)
        c.commit()
        return result

    def _erase_reclaim_block_c(self, c: sqlite3.Connection, block_id: int) -> dict:
        """哨兵步骤：确认块内没有有效页后才能整块擦除。"""
        valid_left = self._valid_count_in_block_c(c, block_id)
        if valid_left != 0:
            raise FlashError(f"B{block_id} 仍有 {valid_left} 个有效页，禁止擦除")
        c.execute(
            "UPDATE pages SET state=?, lpn=NULL, content=NULL WHERE block_id=?",
            (FREE, block_id),
        )
        c.execute(
            "UPDATE blocks SET erases=erases+1 WHERE block_id=?", (block_id,)
        )
        c.execute(
            "UPDATE gc_status SET active=0, block_id=NULL, next_off=0 WHERE id=1"
        )
        erases = c.execute(
            "SELECT erases FROM blocks WHERE block_id=?", (block_id,)
        ).fetchone()[0]
        result = {
            "block_id": block_id,
            "action": "erased",
            "finished": True,
            "erases": erases,
            "message": f"B{block_id} 已无有效页，整块擦除完成（该块累计擦除 {erases} 次）",
        }
        self._log_c(c, "GC-ERASE", result["message"])
        c.commit()
        return result

    # ---- 快照：一次返回同一份完整卷的全部状态 -----------------------------
    def state(self) -> dict:
        with self._snapshot() as c:
            gc = self._gc_c(c)
            blocks = []
            for b in range(BLOCK_COUNT):
                pages = [
                    dict(r)
                    for r in c.execute(
                        "SELECT * FROM pages WHERE block_id=? ORDER BY page_in_block",
                        (b,),
                    ).fetchall()
                ]
                erases = c.execute(
                    "SELECT erases FROM blocks WHERE block_id=?", (b,)
                ).fetchone()[0]
                blocks.append({"block_id": b, "erases": erases, "pages": pages})

            lpns = []
            for lpn in range(LPN_COUNT):
                row = c.execute(
                    "SELECT m.ppn, p.content FROM mappings m "
                    "JOIN pages p ON p.ppn=m.ppn WHERE m.lpn=?",
                    (lpn,),
                ).fetchone()
                lpns.append(
                    {
                        "lpn": lpn,
                        "ppn": row["ppn"] if row else None,
                        "content": row["content"] if row else None,
                    }
                )

            free_pages = self._free_pages_c(c)
            meta = c.execute("SELECT * FROM volume_meta WHERE id=1").fetchone()
            return {
                "geometry": {
                    "block_count": BLOCK_COUNT,
                    "pages_per_block": PAGES_PER_BLOCK,
                    "total_pages": TOTAL_PAGES,
                    "lpn_count": LPN_COUNT,
                    "free_floor": FREE_FLOOR,
                },
                "volume": {
                    "generation": meta["generation"] if meta else 0,
                    "kind": meta["kind"] if meta else "unknown",
                    "note": meta["note"] if meta else "",
                    "switched_at": meta["switched_at"] if meta else "",
                },
                "blocks": blocks,
                "lpns": lpns,
                "mappings": [dict(r) for r in c.execute("SELECT * FROM mappings ORDER BY lpn")],
                "gc": {
                    "active": bool(gc["active"]),
                    "block_id": gc["block_id"],
                    "next_off": gc["next_off"],
                },
                "stats": {
                    "host_writes": self._stat_c(c, "host_writes"),
                    "relocation_writes": self._stat_c(c, "relocation_writes"),
                    "total_erases": c.execute(
                        "SELECT COALESCE(SUM(erases),0) FROM blocks"
                    ).fetchone()[0],
                    "free_pages": len(free_pages),
                    "free_pages_outside_reclaim": len(
                        self._free_pages_c(
                            c,
                            gc["block_id"] if gc["active"] else None,
                        )
                    ),
                },
                "logs": [
                    dict(r)
                    for r in c.execute(
                        "SELECT * FROM logs ORDER BY id DESC LIMIT 60"
                    ).fetchall()
                ],
            }

    # ---- 原子卷切换：复位 / 演练样例的统一入口 ----------------------------
    def switch_volume(self, kind: str) -> dict:
        """原子切换到一份完整的新卷，返回新一代元信息。

        整个重建在单个 IMMEDIATE 事务内完成。提交前的任何失败（含进程
        被杀死导致事务未提交）都不会改动当前生效卷；提交后新卷生效并
        持久化，重启后仍使用新卷。
        """
        if kind not in SWITCH_KINDS:
            raise FlashError(f"未知卷类型：{kind!r}（可选 {SWITCH_KINDS}）")
        with self._lock:
            c = self.conn
            if c.in_transaction:
                # 正常路径下公共方法都会自行提交/回滚；这里兜底避免嵌套
                c.rollback()
            c.execute("BEGIN IMMEDIATE")
            generation = 0
            try:
                row = c.execute(
                    "SELECT COALESCE(MAX(generation),0) FROM volume_meta"
                ).fetchone()
                generation = int(row[0]) + 1
                self._build_blank_c(c, generation, kind)
                if kind == VOLUME_DEMO_1:
                    self._seed_demo_1_c(c)
                elif kind == VOLUME_DEMO_2:
                    self._seed_demo_2_c(c)
                # 唯一生效点：原子提交全部表的重建结果
                c.commit()
            except BaseException:
                c.rollback()
                raise
        return {
            "ok": True,
            "generation": generation,
            "kind": kind,
            "message": f"已切换到新卷（第 {generation} 代 · {VOLUME_LABELS[kind]}）",
        }

    def _build_blank_c(
        self, c: sqlite3.Connection, generation: int, kind: str
    ) -> None:
        """在切换事务内清空全部业务表并写入一份完整空白卷骨架。"""
        for table in ("logs", "mappings", "pages", "blocks", "gc_status",
                      "stats", "volume_meta"):
            c.execute(f"DELETE FROM {table}")
        for b in range(BLOCK_COUNT):
            c.execute("INSERT INTO blocks(block_id) VALUES (?)", (b,))
            for k in range(PAGES_PER_BLOCK):
                ppn = b * PAGES_PER_BLOCK + k
                c.execute(
                    "INSERT INTO pages(ppn, block_id, page_in_block, state)"
                    " VALUES (?,?,?,?)",
                    (ppn, b, k, FREE),
                )
        c.execute("INSERT INTO gc_status(id, active, next_off) VALUES (1,0,0)")
        c.execute("INSERT INTO stats(key,value) VALUES ('host_writes',0)")
        c.execute("INSERT INTO stats(key,value) VALUES ('relocation_writes',0)")
        c.execute(
            "INSERT INTO volume_meta(id, generation, kind, note, switched_at)"
            " VALUES (1, ?, ?, ?, ?)",
            (generation, kind, VOLUME_LABELS[kind], self._now_full()),
        )
        self._log_c(
            c,
            "SWITCH",
            f"原子切换到第 {generation} 代卷：{VOLUME_LABELS[kind]}（重建在同一事务内）",
        )

    # ---- 演练样例（均为原子切换，中途失败/退出不留半成品） ----------------
    def _seed_demo_1_c(self, c: sqlite3.Connection) -> None:
        """样例 1：制造两个全失效块，回收时无需搬迁、直接擦除。"""
        for lpn in range(12):  # 写满 B0/B1/B2
            self._write_host_c(c, lpn, f"d{lpn}", commit=False)
        for lpn in range(4):   # B0 四页全部失效，新副本落入 B3
            self._write_host_c(c, lpn, f"u{lpn}", commit=False)
        for lpn in range(4, 8):  # B1 四页全部失效，新副本落入 B4
            self._write_host_c(c, lpn, f"u{lpn}", commit=False)
        self._log_c(
            c, "DEMO",
            "已载入演练样例 1：B0、B1 为全失效块（回收只需擦除）",
        )

    def _seed_demo_2_c(self, c: sqlite3.Connection) -> None:
        """样例 2：回收块内有效/失效页混合，需要逐页搬迁后才能擦除。"""
        for lpn in range(LPN_COUNT):  # 16 个逻辑页各写一次，占满 B0~B3
            self._write_host_c(c, lpn, f"v{lpn}", commit=False)
        self._write_host_c(c, 0, "v0-new", commit=False)  # B0 PPN0/1 失效
        self._write_host_c(c, 1, "v1-new", commit=False)  # PPN2/3 仍有效
        self._log_c(
            c, "DEMO",
            "已载入演练样例 2：B0 含 2 失效页 + 2 有效页（回收需搬迁 LPN2、LPN3）",
        )

    # ---- 网页入口沿用的公开方法 ------------------------------------------
    def reset(self) -> dict:
        """复位为空白卷（原子切换；失败时原卷保留）。"""
        return self.switch_volume(VOLUME_BLANK)

    def seed_demo_1(self) -> dict:
        """载入演练样例 1（原子切换）。"""
        return self.switch_volume(VOLUME_DEMO_1)

    def seed_demo_2(self) -> dict:
        """载入演练样例 2（原子切换）。"""
        return self.switch_volume(VOLUME_DEMO_2)

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    @staticmethod
    def _check_lpn(lpn: int) -> None:
        if not isinstance(lpn, int) or not (0 <= lpn < LPN_COUNT):
            raise FlashError(f"逻辑页号必须在 0~{LPN_COUNT - 1} 之间")
