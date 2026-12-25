#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bot-hosting.net 登录辅助模块（GitHub Actions / Windows）。

顶层只依赖 Python 标准库；playwright、pyautogui 等在真正需要时才导入。
"""

from __future__ import annotations

import math
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from urllib.parse import urlparse

DEFAULT_LOGIN_URL = "https://bot-hosting.net/login?error=disconnect&redirect=/dash/billings"
TURNSTILE_SELECTOR = "input[name='cf-turnstile-response']"
CLOUDFLARE_FRAME_MARK = "challenges.cloudflare.com"
PASSWORD_FIELD_SELECTOR = "#ea-password"
CAPTCHA_TEXT_MARKS = ("please complete the captcha", "请完成人机验证")


class LoginError(RuntimeError):
    """登录流程失败。"""


class HumanVerificationRequired(LoginError):
    """需要人工完成 Cloudflare 人机验证。"""


def _has_captcha_text(text) -> bool:
    lowered = str(text or "").lower()
    return any(mark in lowered for mark in CAPTCHA_TEXT_MARKS)


def classify_turnstile(token, page_text: str, widget_present: bool) -> str:
    """返回 solved / pending_human / absent。"""
    if token is not None and str(token).strip():
        return "solved"
    if widget_present or _has_captcha_text(page_text):
        return "pending_human"
    return "absent"


def _cookie_items(cookies):
    if cookies is None:
        return []
    if isinstance(cookies, dict):
        return [cookies]
    try:
        return list(cookies)
    except TypeError:
        return []


def _cookie_name_value(item):
    if isinstance(item, dict):
        return item.get("name"), item.get("value")
    return getattr(item, "name", None), getattr(item, "value", None)


def is_logged_in(final_url: str, cookies) -> bool:
    """仅当路径为 /dash/billings 且存在非空 session_token 时为 True。"""
    try:
        path = urlparse(str(final_url or "")).path or ""
    except ValueError:
        return False
    if path.rstrip("/") != "/dash/billings":
        return False
    for item in _cookie_items(cookies):
        name, value = _cookie_name_value(item)
        if name == "session_token" and value is not None and str(value).strip():
            return True
    return False


def build_chrome_command(browser_path: str, port: int, profile_dir: str, proxy_server: str = "") -> list[str]:
    """构造独立 Chrome 子进程 argv（无自动化标志、非 headless）。"""
    cmd = [
        str(browser_path),
        "--user-data-dir=" + str(profile_dir),
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-dev-shm-usage",
        "--password-store=basic",
        "--window-size=1366,900",
        "--window-position=0,0",
        "--force-device-scale-factor=1",
        "--remote-debugging-port=" + str(int(port)),
        "--remote-allow-origins=*",
    ]
    proxy = str(proxy_server or "").strip()
    if proxy:
        cmd.append("--proxy-server=" + proxy)
        cmd.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    return cmd


def _is_finite_number(value) -> bool:
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def validate_window_metrics(metrics: dict) -> tuple[bool, str]:
    """校验窗口指标，返回 (ok, reason)。"""
    if not isinstance(metrics, dict):
        return False, "窗口指标异常: 返回类型不是 dict"
    required = (
        "devicePixelRatio",
        "innerWidth",
        "innerHeight",
        "outerWidth",
        "outerHeight",
        "screenX",
        "screenY",
    )
    for key in required:
        if key not in metrics or metrics[key] is None:
            return False, "窗口指标异常: 缺少键 %s" % key
        if not _is_finite_number(metrics[key]):
            return False, "窗口指标异常: %s 不是有限数值" % key
    if float(metrics["devicePixelRatio"]) != 1.0:
        return False, "窗口指标异常: devicePixelRatio=%s 期望 1" % metrics.get("devicePixelRatio")
    if float(metrics["innerWidth"]) <= 0 or float(metrics["innerHeight"]) <= 0:
        return False, "窗口指标异常: inner 宽高非正"
    if float(metrics["outerWidth"]) <= 0 or float(metrics["outerHeight"]) <= 0:
        return False, "窗口指标异常: outer 宽高非正"
    return True, ""


def compute_click_point(metrics: dict, box: dict) -> tuple[int, int]:
    """按 Debian 公式把 iframe 视口坐标换算为屏幕坐标。"""
    ok, reason = validate_window_metrics(metrics)
    if not ok:
        raise LoginError(reason)
    if not isinstance(box, dict):
        raise LoginError("iframe box 类型异常")
    for key in ("x", "y", "width", "height"):
        if key not in box or not _is_finite_number(box[key]):
            raise LoginError("iframe box 含非法数值: %s" % key)
    box_x = float(box["x"])
    box_y = float(box["y"])
    box_w = float(box["width"])
    box_h = float(box["height"])
    if box_w <= 0 or box_h <= 0:
        raise LoginError("iframe box 为空")
    inner_w = float(metrics["innerWidth"])
    inner_h = float(metrics["innerHeight"])
    if not (
        box_x + box_w > 0
        and box_y + box_h > 0
        and box_x < inner_w
        and box_y < inner_h
    ):
        raise LoginError("iframe 不在主视口内")
    offset_x = float(metrics["screenX"]) + math.floor(
        (float(metrics["outerWidth"]) - inner_w) / 2.0
    )
    offset_y = float(metrics["screenY"]) + (
        float(metrics["outerHeight"]) - inner_h
    )
    click_x = int(round(offset_x + box_x + 17.0))
    click_y = int(round(offset_y + box_y + 31.0))
    return click_x, click_y


def cookies_for_selenium(cookies) -> list[dict]:
    """把 Playwright cookies 转换为 Selenium add_cookie 可接受的最小字段。"""
    result = []
    for item in _cookie_items(cookies):
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        value = item.get("value")
        if not name or value is None or not str(value).strip():
            continue
        out = {"name": str(name), "value": str(value)}
        for key in ("path", "domain", "secure", "httpOnly", "sameSite"):
            if key in item and item[key] is not None:
                out[key] = item[key]
        expires = item.get("expires", item.get("expiry"))
        if expires is not None:
            try:
                expires_value = float(expires)
                if math.isfinite(expires_value) and expires_value > 0:
                    out["expiry"] = int(expires_value)
            except (TypeError, ValueError):
                pass
        result.append(out)
    return result


def _safe_page_text(page) -> str:
    try:
        value = page.evaluate("() => (document.body ? document.body.innerText : '')")
        if isinstance(value, str):
            return value
    except Exception:
        pass
    try:
        return page.inner_text("body", timeout=2000) or ""
    except Exception:
        return ""


def _safe_title(page) -> str:
    try:
        return page.title() or ""
    except Exception:
        return ""


def _safe_url(page) -> str:
    try:
        return str(page.url or "")
    except Exception:
        return ""


def _read_cookies(context):
    try:
        return list(context.cookies() or [])
    except Exception:
        return []


def _read_turnstile_token(page) -> str:
    try:
        handle = page.query_selector(TURNSTILE_SELECTOR)
    except Exception:
        return ""
    if handle is None:
        return ""
    getters = (
        lambda: handle.evaluate("(el) => el.value || ''"),
        lambda: handle.input_value(timeout=1000),
        lambda: handle.get_attribute("value"),
    )
    for getter in getters:
        try:
            value = getter()
        except Exception:
            continue
        if value is not None:
            return str(value).strip()
    return ""


def _turnstile_widget_present(page) -> bool:
    try:
        frames = list(page.frames)
    except Exception:
        frames = []
    for frame in frames:
        try:
            if CLOUDFLARE_FRAME_MARK in (frame.url or ""):
                return True
        except Exception:
            continue
    try:
        if page.query_selector(TURNSTILE_SELECTOR) is not None:
            return True
    except Exception:
        pass
    return False


def _snapshot_turnstile(page):
    token = _read_turnstile_token(page)
    text = _safe_page_text(page)
    widget = _turnstile_widget_present(page)
    return token, text, widget


def _click_submit(page, prefer_texts, timeout_ms: int, log) -> bool:
    try:
        buttons = page.locator('button[type="submit"]')
        count = buttons.count()
    except Exception:
        return False
    chosen = None
    fallback = None
    for index in range(count):
        button = buttons.nth(index)
        try:
            if not button.is_visible():
                continue
            label = (button.inner_text(timeout=1500) or "").strip().lower()
        except Exception:
            continue
        if fallback is None:
            fallback = button
        if any(word in label for word in prefer_texts):
            chosen = button
            break
    target = chosen if chosen is not None else fallback
    if target is None:
        return False
    try:
        if not target.is_enabled():
            log("提交按钮当前不可用")
            return False
    except Exception:
        pass
    click_timeout = max(1000, min(int(timeout_ms), 20000))
    try:
        target.click(timeout=click_timeout)
        return True
    except Exception as exc:
        log("点击提交按钮异常: %s" % exc.__class__.__name__)
        return False


def _wait_for_login_outcome(page, context, timeout: float, sleep) -> str:
    deadline = time.time() + max(0.0, float(timeout))
    while True:
        if is_logged_in(_safe_url(page), _read_cookies(context)):
            return "logged_in"
        if time.time() >= deadline:
            return "unknown"
        sleep(min(0.5, max(0.0, deadline - time.time())))


def _wait_for_token_or_login(page, context, timeout: float, sleep) -> str:
    deadline = time.time() + max(0.0, float(timeout))
    while True:
        if is_logged_in(_safe_url(page), _read_cookies(context)):
            return "logged_in"
        if _read_turnstile_token(page):
            return "token"
        if time.time() >= deadline:
            return "timeout"
        sleep(min(0.5, max(0.0, deadline - time.time())))


def _resolve_pending(page, context, turnstile_timeout: float, sleep, clicker, log) -> str:
    for attempt in range(3):
        log("检测到人机验证组件，尝试真实鼠标点击（第 %d/3 轮）" % (attempt + 1))
        try:
            clicked = bool(clicker(page))
        except LoginError:
            raise
        except Exception as exc:
            log("调用 turnstile clicker 异常: %s" % exc.__class__.__name__)
            clicked = False
        if clicked:
            outcome = _wait_for_token_or_login(page, context, turnstile_timeout, sleep)
            if outcome == "logged_in":
                return "logged_in"
            if _read_turnstile_token(page):
                log("已取得 Cloudflare token")
                return "solved"
            log("点击后未在限定时间内取得 Cloudflare token")
        else:
            log("未能定位或点击 Cloudflare 复选框")
        if _read_turnstile_token(page):
            return "solved"
    _safe_save_page_screenshot(page, "turnstile_failed.png")
    raise HumanVerificationRequired("Cloudflare 人机验证未通过（已尝试 3 轮），需要人工验证")


def _result_from_page(page, context) -> dict:
    cookies = _read_cookies(context)
    final_url = _safe_url(page)
    if not is_logged_in(final_url, cookies):
        raise LoginError("登录未成功：未到达 /dash/billings 或缺少 session_token")
    return {
        "cookies": cookies,
        "final_url": final_url,
        "title": _safe_title(page),
    }


def perform_login(
    page,
    context,
    email,
    password,
    *,
    login_url=DEFAULT_LOGIN_URL,
    timeout=90.0,
    turnstile_timeout=30.0,
    sleep=time.sleep,
    turnstile_clicker=None,
    log=print,
) -> dict:
    """在给定 page/context 上执行完整登录状态机。"""
    if log is None:
        log = lambda *args, **kwargs: None
    if turnstile_clicker is None:
        turnstile_clicker = click_turnstile_os
    timeout = float(timeout)
    turnstile_timeout = float(turnstile_timeout)
    timeout_ms = max(1000, int(timeout * 1000))

    try:
        page.goto(login_url, wait_until="domcontentloaded", timeout=timeout_ms)
    except Exception as exc:
        raise LoginError("打开登录页失败: %s" % exc.__class__.__name__) from None

    try:
        page.wait_for_selector("#email", state="visible", timeout=timeout_ms)
    except Exception:
        raise LoginError("未找到可见的邮箱输入框 #email") from None

    try:
        page.fill("#email", email)
    except Exception as exc:
        raise LoginError("填写邮箱输入框失败: %s" % exc.__class__.__name__) from None
    log("已填写邮箱，点击 Continue with email")
    if not _click_submit(page, ("continue",), timeout_ms, log):
        raise LoginError("无法点击 Continue with email 提交按钮")

    try:
        page.wait_for_selector(PASSWORD_FIELD_SELECTOR, state="visible", timeout=timeout_ms)
    except Exception:
        raise LoginError("提交邮箱后未出现可见的密码输入框") from None
    try:
        page.fill(PASSWORD_FIELD_SELECTOR, password)
    except Exception as exc:
        raise LoginError("填写密码输入框失败: %s" % exc.__class__.__name__) from None

    log("填写密码后固定等待 9 秒")
    try:
        page.wait_for_timeout(9000)
    except Exception as exc:
        raise LoginError("等待页面稳定失败: %s" % exc.__class__.__name__) from None

    deadline = time.time() + max(0.0, turnstile_timeout)
    while True:
        token, text, widget = _snapshot_turnstile(page)
        state = classify_turnstile(token, text, widget)
        if state != "absent":
            break
        if time.time() >= deadline:
            _safe_save_page_screenshot(page, "turnstile_failed.png")
            raise HumanVerificationRequired("等待 Cloudflare 组件超时，未点击 Sign in")
        sleep(min(0.5, max(0.0, deadline - time.time())))

    log("Cloudflare 状态: %s" % state)
    if state == "pending_human":
        resolved = _resolve_pending(page, context, turnstile_timeout, sleep, turnstile_clicker, log)
        if resolved == "logged_in":
            return _result_from_page(page, context)

    if not _read_turnstile_token(page):
        _safe_save_page_screenshot(page, "turnstile_failed.png")
        raise HumanVerificationRequired("未取得 Cloudflare token，拒绝提交登录")

    log("已取得 token，点击 Sign in")
    if not _click_submit(page, ("sign in",), min(timeout_ms, 20000), log):
        if is_logged_in(_safe_url(page), _read_cookies(context)):
            return _result_from_page(page, context)
        raise LoginError("无法点击 Sign in 提交按钮")

    outcome = _wait_for_login_outcome(page, context, timeout, sleep)
    if outcome != "logged_in":
        raise LoginError("登录未成功：未到达 /dash/billings 或缺少 session_token")
    return _result_from_page(page, context)


def _read_window_metrics(page) -> dict:
    raw = page.evaluate(
        "() => ({"
        "devicePixelRatio: window.devicePixelRatio, "
        "innerWidth: window.innerWidth, "
        "innerHeight: window.innerHeight, "
        "outerWidth: window.outerWidth, "
        "outerHeight: window.outerHeight, "
        "screenX: window.screenX, "
        "screenY: window.screenY, "
        "screenWidth: window.screen.width, "
        "screenHeight: window.screen.height, "
        "availWidth: window.screen.availWidth, "
        "availHeight: window.screen.availHeight"
        "})"
    )
    if not isinstance(raw, dict):
        raise TypeError("窗口指标返回类型异常")
    keys = (
        "devicePixelRatio",
        "innerWidth",
        "innerHeight",
        "outerWidth",
        "outerHeight",
        "screenX",
        "screenY",
        "screenWidth",
        "screenHeight",
        "availWidth",
        "availHeight",
    )
    return {key: raw.get(key) for key in keys}


def _safe_bounding_box(element, reasons, prefix="iframe "):
    try:
        box = element.bounding_box()
    except Exception as exc:
        reasons.append("%sbounding_box() 异常: %s" % (prefix, exc.__class__.__name__))
        return None
    if not isinstance(box, dict):
        reasons.append("%sbounding_box() 不可用" % prefix)
        return None
    for key in ("x", "y", "width", "height"):
        if not _is_finite_number(box.get(key)):
            reasons.append("%sbounding_box() 含非有限数值" % prefix)
            return None
    width = float(box["width"])
    height = float(box["height"])
    if width <= 0 or height <= 0:
        reasons.append("%sbounding_box() 为空盒" % prefix)
        return None
    return {
        "x": float(box["x"]),
        "y": float(box["y"]),
        "width": width,
        "height": height,
    }


def _locate_visible_turnstile_iframe(page):
    reasons = []
    saw_frame = False
    try:
        frames = list(page.frames)
    except Exception as exc:
        reasons.append("读取 page.frames 失败: %s" % exc.__class__.__name__)
        frames = []
    for frame in frames:
        try:
            frame_url = frame.url or ""
        except Exception as exc:
            reasons.append("读取 frame.url 失败: %s" % exc.__class__.__name__)
            continue
        if CLOUDFLARE_FRAME_MARK not in frame_url:
            continue
        saw_frame = True
        try:
            element = frame.frame_element()
        except Exception as exc:
            reasons.append("frame.frame_element() 异常: %s" % exc.__class__.__name__)
            continue
        if element is None:
            reasons.append("frame.frame_element() 返回 None")
            continue
        try:
            visible = element.is_visible()
        except Exception as exc:
            reasons.append("iframe is_visible() 异常: %s" % exc.__class__.__name__)
            continue
        if not visible:
            reasons.append("iframe 不可见")
            continue
        box = _safe_bounding_box(element, reasons, "iframe ")
        if box is not None:
            return box, reasons, saw_frame
    try:
        iframe = page.query_selector("iframe[src*='%s']" % CLOUDFLARE_FRAME_MARK)
    except Exception as exc:
        reasons.append("兜底 query_selector 异常: %s" % exc.__class__.__name__)
        iframe = None
    if iframe is not None:
        saw_frame = True
        try:
            visible = iframe.is_visible()
        except Exception as exc:
            reasons.append("兜底 iframe is_visible() 异常: %s" % exc.__class__.__name__)
            visible = False
        if visible:
            box = _safe_bounding_box(iframe, reasons, "兜底 iframe ")
            if box is not None:
                return box, reasons, saw_frame
        else:
            reasons.append("兜底 iframe 不可见")
    return None, reasons, saw_frame


_TURNSTILE_DEBUG_SAVED = False


def _safe_save_page_screenshot(page, filename: str) -> None:
    try:
        page.screenshot(path=filename)
    except Exception as exc:
        print("警告: 保存页面截图 %s 失败: %s" % (filename, exc.__class__.__name__))


def _safe_save_desktop_screenshot(filename: str) -> None:
    try:
        import pyautogui

        pyautogui.screenshot(filename)
    except Exception as exc:
        print("警告: 保存整桌面截图 %s 失败: %s" % (filename, exc.__class__.__name__))


def _win32_cursor_pos() -> str:
    if os.name != "nt":
        return "n/a"
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        user32.GetCursorPos.restype = wintypes.BOOL
        point = wintypes.POINT()
        if user32.GetCursorPos(ctypes.byref(point)):
            return "(%d, %d)" % (int(point.x), int(point.y))
        return "unavailable"
    except Exception as exc:
        return "error:%s" % exc.__class__.__name__


def _win32_session_desktop() -> str:
    if os.name != "nt":
        return "n/a"
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        kernel32.ProcessIdToSessionId.restype = wintypes.BOOL
        session_id = wintypes.DWORD(0)
        ok = kernel32.ProcessIdToSessionId(kernel32.GetCurrentProcessId(), ctypes.byref(session_id))
        session_text = str(int(session_id.value)) if ok else "unknown"
        desktop_name = "unknown"
        try:
            user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
            user32.GetThreadDesktop.restype = wintypes.HANDLE
            user32.GetUserObjectInformationW.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                wintypes.LPVOID,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
            ]
            user32.GetUserObjectInformationW.restype = wintypes.BOOL
            hdesk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
            if hdesk:
                buf = ctypes.create_unicode_buffer(256)
                needed = wintypes.DWORD(0)
                if user32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
                    desktop_name = buf.value or "unknown"
        except Exception as exc:
            desktop_name = "error:%s" % exc.__class__.__name__
        return "SessionId=%s Desktop=%s" % (session_text, desktop_name)
    except Exception as exc:
        return "error:%s" % exc.__class__.__name__


def _win32_window_at(x: int, y: int) -> str:
    if os.name != "nt":
        return "n/a"
    try:
        import ctypes
        from ctypes import wintypes

        class _Point(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        user32 = ctypes.windll.user32
        user32.WindowFromPoint.argtypes = [_Point]
        user32.WindowFromPoint.restype = wintypes.HWND
        user32.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
        user32.GetAncestor.restype = wintypes.HWND
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        hwnd = user32.WindowFromPoint(_Point(int(x), int(y)))
        if not hwnd:
            return "none"
        GA_ROOT = 2
        root = user32.GetAncestor(hwnd, GA_ROOT) or hwnd
        class_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(root, class_buf, 256)
        length = max(0, int(user32.GetWindowTextLengthW(root)))
        title_buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(root, title_buf, length + 1)
        title = (title_buf.value or "").strip().replace("\r", " ").replace("\n", " ")
        if len(title) > 80:
            title = title[:80] + "..."
        return "class=%s title=%s" % (class_buf.value or "", title)
    except Exception as exc:
        return "error:%s" % exc.__class__.__name__


def _bring_chrome_to_front(title_hint: str) -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return False
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.SetActiveWindow.argtypes = [wintypes.HWND]
        user32.SetActiveWindow.restype = wintypes.HWND
        user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        user32.AttachThreadInput.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    except Exception:
        return False

    candidates = []
    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd, lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            title_buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, title_buf, length + 1)
            title = title_buf.value or ""
            class_buf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, class_buf, 256)
            class_name = class_buf.value or ""
            if class_name == "Chrome_WidgetWin_1" or "Google Chrome" in title or "Chromium" in title:
                score = 0
                if title_hint and title_hint in title:
                    score += 2
                if class_name == "Chrome_WidgetWin_1":
                    score += 1
                candidates.append((score, hwnd, title))
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(enum_proc_type(_callback), 0)
    except Exception:
        return False
    if not candidates:
        return False
    candidates.sort(key=lambda item: item[0], reverse=True)
    hwnd = candidates[0][1]
    try:
        user32.ShowWindow(hwnd, 9)
        foreground = user32.GetForegroundWindow()
        current_thread = kernel32.GetCurrentThreadId()
        foreground_thread = user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
        target_thread = user32.GetWindowThreadProcessId(hwnd, None)
        if foreground_thread:
            user32.AttachThreadInput(current_thread, foreground_thread, True)
        if target_thread:
            user32.AttachThreadInput(current_thread, target_thread, True)
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            user32.SetActiveWindow(hwnd)
        finally:
            if target_thread:
                user32.AttachThreadInput(current_thread, target_thread, False)
            if foreground_thread:
                user32.AttachThreadInput(current_thread, foreground_thread, False)
        time.sleep(0.2)
        return int(user32.GetForegroundWindow()) == int(hwnd)
    except Exception:
        return False


def click_turnstile_os(page) -> bool:
    """Windows 真实鼠标点击 Cloudflare Turnstile 复选框。"""
    global _TURNSTILE_DEBUG_SAVED
    if os.name != "nt":
        raise LoginError("Windows 真实鼠标点击仅在 Windows 可用")
    deadline = time.time() + 5.0
    reasons = []
    saw_frame = False
    box = None
    while True:
        box, reasons, saw_frame = _locate_visible_turnstile_iframe(page)
        if box is not None:
            break
        if time.time() >= deadline:
            detail = "; ".join(reasons) if reasons else ""
            if saw_frame:
                print("未找到可用的 Cloudflare iframe（曾发现 frame 但不可用）%s" % ((": " + detail) if detail else ""))
            else:
                print("未找到 Cloudflare iframe%s" % ((": " + detail) if detail else ""))
            return False
        time.sleep(min(0.25, max(0.0, deadline - time.time())))

    try:
        metrics = _read_window_metrics(page)
    except Exception as exc:
        print("读取窗口指标失败: %s" % exc.__class__.__name__)
        return False
    ok, reason = validate_window_metrics(metrics)
    if not ok:
        print(reason)
        return False
    try:
        click_x, click_y = compute_click_point(metrics, box)
    except LoginError as exc:
        print("计算点击坐标失败: %s" % exc)
        return False
    except Exception as exc:
        print("计算点击坐标失败: %s" % exc.__class__.__name__)
        return False

    print(
        "Turnstile box: x=%s y=%s width=%s height=%s"
        % (box.get("x"), box.get("y"), box.get("width"), box.get("height"))
    )
    print(
        "Turnstile metrics: devicePixelRatio=%s innerWidth=%s innerHeight=%s outerWidth=%s outerHeight=%s screenX=%s screenY=%s"
        % (
            metrics.get("devicePixelRatio"),
            metrics.get("innerWidth"),
            metrics.get("innerHeight"),
            metrics.get("outerWidth"),
            metrics.get("outerHeight"),
            metrics.get("screenX"),
            metrics.get("screenY"),
        )
    )
    print("Turnstile click point: (%d, %d) %s" % (click_x, click_y, _win32_session_desktop()))

    title = _safe_title(page)
    if not _bring_chrome_to_front(title):
        print("无法将 Chrome 窗口带到前台并确认，未执行点击")
        return False
    if not _TURNSTILE_DEBUG_SAVED:
        _safe_save_page_screenshot(page, "turnstile_debug.png")
        _safe_save_desktop_screenshot("desktop_debug.png")
        _TURNSTILE_DEBUG_SAVED = True
    try:
        import pyautogui
    except Exception as exc:
        print("未能导入 pyautogui: %s" % exc.__class__.__name__)
        return False
    print("光标(移动前): %s" % _win32_cursor_pos())
    try:
        pyautogui.moveTo(click_x, click_y)
        time.sleep(0.5)
        print("光标(moveTo 后): %s" % _win32_cursor_pos())
        pyautogui.mouseDown(button="left")
        try:
            time.sleep(0.15)
        finally:
            try:
                pyautogui.mouseUp(button="left")
            except Exception:
                pass
    except Exception as exc:
        try:
            pyautogui.mouseUp(button="left")
        except Exception:
            pass
        print("真实鼠标点击失败: %s" % exc.__class__.__name__)
        return False
    print(
        "已发送真实鼠标点击: (%d, %d) 光标(点击后): %s 命中窗口: %s"
        % (click_x, click_y, _win32_cursor_pos(), _win32_window_at(click_x, click_y))
    )
    try:
        page.wait_for_timeout(1500)
    except Exception:
        time.sleep(1.5)
    _safe_save_page_screenshot(page, "turnstile_after.png")
    _safe_save_desktop_screenshot("desktop_after.png")
    return True


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _terminate_process(proc, timeout: float = 5.0) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:
        pass
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=timeout)
        return
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=2.0)
    except Exception:
        pass


def _wait_cdp_ready(port: int, timeout: float, proc) -> None:
    url = "http://127.0.0.1:%d/json/version" % int(port)
    deadline = time.time() + max(1.0, float(timeout))
    last_error = ""
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            raise LoginError("Chrome 进程提前退出（返回码 %s）" % proc.returncode)
        try:
            with urllib.request.urlopen(url, timeout=2.0) as response:
                if response.status == 200:
                    return
        except Exception as exc:
            last_error = exc.__class__.__name__
        time.sleep(0.25)
    raise LoginError("等待 Chrome 调试端口就绪超时（%s）" % last_error)


def find_browser() -> str:
    override = os.environ.get("BOT_HOSTING_CHROME", "").strip()
    if override:
        if os.path.isfile(override):
            return override
        raise LoginError("BOT_HOSTING_CHROME 指定的浏览器不存在")
    candidates = []
    if os.name == "nt":
        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env_key, "").strip()
            if not base:
                continue
            candidates.extend(
                [
                    os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
                    os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
                ]
            )
        for name in ("chrome", "msedge"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    else:
        candidates.extend(
            [
                "/usr/bin/google-chrome",
                "/usr/bin/google-chrome-stable",
                "/usr/bin/chromium",
                "/usr/bin/chromium-browser",
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            ]
        )
        for name in ("google-chrome", "chromium", "chromium-browser", "msedge"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    raise LoginError("未找到系统 Chrome/Edge 浏览器（可用 BOT_HOSTING_CHROME 指定路径）")


def _prepare_page(browser, target_url: str, timeout: float):
    timeout_ms = max(1000, int(float(timeout) * 1000))
    try:
        contexts = list(browser.contexts)
    except Exception:
        contexts = []
    context = contexts[0] if contexts else browser.new_context()
    try:
        pages = list(context.pages)
    except Exception:
        pages = []
    page = None
    target_host = urlparse(target_url).netloc.lower()
    for candidate in pages:
        try:
            if target_host and urlparse(candidate.url).netloc.lower() == target_host:
                page = candidate
                break
        except Exception:
            continue
    if page is None:
        page = pages[-1] if pages else context.new_page()
    try:
        context.set_default_timeout(timeout_ms)
    except Exception:
        pass
    try:
        page.set_default_timeout(timeout_ms)
    except Exception:
        pass
    try:
        page.set_default_navigation_timeout(timeout_ms)
    except Exception:
        pass
    return context, page


def _fit_window(page, log) -> None:
    try:
        metrics = _read_window_metrics(page)
        avail_w = float(metrics.get("availWidth") or 1366)
        avail_h = float(metrics.get("availHeight") or 900)
        target_w = int(min(1366, max(400, avail_w)))
        target_h = int(min(900, max(300, avail_h)))
    except Exception as exc:
        log("读取屏幕尺寸失败: %s" % exc.__class__.__name__)
        return
    try:
        session = page.context.new_cdp_session(page)
        info = session.send("Browser.getWindowForTarget")
        window_id = info.get("windowId") if isinstance(info, dict) else None
        if window_id is not None:
            session.send(
                "Browser.setWindowBounds",
                {
                    "windowId": window_id,
                    "bounds": {
                        "left": 0,
                        "top": 0,
                        "width": target_w,
                        "height": target_h,
                        "windowState": "normal",
                    },
                },
            )
            log("已通过 CDP 调整窗口为 %dx%d@0,0" % (target_w, target_h))
            return
    except Exception:
        pass
    try:
        page.evaluate(
            "([w, h]) => { try { window.moveTo(0, 0); window.resizeTo(w, h); } catch (e) {} }",
            [target_w, target_h],
        )
        log("已尝试把窗口调整到可用屏幕内")
    except Exception:
        pass


def login_bot_hosting(
    email,
    password,
    *,
    proxy_server="",
    login_url=DEFAULT_LOGIN_URL,
    timeout=90.0,
    turnstile_timeout=30.0,
    log=print,
) -> dict:
    """启动独立临时 Chrome，登录并返回 cookies/final_url/title。"""
    if log is None:
        log = lambda *args, **kwargs: None
    browser_path = find_browser()
    profile_dir = tempfile.mkdtemp(prefix="bot-hosting-login-")
    port = _find_free_port()
    cmd = build_chrome_command(browser_path, port, profile_dir, proxy_server)
    cmd.append(login_url)
    proc = None
    playwright_obj = None
    cdp_browser = None
    try:
        log("启动临时 Chrome 进程，调试端口=%d" % port)
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            raise LoginError("无法启动 Chrome 进程: %s" % exc.__class__.__name__) from None
        _wait_cdp_ready(port, timeout, proc)
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:
            raise LoginError("未能导入 playwright: %s" % exc.__class__.__name__) from None
        try:
            playwright_obj = sync_playwright().start()
        except Exception as exc:
            raise LoginError("启动 playwright 驱动失败: %s" % exc.__class__.__name__) from None
        try:
            cdp_browser = playwright_obj.chromium.connect_over_cdp(
                "http://127.0.0.1:%d" % port,
                timeout=max(1000, int(float(timeout) * 1000)),
            )
        except Exception as exc:
            raise LoginError("通过 connect_over_cdp 连接 Chrome 失败: %s" % exc.__class__.__name__) from None
        log("已通过 connect_over_cdp 接管 Chrome")
        context, page = _prepare_page(cdp_browser, login_url, timeout)
        try:
            webdriver_flag = page.evaluate("() => navigator.webdriver")
            log("navigator.webdriver=%s" % str(webdriver_flag).lower())
            if webdriver_flag is True:
                raise LoginError("navigator.webdriver=true，浏览器处于自动化模式")
        except LoginError:
            raise
        except Exception:
            pass
        _fit_window(page, log)
        return perform_login(
            page,
            context,
            email,
            password,
            login_url=login_url,
            timeout=timeout,
            turnstile_timeout=turnstile_timeout,
            log=log,
        )
    finally:
        try:
            if cdp_browser is not None:
                cdp_browser.close()
        except Exception:
            pass
        try:
            if playwright_obj is not None:
                playwright_obj.stop()
        except Exception:
            pass
        _terminate_process(proc)
        try:
            shutil.rmtree(profile_dir, ignore_errors=True)
        except Exception:
            pass
