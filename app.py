"""Flask 入口：虚拟闪存卷 Web 控制台。

所有写操作通过进程级 threading.Lock 串行化；SQLite 中的状态保证
进程重启（或容器重建，只要 data/ 卷保留）后可继续未完成的回收。
"""
from __future__ import annotations

import os

from flask import (
    Flask,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from storage import FlashError, FlashStorage

DB_PATH = os.environ.get(
    "FLASH_DB",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "flash.db"),
)


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.secret_key = os.environ.get("FLASH_SECRET", "flash-sim-dev-key")
    storage = FlashStorage(db_path or DB_PATH)
    app.extensions["storage"] = storage
    import threading

    write_lock = threading.Lock()

    @app.after_request
    def _no_store_live_state(resp):
        # 控制台与状态接口始终取最新已提交快照，禁止浏览器启发式缓存
        if request.path in ("/", "/api/state"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.errorhandler(500)
    def _internal_error(exc):
        # 切换事务失败时存储层已回滚、原卷保留；这里保证 JSON 客户端
        # （网页 fetch / demo 脚本）拿到可解析的错误而不是 HTML 500 页。
        original = getattr(exc, "original_exception", exc)
        if _wants_json():
            return (
                jsonify({"ok": False, "error": f"服务器内部错误：{original}（原卷已保留）"}),
                500,
            )
        from flask import flash

        flash(f"服务器内部错误：{original}（切换已回滚，原卷保留）", "error")
        return redirect(url_for("index"))

    def _lpn_from_form() -> int:
        try:
            return int(request.form["lpn"])
        except (KeyError, TypeError, ValueError):
            raise FlashError("逻辑页号必须是整数")

    def _wants_json() -> bool:
        return request.path.startswith("/api/") or (
            request.headers.get("Accept") == "application/json"
        )

    def _handle_error(exc: FlashError, template_ctx: dict | None = None):
        if _wants_json():
            return jsonify({"ok": False, "error": str(exc)}), 409
        from flask import flash

        flash(str(exc), "error")
        if template_ctx is None:
            return redirect(url_for("index"))
        return render_template("index.html", **template_ctx)

    @app.route("/")
    def index():
        return render_template("index.html", s=storage.state())

    @app.route("/api/state")
    def api_state():
        return jsonify({"ok": True, "state": storage.state()})

    @app.route("/write", methods=["POST"])
    def write_page():
        with write_lock:
            try:
                lpn = _lpn_from_form()
                content = request.form.get("content", "")
                info = storage.write_host(lpn, content)
            except FlashError as exc:
                return _handle_error(exc)
            msg = (
                f"写入成功：LPN{lpn} → PPN{info['ppn']}（块 B{info['block_id']}）"
                + (f"，旧页 PPN{info['old_ppn']} 已失效" if info["old_ppn"] is not None else "")
            )
            if request.headers.get("Accept") == "application/json":
                return jsonify({"ok": True, "info": info, "message": msg})
            from flask import flash

            flash(msg, "ok")
            return redirect(url_for("index"))

    @app.route("/read", methods=["POST"])
    def read_page():
        try:
            lpn = _lpn_from_form()
            result = storage.read_page(lpn)
        except FlashError as exc:
            return _handle_error(exc)
        msg = f"读回 LPN{lpn}（物理页 PPN{result['ppn']}）最近成功写入的内容：{result['content']}"
        if request.headers.get("Accept") == "application/json":
            return jsonify({"ok": True, "result": result, "message": msg})
        from flask import flash

        flash(msg, "ok")
        return redirect(url_for("index"))

    @app.route("/gc", methods=["POST"])
    def gc_step():
        with write_lock:
            try:
                info = storage.gc_step()
            except FlashError as exc:
                return _handle_error(exc)
        if request.headers.get("Accept") == "application/json":
            return jsonify({"ok": True, "info": info})
        from flask import flash

        flash(info["message"], "ok" if info.get("action") != "idle_no_candidate" else "warn")
        return redirect(url_for("index"))

    @app.route("/reset", methods=["POST"])
    def reset():
        with write_lock:
            try:
                info = storage.reset()
            except FlashError as exc:
                return _handle_error(exc)
        if request.headers.get("Accept") == "application/json":
            return jsonify({"ok": True, "info": info, "message": info["message"]})
        from flask import flash

        flash("已复位为空白卷（原子切换完成）", "ok")
        return redirect(url_for("index"))

    @app.route("/demo/<int:demo_id>", methods=["POST"])
    def demo(demo_id: int):
        with write_lock:
            try:
                if demo_id == 1:
                    info = storage.seed_demo_1()
                    msg = "已载入演练样例 1：B0、B1 为全失效块，可连续点击回收观察整块擦除"
                elif demo_id == 2:
                    info = storage.seed_demo_2()
                    msg = "已载入演练样例 2：B0 混合 2 失效页 + 2 有效页，逐页回收可观察搬迁"
                else:
                    return _handle_error(FlashError("未知演练样例"))
            except FlashError as exc:
                return _handle_error(exc)
        if request.headers.get("Accept") == "application/json":
            return jsonify({"ok": True, "info": info, "message": msg})
        from flask import flash

        flash(msg, "ok")
        return redirect(url_for("index"))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
