"""装配层：Flask app 配置、before_request 钩子、上下文、路由模块注册。

路由按模块拆分：
- helpers     共享函数/装饰器（无路由）
- views_auth  login/logout/me/home/health/admin
- views_daily today / deal / deal_delete / deal_records
- views_report report / report.csv / report/delete / report/cell
- views_compare compare / compare/cell / compare.xlsx（手机销量 vs 触客对比）
- views_admin board / bulletin / bulletin.csv / incentive / edits
- views_settings settings

用 register_*(app) 而非 Blueprint：路由名保持原样（today/deal/report…），
模板里的 url_for('today')、request.endpoint=='today' 都不用改。
"""

from __future__ import annotations

import os
import secrets
from datetime import datetime, timedelta

from flask import Flask, g, request, session
from werkzeug.middleware.proxy_fix import ProxyFix

from . import backup, db, db_imei
from . import version as app_version
from .errors import register_errors
from .helpers import (
    brand_settings,
    csrf_protect,
    limit_unauth_body,
    load_user,
    module_flags,
    pin_change_required,
)
from .views_admin import register_admin
from .views_advance import register_advance
from .views_auth import register_auth
from .views_carry import register_carry
from .views_compare import register_compare
from .views_daily import register_daily
from .views_imei import register_imei
from .views_report import register_report
from .views_settings import register_settings

INSECURE_SECRETS = frozenset({"", "store-daily-dev-change-me", "replace-with-random-secret"})

_SECURITY_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    # blob: 给「扫一扫」：拍照后用 URL.createObjectURL 生成临时图喂给解码器
    "img-src 'self' data: blob:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


def create_app(*, testing: bool = False) -> Flask:
    """Create the application without ever supplying a production secret fallback.

    Tests may opt in with ``testing=True``; deployments must provide a private,
    non-placeholder STORE_DAILY_SECRET before this function is called.
    """
    app = Flask(__name__)
    secret = (os.environ.get("STORE_DAILY_SECRET") or "").strip()
    if not testing and secret in INSECURE_SECRETS:
        raise RuntimeError("必须设置随机的 STORE_DAILY_SECRET；拒绝使用缺失、示例或默认密钥")
    if testing and secret in INSECURE_SECRETS:
        secret = secrets.token_urlsafe(32)
    app.config["SECRET_KEY"] = secret
    app.config["TESTING"] = testing
    app.config["TEMPLATES_AUTO_RELOAD"] = bool(testing)
    # 公网 / Cloudflare 后必须开 Secure，否则口令 Cookie 会明文落到 HTTP
    secure = os.environ.get("STORE_DAILY_SECURE", "0") == "1"
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = secure
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=24)
    app.config["SESSION_REFRESH_EACH_REQUEST"] = True
    if not testing and not secure and os.environ.get("STORE_DAILY_SUPPRESS_INSECURE_WARNING", "0") != "1":
        app.logger.warning(
            "STORE_DAILY_SECURE 未开启：登录 Cookie 会走明文 HTTP。生产请走 TLS/Cloudflare，并设 STORE_DAILY_SECURE=1"
        )
    app.config["PREFERRED_URL_SCHEME"] = "https" if secure else "http"
    # 32MiB 是恢复备份的硬上限；multipart 编码有开销，入口上限放宽一点，恰好 32MiB 的合法备份不被 413
    app.config["MAX_CONTENT_LENGTH"] = 34 * 1024 * 1024
    # 容器只对 Caddy 暴露 5055，默认信一层反代，登录日志才能记下真实 IP。
    # 若把 app 端口直接打到公网，必须设 STORE_DAILY_TRUST_PROXY=0，否则头可被伪造。
    if os.environ.get("STORE_DAILY_TRUST_PROXY", "1") == "1":
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)  # type: ignore[method-assign]
    db.init_db()
    backup.prune()

    from .deal import mask_phone

    app.add_template_filter(mask_phone, "mask_phone")

    @app.teardown_appcontext
    def _close_request_conn(exc):
        # 请求级共享连接（见 app/db.py 的 get_db）：请求结束统一关闭
        conn = g.pop("_db_conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 — 关闭失败不影响响应
                pass

    app.before_request(load_user)
    app.before_request(limit_unauth_body)
    app.before_request(csrf_protect)
    app.before_request(pin_change_required)

    @app.after_request
    def _security_headers(resp):
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Content-Security-Policy"] = _SECURITY_CSP
        # 扫一扫走 <input capture>（系统相机）+ 本地解码，不需要网页摄像头权限，
        # 三个能力全部关死。
        resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if request.endpoint != "static":
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.context_processor
    def inject_now():
        # 首次访问就为会话生成 CSRF token，供表单使用
        if "_csrf_token" not in session:
            session["_csrf_token"] = secrets.token_hex(16)
        info = app_version.current()
        brand = brand_settings()
        show_imei_nav = False
        modules = {}
        if getattr(g, "user", None) is not None:
            with db.get_db() as conn:
                show_imei_nav = db_imei.user_in_imei_scope(conn, g.user)
                modules = module_flags(conn)
        return {
            "today_iso": db.today_local().isoformat(),
            "now": datetime.now(db.TZ),
            "csrf_token": session.get("_csrf_token", ""),
            "app_version": info["version"],
            "app_built_at": info["built_at"],
            "app_summary": info["summary"],
            "brand": brand,
            "show_imei_nav": show_imei_nav,
            "modules": modules,
        }

    register_auth(app)
    register_daily(app)
    register_imei(app)
    register_advance(app)
    register_report(app)
    register_compare(app)
    register_admin(app)
    register_carry(app)
    register_settings(app)
    register_errors(app)
    return app


# 生产 app 装配由 wsgi.py 显式调用 create_app()；测试请使用 create_app(testing=True)。
# 本模块不保留全局 app 实例，防止模块导入期提前触碰生产数据库与执行备份清理。
