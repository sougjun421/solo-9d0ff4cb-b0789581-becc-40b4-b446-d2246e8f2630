#!/usr/bin/env python3
"""演练样例脚本：通过 HTTP 驱动 Web 服务跑完整回收流程。

用法：
  1. 先启动服务：docker compose up --build   （或 python app.py）
  2. python demo.py            # 样例 1：全失效块，零搬迁回收
  3. python demo.py --case 2   # 样例 2：混合块，逐页搬迁后擦除
  4. python demo.py --case 2 --stop-after 3   # 演示中途停掉进程再重启续跑

重启续跑演练（手动）：
  python demo.py --case 2 --stop-after 3
  # 重启：docker compose restart（或重新 python app.py，data/flash.db 保留）
  python demo.py --resume
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("FLASH_BASE", "http://127.0.0.1:5000")


def call(path: str, data: dict | None = None) -> dict:
    req = urllib.request.Request(
        BASE + path,
        data=urllib.parse.urlencode(data).encode() if data else None,
        headers={"Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode())


def state() -> dict:
    with urllib.request.urlopen(BASE + "/api/state", timeout=10) as resp:
        return json.loads(resp.read().decode())["state"]


def show(s: dict) -> None:
    gc = s["gc"]
    gc_text = (
        f"回收中 B{gc['block_id']} 下一位置#{gc['next_off']}"
        if gc["active"] else "回收空闲"
    )
    print(
        f"  主机写={s['stats']['host_writes']} 搬迁写={s['stats']['relocation_writes']} "
        f"总擦除={s['stats']['total_erases']} 空白页={s['stats']['free_pages']} "
        f"(块外 {s['stats']['free_pages_outside_reclaim']}) | {gc_text}"
    )
    for b in s["blocks"]:
        cells = []
        for p in b["pages"]:
            if p["state"] == "VALID":
                cells.append(f"P{p['ppn']}=V(L{p['lpn']})")
            else:
                cells.append(f"P{p['ppn']}={p['state'][0]}")
        print(f"    B{b['block_id']}(擦{b['erases']}): " + " ".join(cells))


def run_case(case: int, stop_after: int | None) -> None:
    print(f"== 载入演练样例 {case} ==")
    call(f"/demo/{case}")
    show(state())
    print("== 逐页推进回收（每次点击只处理一个物理页） ==")
    for i in range(6):
        if stop_after is not None and i >= stop_after:
            print(f"-- 已推进 {stop_after} 步，现在重启服务后执行 python demo.py --resume --case {case}")
            return
        r = call("/gc")
        info = r.get("info", {})
        print(f"  步骤{i + 1}: {info.get('message', r.get('error'))}")
        show(state())
        if info.get("action") in ("erased", "idle_no_candidate"):
            break

    if case == 2:
        print("== 额外演示：改写一个逻辑页，观察旧页失效、新页落到别处 ==")
        r = call("/write", {"lpn": "2", "content": "after-gc"})
        print("  " + (r.get("message") or r.get("error")))
        show(state())


def resume(case: int) -> None:
    print("== 重启后续跑：当前持久化状态 ==")
    show(state())
    for i in range(6):
        r = call("/gc")
        info = r.get("info", {})
        print(f"  续跑步骤: {info.get('message', r.get('error'))}")
        show(state())
        if info.get("action") in ("erased", "idle_no_candidate"):
            break
    print("== 校验逻辑页内容仍可读 ==")
    s = state()
    for l in s["lpns"]:
        if l["content"] is not None:
            print(f"  LPN{l['lpn']} @ P{l['ppn']}: {l['content']}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", type=int, choices=(1, 2), default=1)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--stop-after", type=int, default=None)
    args = ap.parse_args()
    try:
        if args.resume:
            resume(args.case)
        else:
            run_case(args.case, args.stop_after)
    except urllib.error.URLError:
        print(f"无法连接 {BASE}，请先启动服务（docker compose up --build 或 python app.py）")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
