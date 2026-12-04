import asyncio
import base64
import json
import logging
import os
import sys
import time
import traceback
from typing import Optional

import requests
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel
from playwright.async_api import async_playwright, TimeoutError as PWTimeout

DASHBOARD = "https://dashboard.webshare.io"
API = "https://proxy.webshare.io"
LOGIN_URL = f"{DASHBOARD}/login"
LOGIN_API = f"{API}/api/v2/login/"
PROFILE_API = f"{API}/api/v2/profile/"
WS_UA = "WebshareDashboard/3148323491"

SLOW_MO = 0
NAV_TIMEOUT = 45000
POST_BOOT_WAIT = 3000
POST_CLICK_WAIT = 800
HEADLESS = True

logging.basicConfig(
    stream=sys.stdout,
    level=logging.DEBUG,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logging.getLogger("playwright").setLevel(logging.DEBUG)
logging.getLogger("asyncio").setLevel(logging.INFO)
log = logging.getLogger("ws.login")

_login_lock = asyncio.Lock()

app = FastAPI(title="webshare-login")


class LoginReq(BaseModel):
    email: str
    password: str


class LoginResp(BaseModel):
    ssotoken: str
    profile: dict


def _mask(s: str, keep: int = 4) -> str:
    if not s:
        return "<empty>"
    if len(s) <= keep * 2:
        return "*" * len(s)
    return f"{s[:keep]}{'*' * (len(s) - keep * 2)}{s[-keep:]}"


def _mask_email(e: str) -> str:
    if "@" not in e:
        return _mask(e)
    local, domain = e.split("@", 1)
    return f"{_mask(local, 2)}@{domain}"


def _b64_png(data: bytes) -> str:
    return base64.b64encode(data).decode() if data else ""


STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'plugins', {
    get: () => [1, 2, 3, 4, 5],
});
Object.defineProperty(navigator, 'languages', {
    get: () => ['en-US', 'en'],
});
const origUA = navigator.userAgent;
if (origUA.includes('HeadlessChrome')) {
    Object.defineProperty(navigator, 'userAgent', {
        get: () => origUA.replace('HeadlessChrome', 'Chrome'),
    });
}
if (navigator.userAgentData) {
    Object.defineProperty(navigator.userAgentData, 'brands', {
        get: () => [
            { brand: 'Chromium', version: '158' },
            { brand: 'Google Chrome', version: '158' },
            { brand: 'Not.A/Brand', version: '24' },
        ],
    });
    Object.defineProperty(navigator.userAgentData, 'mobile', {
        get: () => true,
    });
    Object.defineProperty(navigator.userAgentData, 'platform', {
        get: () => 'Android',
    });
}
if (navigator.permissions) {
    const origQuery = navigator.permissions.query.bind(navigator.permissions);
    navigator.permissions.query = (params) => {
        if (params.name === 'notifications') {
            return Promise.resolve({ state: 'denied' });
        }
        return origQuery(params);
    };
}
const getParameter = WebGLRenderingContext.prototype.getParameter;
WebGLRenderingContext.prototype.getParameter = function(p) {
    if (p === 37445) return 'Google Inc. (Qualcomm)';
    if (p === 37446) return 'ANGLE (Qualcomm, Adreno (TM) 640, OpenGL ES 3.2)';
    return getParameter.call(this, p);
};
"""


@app.middleware("http")
async def request_logger(request: Request, call_next):
    rid = os.urandom(4).hex()
    request.state.rid = rid
    t0 = time.monotonic()
    log.info("req.start rid=%s %s %s", rid, request.method, request.url.path)
    hdrs = {k: v for k, v in request.headers.items()}
    for secret_key in ("authorization", "x-service-secret", "cookie"):
        if secret_key in hdrs:
            hdrs[secret_key] = _mask(hdrs[secret_key], 6)
    log.debug("req.headers rid=%s %s", rid, json.dumps(hdrs))
    try:
        resp = await call_next(request)
    except Exception as e:
        log.error("req.exception rid=%s %s: %s", rid, type(e).__name__, e)
        log.error("req.traceback rid=%s\n%s", rid, traceback.format_exc())
        raise
    dt = (time.monotonic() - t0) * 1000
    log.info("req.end rid=%s status=%s dur_ms=%.1f", rid, resp.status_code, dt)
    resp.headers["x-request-id"] = rid
    return resp


@app.get("/healthz")
async def healthz():
    return {"ok": True}


def _verify_token(token: str) -> Optional[dict]:
    log.info("verify.start token=%s", _mask(token))
    t0 = time.monotonic()
    try:
        r = requests.get(
            PROFILE_API,
            headers={
                "authorization": f"Token {token}",
                "x-webshare-user-agent": WS_UA,
                "origin": DASHBOARD,
                "referer": f"{DASHBOARD}/",
                "accept": "application/json",
            },
            timeout=15,
        )
        dt = (time.monotonic() - t0) * 1000
        log.info("verify.resp status=%s dur_ms=%.1f", r.status_code, dt)
        log.debug("verify.body %.800s", r.text)
        if r.status_code == 200:
            return r.json()
    except requests.RequestException as e:
        log.error("verify.error %s: %s", type(e).__name__, e)
        log.error("verify.traceback\n%s", traceback.format_exc())
    return None


async def _browser_login(email: str, password: str, rid: str) -> str:
    token_holder: dict = {"token": None, "2fa": None, "login_body": None}
    console_lines: list = []
    page_errors: list = []
    failed_requests: list = []
    login_responses: list = []

    log.info("browser.launch rid=%s headless=%s slow_mo=%s", rid, HEADLESS, SLOW_MO)
    t_browser = time.monotonic()

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=HEADLESS,
            slow_mo=SLOW_MO,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
                "--no-default-browser-check",
                "--disable-features=IsolateOrigins,site-per-process",
                "--disable-web-security",
            ],
        )
        log.info("browser.launch.ok rid=%s dur_ms=%.1f", rid, (time.monotonic() - t_browser) * 1000)

        ctx = await browser.new_context(
            viewport={"width": 412, "height": 915},
            locale="en-US",
            user_agent=(
                "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/158.0.0.0 Mobile Safari/537.36"
            ),
            extra_http_headers={
                "sec-ch-ua": '"Chromium";v="158", "Not.A/Brand";v="24", "Google Chrome";v="158"',
                "sec-ch-ua-mobile": "?1",
                "sec-ch-ua-platform": '"Android"',
            },
        )
        await ctx.add_init_script(STEALTH_JS)
        page = await ctx.new_page()

        page.on("console", lambda m: (
            console_lines.append(f"{m.type}: {m.text}"),
            log.debug("page.console rid=%s %s: %s", rid, m.type, m.text),
        ))

        def _on_page_error(err):
            page_errors.append(str(err))
            log.error("page.error rid=%s %s", rid, err)
        page.on("pageerror", _on_page_error)

        def _on_request_failed(req):
            url = req.url
            if any(x in url for x in ("google-analytics", "analytics.google", "intercom", "googletagmanager", "doubleclick", "facebook", "hotjar")):
                return
            entry = f"{req.method} {url} :: {req.failure}"
            failed_requests.append(entry)
            log.warning("page.request_failed rid=%s %s", rid, entry)
        page.on("requestfailed", _on_request_failed)

        def _on_response(resp):
            if resp.url == LOGIN_API and resp.request.method == "POST":
                async def _capture():
                    try:
                        body = await resp.json()
                    except Exception as e:
                        log.error("login.capture.json_error rid=%s %s", rid, e)
                        return
                    login_responses.append({"status": resp.status, "body": body})
                    log.info("login.resp rid=%s status=%s body=%s",
                             rid, resp.status, json.dumps(body)[:400])
                    tok = body.get("token")
                    if tok:
                        token_holder["token"] = tok
                        token_holder["2fa"] = body.get("2fa_needed")
                        token_holder["login_body"] = body
                asyncio.create_task(_capture())

            if "/api/v2/" in resp.url and resp.url != LOGIN_API:
                log.debug("page.api rid=%s %s %s", rid, resp.status, resp.url)

        page.on("response", _on_response)

        try:
            log.info("page.goto rid=%s url=%s timeout=%s", rid, LOGIN_URL, NAV_TIMEOUT)
            t_goto = time.monotonic()
            await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
            log.info("page.goto.ok rid=%s dur_ms=%.1f", rid, (time.monotonic() - t_goto) * 1000)

            log.info("page.form_wait rid=%s", rid)
            try:
                await page.wait_for_selector(
                    'input[name="email"]', state="visible", timeout=NAV_TIMEOUT
                )
                await page.wait_for_selector(
                    'input[name="password"]', state="visible", timeout=NAV_TIMEOUT
                )
                await page.wait_for_selector(
                    'button[data-testid="signin-button"]', state="visible", timeout=NAV_TIMEOUT
                )
                log.info("page.form_wait.ok rid=%s", rid)
            except PWTimeout as e:
                log.error("page.form_wait.timeout rid=%s %s", rid, e)
                shot = await page.screenshot(full_page=True)
                log.error("page.url rid=%s url=%s", rid, page.url)
                log.error("page.title rid=%s title=%s", rid, await page.title())
                log.error("page.console_dump rid=%s lines=%s", rid, len(console_lines))
                for line in console_lines[-50:]:
                    log.error("  console: %s", line)
                for pe in page_errors:
                    log.error("  pageerror: %s", pe)
                for fr in failed_requests:
                    log.error("  reqfailed: %s", fr)
                raise HTTPException(
                    status_code=502,
                    detail={
                        "error": "form never appeared",
                        "request_id": rid,
                        "page_url": page.url,
                        "page_title": await page.title(),
                        "console": console_lines[-50:],
                        "page_errors": page_errors,
                        "failed_requests": failed_requests,
                        "screenshot_b64": _b64_png(shot),
                    },
                )

            log.info("page.boot_wait rid=%s ms=%s", rid, POST_BOOT_WAIT)
            await page.wait_for_timeout(POST_BOOT_WAIT)

            log.info("form.fill rid=%s email=%s", rid, _mask_email(email))
            await page.fill('input[name="email"]', email)
            await page.wait_for_timeout(200)
            await page.fill('input[name="password"]', password)
            await page.wait_for_timeout(200)

            log.info("form.submit rid=%s", rid)
            t_submit = time.monotonic()
            async with page.expect_response(
                lambda r: r.url == LOGIN_API and r.request.method == "POST",
                timeout=NAV_TIMEOUT,
            ) as resp_info:
                await page.click('button[data-testid="signin-button"]')
            resp = await resp_info.value
            log.info("form.submit.resp rid=%s status=%s dur_ms=%.1f",
                     rid, resp.status, (time.monotonic() - t_submit) * 1000)

            await page.wait_for_timeout(POST_CLICK_WAIT)

            if not token_holder.get("token"):
                log.warning("token.missing rid=%s checking cookies", rid)
                cookies = await ctx.cookies()
                for c in cookies:
                    if c["name"] in ("ssotoken", "newDesignLoginToken") and c["value"]:
                        log.info("cookie.fallback rid=%s name=%s value=%s",
                                 rid, c["name"], _mask(c["value"]))
                        token_holder["token"] = c["value"]
                        break
                    if c["name"] == "datadome":
                        log.warning("cookie.datadome rid=%s value=%s",
                                    rid, _mask(c["value"], 8))

            if not token_holder.get("token"):
                log.error("token.absent rid=%s", rid)
                shot = await page.screenshot(full_page=True)
                log.error("page.url rid=%s url=%s", rid, page.url)
                log.error("page.title rid=%s title=%s", rid, await page.title())
                log.error("page.console_dump rid=%s lines=%s", rid, len(console_lines))
                for line in console_lines[-50:]:
                    log.error("  console: %s", line)
                for e in page_errors:
                    log.error("  pageerror: %s", e)
                for f in failed_requests:
                    log.error("  reqfailed: %s", f)
                for lr in login_responses:
                    log.error("  loginresp: %s", json.dumps(lr)[:400])
                raise HTTPException(
                    status_code=502,
                    detail={
                        "error": "login failed: no token captured",
                        "request_id": rid,
                        "page_url": page.url,
                        "page_title": await page.title(),
                        "console": console_lines[-50:],
                        "page_errors": page_errors,
                        "failed_requests": failed_requests,
                        "login_responses": login_responses,
                        "screenshot_b64": _b64_png(shot),
                    },
                )

            log.info("token.captured rid=%s token=%s 2fa=%s",
                     rid, _mask(token_holder["token"]), token_holder.get("2fa"))
            return token_holder["token"]

        except PWTimeout as e:
            log.error("browser.timeout rid=%s %s", rid, e)
            log.error("page.url rid=%s url=%s", rid, page.url)
            log.error("page.title rid=%s title=%s", rid, await page.title())
            log.error("page.console_dump rid=%s lines=%s", rid, len(console_lines))
            for line in console_lines[-50:]:
                log.error("  console: %s", line)
            for pe in page_errors:
                log.error("  pageerror: %s", pe)
            for fr in failed_requests:
                log.error("  reqfailed: %s", fr)
            for lr in login_responses:
                log.error("  loginresp: %s", json.dumps(lr)[:400])
            shot = b""
            html = ""
            try:
                shot = await page.screenshot(full_page=True)
            except Exception as se:
                log.error("screenshot.error rid=%s %s", rid, se)
            try:
                html = await page.content()
            except Exception as he:
                log.error("content.error rid=%s %s", rid, he)
            log.error("page.html_head rid=%s %.2000s", rid, html)
            raise HTTPException(
                status_code=504,
                detail={
                    "error": f"browser timeout: {e!s}",
                    "request_id": rid,
                    "page_url": page.url,
                    "page_title": await page.title(),
                    "console": console_lines[-50:],
                    "page_errors": page_errors,
                    "failed_requests": failed_requests,
                    "login_responses": login_responses,
                    "screenshot_b64": _b64_png(shot),
                    "html_head": html[:2000],
                },
            )
        except HTTPException:
            raise
        except Exception as e:
            log.error("browser.unexpected rid=%s %s: %s", rid, type(e).__name__, e)
            log.error("browser.traceback rid=%s\n%s", rid, traceback.format_exc())
            shot = b""
            try:
                shot = await page.screenshot(full_page=True)
            except Exception:
                pass
            raise HTTPException(
                status_code=500,
                detail={
                    "error": f"unexpected: {type(e).__name__}: {e!s}",
                    "request_id": rid,
                    "page_url": page.url,
                    "console": console_lines[-50:],
                    "page_errors": page_errors,
                    "failed_requests": failed_requests,
                    "screenshot_b64": _b64_png(shot),
                },
            )
        finally:
            log.info("browser.close rid=%s", rid)
            await browser.close()


@app.post("/login", response_model=LoginResp)
async def login(req: LoginReq, request: Request):
    rid = getattr(request.state, "rid", "?")
    log.info("login.start rid=%s email=%s", rid, _mask_email(req.email))

    async with _login_lock:
        t0 = time.monotonic()
        try:
            token = await _browser_login(req.email, req.password, rid)
        except HTTPException:
            log.warning("login.browser_failed rid=%s dur_ms=%.1f",
                        rid, (time.monotonic() - t0) * 1000)
            raise
        except Exception as e:
            log.error("login.browser_exception rid=%s %s: %s", rid, type(e).__name__, e)
            log.error("login.traceback rid=%s\n%s", rid, traceback.format_exc())
            raise HTTPException(status_code=500, detail=f"unexpected: {e!s}")

        log.info("login.verify rid=%s", rid)
        profile = await asyncio.to_thread(_verify_token, token)
        if not profile:
            log.error("login.verify_failed rid=%s", rid)
            raise HTTPException(status_code=502, detail="token captured but /profile/ rejected it")

        log.info("login.ok rid=%s user_id=%s email=%s dur_ms=%.1f",
                 rid, profile.get("id"), _mask_email(profile.get("email", "")),
                 (time.monotonic() - t0) * 1000)
        return LoginResp(ssotoken=token, profile=profile)