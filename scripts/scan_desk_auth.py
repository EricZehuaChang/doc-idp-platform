"""Local adapter for IDP invitations, login and session validation. No admin routes."""

from __future__ import annotations

from fastapi import HTTPException, Request
from sqlalchemy import select


async def provision(root, host, email):
    """Deliver one invite locally, outside the evidence bundle. No SMTP, no console token."""
    from app.auth import tokens
    from app.db import session_factory
    from app.models import User

    invite = root / "activate.html"
    async with session_factory()() as db:
        account = (await db.scalars(select(User))).one_or_none()
        if account is None:
            account = User(tenant_id="default", email=email, role="operator", email_verified=False)
            db.add(account)
            await db.flush()
        if (account.tenant_id, account.email, account.role, account.active) != (
            "default",
            email,
            "operator",
            True,
        ):
            raise RuntimeError("wrong user for this isolated review")
        if account.email_verified:
            invite.unlink(missing_ok=True)
        elif not invite.exists():
            token = await tokens.issue(db, account, "invite")
            with invite.open("x", encoding="utf8") as output:
                invite.chmod(0o600)
                output.write(
                    f'<!doctype html><meta name="referrer" content="no-referrer"><script>location.replace("http://{host}/#activate={token}")</script>'
                )
        return account.id


async def authorize(request, email):
    """Validate a user session with IDP. Never forward client tenant or reviewer headers."""
    from app.auth import security

    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(401, "请先登录")
    try:
        claims = security.decode_session_token(auth[7:])
    except security.InvalidTokenError:
        raise HTTPException(401, "请重新登录") from None
    if claims.get("sub") != request.app.state.owner:
        raise HTTPException(403, "账号与本批不符")
    # IDP rechecks active status, tenant and epoch against the live user.
    headers = {"Authorization": auth}
    res = await request.app.state.client.get("/api/v1/auth/me", headers=headers)
    if res.status_code != 200:
        raise HTTPException(401, "会话已失效，请重新登录")
    if res.json() != dict(email=email, tenant_id="default", role="operator"):
        raise HTTPException(403, "账号或权限与本批不符")
    return headers


def add_routes(app, root, email):
    invite = root / "activate.html"

    @app.get("/session")
    async def session():
        return dict(
            authenticated_mode=bool(email),
            activation_needed=bool(email and invite.exists()),
            email=email,
        )

    if not email:
        return

    @app.post("/activate")
    @app.post("/login")
    async def enter(request: Request):
        # Do not include posted credentials in validation errors.
        activation = request.url.path == "/activate"
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(400, "无法读取请求") from None
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("password"), str)
            or not 1 <= len(data["password"]) <= 512
        ):
            raise HTTPException(400, "请检查密码长度")
        if activation:
            if (
                not invite.exists()
                or not isinstance(data.get("token"), str)
                or len(data["password"]) < 8
            ):
                raise HTTPException(400, "请使用本机激活入口，密码至少八位")
            body = dict(password=data["password"], token=data["token"])
        else:
            body = dict(password=data["password"], email=email, tenant_id="default")
        response = await app.state.client.post("/api/v1/auth" + request.url.path, json=body)
        if response.status_code != 200:
            if activation:
                raise HTTPException(400, "激活链接已失效或不正确")
            raise HTTPException(401, "登录失败，请核对本机密码")
        result = response.json()
        if result["email"] != email:
            raise HTTPException(403, "账号不匹配")
        if activation:
            invite.unlink(missing_ok=True)
            return {"status": "active"}
        return {"access_token": result["access_token"]}
