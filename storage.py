"""虚拟闪存卷核心存储层。

几何参数：6 个擦除块 × 每块 4 页 = 24 个物理页，16 个逻辑页。
所有状态持久化在 SQLite 中，进程重启后可继续未完成的回收。
"""
from __future__ import annotations

import os
import sqlite3
import threading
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


class FlashError(Exception):
    """业务层面的可预期错误（如空间不足拒绝写入）。"""


class FlashStorage:
    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or os.environ.get(
            "FLASH_DB",
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "flash.db"),
        )
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        # app 层另有一把 threading.Lock 串行化写操作；连接本身允许跨线程使用
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    # ---- 建表 / 复位 -----------------------------------------------------
    def _init_schema(self) -> None:
        c = self.conn
        c.executescript(
            """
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
            """
        )
        # 全新数据库：写入 6 个块、24 个空白页和初始统计
        if c.execute("SELECT COUNT(*) FROM pages").fetchone()[0] == 0:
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
            c.execute(
                "INSERT INTO stats(key,value) VALUES ('host_writes',0)"
            )
            c.execute(
                "INSERT INTO stats(key,value) VALUES ('relocation_writes',0)"
            )
            self._log("INIT", "虚拟闪存卷初始化：6 块 × 4 页，16 个逻辑页")
        c.commit()

    def reset(self) -> None:
        """清空全部数据并重新初始化（用于演练/测试）。"""
        c = self.conn
        for table in ("logs", "mappings", "pages", "blocks", "gc_status", "stats"):
            c.execute(f"DELETE FROM {table}")
        c.commit()
        self._init_schema()

    # ---- 小工具 ----------------------------------------------------------
    def _log(self, kind: str, message: str) -> None:
        self.conn.execute(
            "INSERT INTO logs(ts, kind, message) VALUES (?,?,?)",
            (datetime.now().strftime("%H:%M:%S"), kind, message),
        )
        self.conn.execute(
            "DELETE FROM logs WHERE id NOT IN "
            "(SELECT id FROM logs ORDER BY id DESC LIMIT ?)",
            (LOG_LIMIT,),
        )

    def _stat(self, key: str) -> int:
        row = self.conn.execute(
            "SELECT value FROM stats WHERE key=?", (key,)
        ).fetchone()
        return row[0] if row else 0

    def _bump_stat(self, key: str, delta: int = 1) -> None:
        self.conn.execute(
            "INSERT INTO stats(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=value+excluded.value",
            (key, delta),
        )

    def _gc(self) -> sqlite3.Row:
        return self.conn.execute(
            "SELECT * FROM gc_status WHERE id=1"
        ).fetchone()

    def _free_pages(self, exclude_block: int | None = None) -> list[sqlite3.Row]:
        """返回空白物理页（可排除回收块），按 ppn 升序，即最先分配低号页。"""
        if exclude_block is None:
            rows = self.conn.execute(
                "SELECT * FROM pages WHERE state=? ORDER BY ppn", (FREE,)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM pages WHERE state=? AND block_id<>? ORDER BY ppn",
                (FREE, exclude_block),
            ).fetchall()
        return rows

    def _valid_count_in_block(self, block_id: int) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM pages WHERE block_id=? AND state=?",
            (block_id, VALID),
        ).fetchone()[0]

    # ---- 读 --------------------------------------------------------------
    def read_page(self, lpn: int) -> dict:
        self._check_lpn(lpn)
        row = self.conn.execute(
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

    # ---- 主机写 ----------------------------------------------------------
    def write_host(self, lpn: int, content: str) -> dict:
        """主机写：成功返回落点信息；空间不足则拒绝且保留原值。"""
        self._check_lpn(lpn)
        if not isinstance(content, str):
            raise FlashError("内容必须是文本")
        content = content.strip()
        if not content:
            raise FlashError("写入内容不能为空")
        if len(content) > MAX_CONTENT:
            raise FlashError(f"内容过长，上限 {MAX_CONTENT} 字符")

        c = self.conn
        gc = self._gc()
        gc_active = bool(gc["active"])
        reclaim_block = gc["block_id"] if gc_active else None

        # 块外空白页（回收中的搬迁和新写都不允许落在回收块内）
        free_outside = self._free_pages(exclude_block=reclaim_block)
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
            v_left = self._valid_count_in_block(reclaim_block)
            # 若本 LPN 的旧有效页就在回收块，本次写会让待迁有效页少 1
            need = v_left if old_in_reclaim else v_left + 1
            if f_out < need:
                self._log(
                    "WRITE-REJECT",
                    f"主机写 LPN{lpn} 被拒绝：块外空白页 {f_out} < 需求 {need}"
                    f"（回收块 B{reclaim_block} 剩余有效页 {v_left}），原值保留",
                )
                c.commit()
                raise FlashError(
                    f"空间不足，写入被拒绝：回收块 B{reclaim_block} 还有 {v_left} 个"
                    f"有效页待搬迁，块外空白页仅 {f_out} 个，需求 {need} 个。"
                    "原内容保持不变。"
                )
        else:
            # 平时：写完后至少保留 4 个空白页
            if f_out < FREE_FLOOR + 1:
                self._log(
                    "WRITE-REJECT",
                    f"主机写 LPN{lpn} 被拒绝：当前空白页 {f_out}，"
                    f"需保留 {FREE_FLOOR} 个空白页，原值保留",
                )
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
        self._bump_stat("host_writes")
        self._log(
            "HOST-WRITE",
            f"主机写 LPN{lpn} -> PPN{dest['ppn']}(B{dest['block_id']})"
            + (f"，旧页 PPN{old_ppn} 失效" if old_ppn is not None else "（首次写）"),
        )
        c.commit()
        return {
            "accepted": True,
            "lpn": lpn,
            "ppn": dest["ppn"],
            "block_id": dest["block_id"],
            "old_ppn": old_ppn,
            "free_after": len(self._free_pages(reclaim_block)),
        }

    # ---- 回收 ------------------------------------------------------------
    def _pick_reclaim_block(self) -> sqlite3.Row | None:
        """挑选含失效页的块：失效页最多优先，同数取块号最小。"""
        return self.conn.execute(
            "SELECT block_id, COUNT(*) AS invalid_n FROM pages "
            "WHERE state=? GROUP BY block_id "
            "HAVING invalid_n > 0 ORDER BY invalid_n DESC, block_id ASC LIMIT 1",
            (INVALID,),
        ).fetchone()

    def gc_step(self) -> dict:
        """推进一步回收；空闲时自动挑选含失效页的块并处理第 1 页。"""
        c = self.conn
        gc = self._gc()

        # 空闲：先选块
        if not gc["active"]:
            cand = self._pick_reclaim_block()
            if cand is None:
                self._log("GC", "回收请求：没有含失效页的块，无需回收")
                c.commit()
                return {"action": "idle_no_candidate", "message": "没有含失效页的块，无需回收"}
            block_id = cand["block_id"]
            valid_n = self._valid_count_in_block(block_id)
            f_out = len(self._free_pages(exclude_block=block_id))
            if f_out < valid_n:
                # 防御性检查：按既有准入不变量不会发生
                raise FlashError(
                    f"无法回收 B{block_id}：块外空白页 {f_out} < 待迁有效页 {valid_n}"
                )
            c.execute(
                "UPDATE gc_status SET active=1, block_id=?, next_off=0 WHERE id=1",
                (block_id,),
            )
            self._log("GC-START",
                      f"选定回收块 B{block_id}（含 {cand['invalid_n']} 个失效页、"
                      f"{valid_n} 个有效页），块外空白页 {f_out} 个")
            gc = self._gc()

        block_id = gc["block_id"]
        offset = gc["next_off"]

        # 哨兵步骤：4 页已处理完，本步专门做“无有效页才能擦除”的检查
        if offset >= PAGES_PER_BLOCK:
            return self._erase_reclaim_block(block_id)

        page = c.execute(
            "SELECT * FROM pages WHERE block_id=? AND page_in_block=?",
            (block_id, offset),
        ).fetchone()
        result = {"block_id": block_id, "offset": offset, "ppn": page["ppn"]}

        if page["state"] == VALID:
            # 搬迁：目标必须是回收块之外的空白页
            free_outside = self._free_pages(exclude_block=block_id)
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
            self._bump_stat("relocation_writes")
            result.update(
                action="relocated",
                lpn=page["lpn"],
                new_ppn=dest["ppn"],
                message=(
                    f"搬迁 LPN{page['lpn']}：PPN{page['ppn']}(B{block_id}) "
                    f"-> PPN{dest['ppn']}(B{dest['block_id']})"
                ),
            )
            self._log("GC-MOVE", result["message"])
        elif page["state"] == INVALID:
            result.update(action="skipped_invalid",
                          message=f"PPN{page['ppn']} 是失效页，直接跳过")
            self._log("GC-SKIP", result["message"])
        else:  # FREE：候选块尾部可能有从未写入的空白页
            result.update(action="skipped_free",
                          message=f"PPN{page['ppn']} 本就是空白页，跳过")
            self._log("GC-SKIP", result["message"])

        next_off = offset + 1
        if next_off >= PAGES_PER_BLOCK:
            # 4 页已逐页处理完：记录哨兵位置，下一步再做擦除检查
            c.execute(
                "UPDATE gc_status SET next_off=? WHERE id=1", (next_off,)
            )
            result.update(finished_pages=True, next_off=next_off,
                          message=result["message"] + "；4 页已全部处理完，下一步执行擦除检查")
        else:
            c.execute(
                "UPDATE gc_status SET next_off=? WHERE id=1", (next_off,)
            )
            result.update(finished=False, next_off=next_off)
        c.commit()
        return result

    def _erase_reclaim_block(self, block_id: int) -> dict:
        """哨兵步骤：确认块内没有有效页后才能整块擦除。"""
        c = self.conn
        valid_left = self._valid_count_in_block(block_id)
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
        self._log("GC-ERASE", result["message"])
        c.commit()
        return result

    # ---- 快照 ------------------------------------------------------------
    def state(self) -> dict:
        c = self.conn
        gc = self._gc()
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

        free_pages = self._free_pages()
        return {
            "geometry": {
                "block_count": BLOCK_COUNT,
                "pages_per_block": PAGES_PER_BLOCK,
                "total_pages": TOTAL_PAGES,
                "lpn_count": LPN_COUNT,
                "free_floor": FREE_FLOOR,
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
                "host_writes": self._stat("host_writes"),
                "relocation_writes": self._stat("relocation_writes"),
                "total_erases": c.execute(
                    "SELECT COALESCE(SUM(erases),0) FROM blocks"
                ).fetchone()[0],
                "free_pages": len(free_pages),
                "free_pages_outside_reclaim": len(
                    self._free_pages(
                        gc["block_id"] if gc["active"] else None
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

    # ---- 演练样例 --------------------------------------------------------
    def seed_demo_1(self) -> None:
        """样例 1：制造两个全失效块，回收时无需搬迁、直接擦除。"""
        self.reset()
        for lpn in range(12):  # 写满 B0/B1/B2
            self.write_host(lpn, f"d{lpn}")
        for lpn in range(4):   # B0 四页全部失效，新副本落入 B3
            self.write_host(lpn, f"u{lpn}")
        for lpn in range(4, 8):  # B1 四页全部失效，新副本落入 B4
            self.write_host(lpn, f"u{lpn}")
        self._log("DEMO", "已载入演练样例 1：B0、B1 为全失效块（回收只需擦除）")
        self.conn.commit()

    def seed_demo_2(self) -> None:
        """样例 2：回收块内有效/失效页混合，需要逐页搬迁后才能擦除。"""
        self.reset()
        for lpn in range(LPN_COUNT):  # 16 个逻辑页各写一次，占满 B0~B3
            self.write_host(lpn, f"v{lpn}")
        self.write_host(0, "v0-new")  # B0 内 PPN0/1 失效，PPN2/3 仍有效
        self.write_host(1, "v1-new")
        self._log(
            "DEMO",
            "已载入演练样例 2：B0 含 2 失效页 + 2 有效页（回收需搬迁 LPN2、LPN3）",
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    @staticmethod
    def _check_lpn(lpn: int) -> None:
        if not isinstance(lpn, int) or not (0 <= lpn < LPN_COUNT):
            raise FlashError(f"逻辑页号必须在 0~{LPN_COUNT - 1} 之间")
