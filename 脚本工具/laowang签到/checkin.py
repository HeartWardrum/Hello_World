#!/usr/bin/env python3
"""
老王论坛每日签到 — Playwright 真机拖滑块（本地缺口算法，无 DeepSeek）。

用法:
  .venv/bin/python checkin.py -v
  .venv/bin/python checkin.py --config config.yaml

依赖: pip install -r requirements.txt && playwright install chromium
代理: config.yaml 的 proxy，或环境变量 HTTP_PROXY / HTTPS_PROXY。
"""
from __future__ import annotations

import argparse
import base64
import logging
import os
import random
import re
import sys
import time
from dataclasses import dataclass
from io import BytesIO
from email.mime.text import MIMEText
from pathlib import Path
import smtplib
import ssl
from urllib.parse import urlparse

import numpy as np
import yaml
from PIL import Image

try:
    from playwright.sync_api import sync_playwright, TimeoutError as PwTimeout
except ImportError:  # pragma: no cover
    sync_playwright = None  # type: ignore
    PwTimeout = Exception  # type: ignore

LOG = logging.getLogger("laowang")


@dataclass
class Config:
    base_url: str
    username: str
    password: str
    retries: int = 3
    timeout: int = 30
    proxy: str = ""
    # QQ 邮件通知（smtp_user/to 默认同 notify_email）
    smtp_host: str = "smtp.qq.com"
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_password: str = ""
    notify_email: str = ""

    @classmethod
    def load(cls, path: Path) -> "Config":
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        proxy = str(
            data.get("proxy")
            or os.environ.get("HTTP_PROXY")
            or os.environ.get("HTTPS_PROXY")
            or os.environ.get("ALL_PROXY")
            or ""
        ).strip()
        notify = str(
            data.get("notify_email")
            or data.get("smtp_to")
            or os.environ.get("LAOWANG_NOTIFY_EMAIL")
            or ""
        ).strip()
        smtp_user = str(
            data.get("smtp_user")
            or notify
            or os.environ.get("LAOWANG_NOTIFY_EMAIL")
            or ""
        ).strip()
        smtp_password = str(
            data.get("smtp_password")
            or os.environ.get("LAOWANG_SMTP_PASSWORD")
            or ""
        ).strip()
        return cls(
            base_url=str(data.get("base_url") or "https://laowang.vip").rstrip("/"),
            username=str(data.get("username") or ""),
            password=str(data.get("password") or ""),
            retries=int(data.get("retries") or 3),
            timeout=int(data.get("timeout") or 30),
            proxy=proxy,
            smtp_host=str(data.get("smtp_host") or "smtp.qq.com").strip(),
            smtp_port=int(data.get("smtp_port") or 465),
            smtp_user=smtp_user,
            smtp_password=smtp_password,
            notify_email=notify or smtp_user,
        )


def _tncode_layers(img: Image.Image):
    """拆 tncode 三段图：上背景 / 滑块拼图 / 下背景。"""
    rgb = img.convert("RGB")
    arr = np.asarray(rgb).astype(np.int16)
    if arr.shape[0] < 450 or arr.shape[1] < 200:
        raise ValueError(f"意外的验证码尺寸: {arr.shape}")
    top, mid, bot = arr[0:150], arr[150:300], arr[300:450]
    return arr, top, mid, bot


def _gap_signals(top: np.ndarray, bot: np.ndarray, mid: np.ndarray):
    """多信号缺口估计：柱差异、左沿、模板匹配、梯度峰。"""
    mark_w = 50
    max_off = 240 - mark_w
    col = np.abs(top - bot).sum(axis=(0, 2)).astype(np.float64)
    roi = col.copy()
    roi[:20] = 0
    roi[-5:] = 0
    smooth5 = np.convolve(roi, np.ones(5) / 5.0, mode="same")
    smooth3 = np.convolve(roi, np.ones(3) / 3.0, mode="same")
    # 柱均值窗找缺口带（宽约 50px）
    win50 = max(
        range(0, max_off + 1),
        key=lambda x: float(smooth5[x : x + mark_w].mean()),
    )
    peak = int(smooth5.argmax())
    thr = float(smooth5[peak]) * 0.42
    left_edge = peak
    for i in range(max(0, peak - 60), peak + 1):
        if smooth5[i] >= thr:
            left_edge = i
            break
    # 一阶梯度峰：缺口左沿更尖锐时优于平滑 argmax
    grad = np.abs(np.diff(smooth3, prepend=smooth3[0]))
    grad[:20] = 0
    grad[-5:] = 0
    grad_peak = int(grad.argmax())

    piece = mid[:, 0:mark_w].astype(np.float64)
    bot_f = bot.astype(np.float64)
    mask = piece.sum(axis=2) >= 200
    if int(mask.sum()) < 30:
        mask = piece.sum(axis=2) >= 120
    # 加宽模板搜索：±40（旧 ±20），并记录 top-3 匹配位置
    lo, hi = max(0, win50 - 40), min(max_off, win50 + 40)
    tmpl = win50
    tmpl_scores: list[tuple[float, int]] = []
    if mask.any():
        for x in range(lo, hi + 1):
            w = bot_f[:, x : x + mark_w]
            d = float(np.abs(w - piece)[mask].mean())
            tmpl_scores.append((d, x))
        tmpl_scores.sort(key=lambda t: t[0])
        tmpl = tmpl_scores[0][1]
    # 模板可信时提高权重，减少「整窗偏了」时被 win50 拖偏
    mask_ok = bool(mask.any()) and bool(tmpl_scores) and tmpl_scores[0][0] < 45.0
    if mask_ok:
        x = 0.30 * win50 + 0.20 * left_edge + 0.40 * tmpl + 0.10 * grad_peak
    else:
        x = 0.45 * win50 + 0.25 * left_edge + 0.20 * tmpl + 0.10 * grad_peak
    base = int(round(float(x)))
    top3 = [t[1] for t in tmpl_scores[:3]] if tmpl_scores else [win50]
    # smooth 局部极大，作候选补充
    local_max: list[int] = []
    for i in range(25, max_off - 1):
        if smooth5[i] >= smooth5[i - 1] and smooth5[i] >= smooth5[i + 1] and smooth5[i] >= thr * 0.85:
            local_max.append(i)
    local_max.sort(key=lambda i: -float(smooth5[i]))
    return {
        "base": base,
        "win50": win50,
        "left_edge": left_edge,
        "tmpl": tmpl,
        "grad_peak": grad_peak,
        "tmpl_top3": top3,
        "local_max": local_max[:4],
        "mask_ok": mask_ok,
    }


def find_gap_local(img: Image.Image) -> float:
    """tncode 三段图本地缺口估计 → mark_offset（0..190）。"""
    _, top, mid, bot = _tncode_layers(img)
    sig = _gap_signals(top, bot, mid)
    return float(int(max(0, min(190, sig["base"]))))


def find_gap_candidates(img: Image.Image) -> list[float]:
    """若干候选 mark_offset（主估计优先），供拖动重试；比旧版更宽、更多源。"""
    _, top, mid, bot = _tncode_layers(img)
    sig = _gap_signals(top, bot, mid)
    base = int(sig["base"])
    cands: list[int] = []
    seeds = [
        base,
        int(sig["tmpl"]),
        int(sig["win50"]),
        int(sig["left_edge"]),
        int(sig["grad_peak"]),
        *sig["tmpl_top3"],
        *sig["local_max"],
    ]
    for x in seeds:
        xi = int(max(0, min(190, x)))
        if xi not in cands:
            cands.append(xi)
    # 精细邻域：先小步，再略宽（精度优先，避免盲目乱拖）
    for d in (1, -1, 2, -2, 3, -3, 4, -4, 5, -5, 6, -6):
        xi = int(max(0, min(190, base + d)))
        if xi not in cands:
            cands.append(xi)
    return [float(x) for x in cands[:12]]


def _build_drag_sequence(img: Image.Image, *, wide: bool = False) -> list[float]:
    """组装一次拖动偏移序列；wide=True 时在 E006 后加宽搜索。"""
    base = _clamp_mark_offset(find_gap_local(img))
    cands = find_gap_candidates(img)
    seq: list[float] = []
    for x in [base, *cands]:
        xi = _clamp_mark_offset(x)
        if xi not in seq:
            seq.append(xi)
    deltas = (1, -1, 2, -2, 3, -3, 4, -4, 5, -5, 6, -6, 7, -7, 8, -8) if wide else (1, -1, 2, -2, 3, -3, 4, -4, 5, -5)
    for d in deltas:
        xi = _clamp_mark_offset(base + d)
        if xi not in seq:
            seq.append(xi)
    return seq[:16] if wide else seq[:14]


def _clamp_mark_offset(x: float) -> float:
    return float(max(0, min(190, round(x))))


def _set_proxy_env(proxy: str) -> None:
    if not proxy:
        return
    os.environ.setdefault("HTTP_PROXY", proxy)
    os.environ.setdefault("HTTPS_PROXY", proxy)
    os.environ.setdefault("ALL_PROXY", proxy)
    os.environ.setdefault("http_proxy", proxy)
    os.environ.setdefault("https_proxy", proxy)


def _ease_in_out_cubic(t: float) -> float:
    if t < 0.5:
        return 4 * t * t * t
    return 1 - (-2 * t + 2) ** 3 / 2


def _prepare_slider_hit_target(page) -> None:
    """避免 .slide_block_text 等遮罩吞掉 mousedown，导致 mark_offset 一直为 0。"""
    try:
        page.evaluate(
            """() => {
              try {
                if (typeof tncode !== 'undefined') {
                  tncode._doing = false;
                  tncode._is_moving = false;
                  const t = tncode._getElement ? tncode._getElement('slide_block_text') : null;
                  if (t) {
                    t.style.display = 'none';
                    t.style.pointerEvents = 'none';
                  }
                }
              } catch (e) {}
              document.querySelectorAll('.slide_block_text, .slide_block_text *').forEach(el => {
                el.style.pointerEvents = 'none';
              });
              const block = document.querySelector('.slide_block');
              if (block) {
                block.style.pointerEvents = 'auto';
                block.scrollIntoView({block: 'center', inline: 'center'});
              }
            }"""
        )
    except Exception:
        pass


def _js_slider_drag(page, distance: float) -> float | None:
    """在元素上直接 dispatch 鼠标事件（绕过坐标未命中）。返回拖后 mark_offset。"""
    try:
        mo = page.evaluate(
            """(distance) => {
              if (typeof tncode === 'undefined') return null;
              const el = (tncode._getElement && tncode._getElement('slide_block'))
                || document.querySelector('.slide_block');
              if (!el) return null;
              tncode._doing = false;
              tncode._is_moving = false;
              tncode._mark_offset = 0;
              const rect = el.getBoundingClientRect();
              const sx = rect.left + rect.width / 2;
              const sy = rect.top + rect.height / 2;
              const mk = (type, x, y, target) => {
                const ev = new MouseEvent(type, {
                  bubbles: true,
                  cancelable: true,
                  view: window,
                  clientX: x,
                  clientY: y,
                  button: 0,
                  buttons: type === 'mouseup' ? 0 : 1
                });
                (target || document).dispatchEvent(ev);
              };
              mk('mousedown', sx, sy, el);
              const n = 36;
              for (let i = 1; i <= n; i++) {
                const t = i / n;
                const e = t < 0.5 ? 4*t*t*t : 1 - Math.pow(-2*t + 2, 3) / 2;
                const y = sy + 3.0 * Math.sin(2 * Math.PI * 1.1 * t);
                mk('mousemove', sx + distance * e, y, document);
              }
              mk('mousemove', sx + distance, sy, document);
              mk('mouseup', sx + distance, sy, document);
              return tncode._mark_offset;
            }""",
            float(distance),
        )
        return None if mo is None else float(mo)
    except Exception as e:
        LOG.warning("JS 滑块拖动失败: %s", e)
        return None


def _human_drag(page, start_x: float, start_y: float, distance: float) -> None:
    """人手拖动：缓入缓出、变速、故意 Y 向摆动（非水平直线）、微抖、过冲回拉。"""
    import math

    _prepare_slider_hit_target(page)
    # 必须先停在滑块中心再 down（先挪走再回来会导致部分环境下未命中元素，mark_offset=0）
    page.mouse.move(start_x, start_y)
    time.sleep(random.uniform(0.06, 0.14))
    page.mouse.down()
    time.sleep(random.uniform(0.12, 0.28))  # 按下停顿

    n = random.randint(32, 55)
    # 故意的 Y 摆动：1～2 个慢正弦 + 随机相位，幅度约 2.5～5.5px（绝非水平直线）
    amp1 = random.uniform(2.5, 5.5)
    amp2 = random.uniform(0.8, 2.2)
    phase1 = random.uniform(0, math.pi * 2)
    phase2 = random.uniform(0, math.pi * 2)
    cycles1 = random.uniform(0.7, 1.4)
    cycles2 = random.uniform(1.6, 2.8)
    # 缓慢漂移：整段拖动中 Y 中心略偏上下
    drift = random.uniform(-1.5, 1.5)

    y_samples = []
    for i in range(1, n + 1):
        t = i / n
        e = _ease_in_out_cubic(t)
        edge = min(t, 1 - t)
        step_delay = random.uniform(0.006, 0.014) + (0.025 if edge < 0.15 else 0.0)
        jitter_x = random.gauss(0, 0.55)
        if random.random() < 0.08:
            jitter_x -= random.uniform(0.8, 2.2)
        # 结构化 Y 摆动（主）+ 高频微噪（辅）——轨迹不得接近 y=常数
        wobble_y = (
            amp1 * math.sin(2 * math.pi * cycles1 * t + phase1)
            + amp2 * math.sin(2 * math.pi * cycles2 * t + phase2)
            + drift * t
            + random.gauss(0, 0.45)
        )
        x = start_x + distance * e + jitter_x
        y = start_y + wobble_y
        y_samples.append(y)
        if i > 1 and x < start_x + distance * _ease_in_out_cubic((i - 1) / n) - 3:
            x = start_x + distance * e
        page.mouse.move(x, y)
        time.sleep(step_delay)

    # 断言级自检：Y 有足够起伏（开发时可见；线上仅 debug 日志）
    if y_samples:
        y_span = max(y_samples) - min(y_samples)
        LOG.debug("拖动 Y 摆动幅度=%.2fpx（应明显 > 2）", y_span)

    # 轻微过冲再回拉，但最终必须停在 exact distance（mouseup 时 JS 用最后一次 move 的 offset）
    # overshoot 不得把 offset 顶死在 190 除非目标本身接近 190
    remain_to_cap = max(0.0, 190.0 - distance)
    if distance > 8 and remain_to_cap > 1.5 and random.random() < 0.65:
        overshoot = min(random.uniform(1.2, 3.0), remain_to_cap - 0.2)
        page.mouse.move(
            start_x + distance + overshoot,
            start_y + random.uniform(-2.0, 2.0),
        )
        time.sleep(random.uniform(0.03, 0.07))
        page.mouse.move(
            start_x + distance - random.uniform(0.2, 0.8),
            start_y + random.uniform(-1.5, 1.5),
        )
        time.sleep(random.uniform(0.02, 0.05))

    # 最终点：X 必须精确 = start+distance，Y 可有小偏移（JS 只看 X 算 mark_offset）
    page.mouse.move(start_x + distance, start_y + random.uniform(-0.8, 0.8))
    time.sleep(random.uniform(0.08, 0.18))
    page.mouse.up()
    time.sleep(random.uniform(0.05, 0.12))


class PlaywrightCheckin:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        if cfg.proxy:
            _set_proxy_env(cfg.proxy)
            LOG.info("使用代理: %s", cfg.proxy)

    def _browser_proxy(self) -> dict | None:
        if not self.cfg.proxy:
            return None
        # Playwright: {"server": "http://127.0.0.1:7890"}
        return {"server": self.cfg.proxy}

    def _goto_with_retry(self, page, url: str, *, attempts: int = 3, wait_until: str = "domcontentloaded"):
        """Navigate with short retries on transient proxy/network errors."""
        last: Exception | None = None
        for i in range(1, attempts + 1):
            try:
                LOG.info("打开 %s (try %s/%s)", url, i, attempts)
                return page.goto(url, wait_until=wait_until)
            except Exception as e:
                last = e
                msg = str(e)
                transient = any(
                    k in msg
                    for k in (
                        "ERR_CONNECTION",
                        "ERR_PROXY",
                        "ERR_TUNNEL",
                        "ERR_TIMED_OUT",
                        "ERR_NETWORK",
                        "ERR_NAME_NOT_RESOLVED",
                        "Timeout",
                        "timeout",
                        "net::",
                    )
                )
                LOG.warning("goto 失败 try %s/%s: %s", i, attempts, type(e).__name__)
                if not transient or i >= attempts:
                    raise
                time.sleep(1.5 * i + random.uniform(0.3, 1.2))
        assert last is not None
        raise last

    def run(self) -> str:
        if sync_playwright is None:
            raise RuntimeError("请先安装: pip install playwright && playwright install chromium")

        login_url = self.cfg.base_url.rstrip("/") + "/member.php?mod=logging&action=login"
        sign_url = self.cfg.base_url.rstrip("/") + "/plugin.php?id=k_misign:sign"
        host = urlparse(self.cfg.base_url).hostname or ""

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                proxy=self._browser_proxy(),
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = browser.new_context(
                locale="zh-CN",
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1280, "height": 900},
                ignore_https_errors=True,
            )
            if host:
                context.add_cookies(
                    [
                        {
                            "name": "is_agree",
                            "value": "1",
                            "domain": host,
                            "path": "/",
                        }
                    ]
                )
            page = context.new_page()
            page.set_default_timeout(30000)

            # 拦截一次验证码图，供本地算缺口（不额外请求）
            captcha_img: dict[str, Image.Image | None] = {"img": None}

            def on_response(resp):
                try:
                    url = resp.url
                    if "tncode.php" in url and resp.status == 200:
                        body = resp.body()
                        if body and len(body) > 1000:
                            captcha_img["img"] = Image.open(BytesIO(body)).convert("RGB")
                            LOG.info("已截获验证码图 %sx%s", *captcha_img["img"].size)
                except Exception as e:
                    LOG.debug("拦截验证码图失败: %s", e)

            page.on("response", on_response)

            LOG.info("打开登录页 %s", login_url)
            resp = self._goto_with_retry(page, login_url)
            if resp and resp.status in (520, 522, 523, 524):
                browser.close()
                raise RuntimeError(f"站点 HTTP {resp.status}，停止")

            # 关闭可能的同意/弹层
            for sel in ["text=同意", "text=已满18岁", ".agree", "#agree"]:
                try:
                    loc = page.locator(sel).first
                    if loc.count() and loc.is_visible():
                        loc.click(timeout=2000)
                except Exception:
                    pass

            self._fill_login_form(page)
            self._solve_slider(page, captcha_img)
            self._submit_login(page)
            msg = self._do_checkin(page, sign_url)
            browser.close()
            return msg

    def _fill_login_form(self, page) -> None:
        # Discuz 常见字段
        user_sels = [
            'input[name="username"]',
            "#username",
            'input[name="login_username"]',
        ]
        pwd_sels = [
            'input[name="password"]',
            "#password",
            'input[type="password"]',
        ]
        filled_user = False
        for sel in user_sels:
            loc = page.locator(sel).first
            try:
                if loc.count():
                    loc.fill(self.cfg.username)
                    filled_user = True
                    break
            except Exception:
                continue
        if not filled_user:
            raise RuntimeError("未找到用户名输入框")
        filled_pwd = False
        for sel in pwd_sels:
            loc = page.locator(sel).first
            try:
                if loc.count():
                    loc.fill(self.cfg.password)
                    filled_pwd = True
                    break
            except Exception:
                continue
        if not filled_pwd:
            raise RuntimeError("未找到密码输入框")
        LOG.info("已填写账号（用户名长度=%s）", len(self.cfg.username))

    def _ensure_tncode_visible(self, page) -> None:
        """触发 / 等待滑块出现。登录页入口是 #tncode「点击进行验证」。"""
        if page.locator(".slide_block").count() and page.locator(".slide_block").first.is_visible():
            return
        # 优先点站点写死的入口
        try:
            page.locator("#tncode").first.click(timeout=5000, force=True)
            LOG.info("已点击 #tncode 打开验证码")
        except Exception as e:
            LOG.warning("点击 #tncode 失败: %s，尝试其它入口", e)
            for sel in [".tncode", "text=点击进行验证", "#clicaptcha"]:
                try:
                    loc = page.locator(sel).first
                    if loc.count():
                        loc.click(timeout=3000, force=True)
                        break
                except Exception:
                    continue
        # 有的主题把面板挂在 body 下，调 JS show
        try:
            page.evaluate(
                """() => {
                if (typeof tncode !== 'undefined') {
                  if (typeof tncode.show === 'function') tncode.show();
                  else if (typeof tncode._tncode !== 'undefined') {
                    try { tncode.show(); } catch (e) {}
                  }
                }
            }"""
            )
        except Exception:
            pass
        time.sleep(0.6)
        # 面板容器常见 id/class
        for sel in ["#tncode_div", ".tncode_div", "#tncode_box", ".tncode_box"]:
            try:
                page.wait_for_selector(sel, state="visible", timeout=3000)
                break
            except Exception:
                continue
        page.wait_for_selector(".slide_block", state="visible", timeout=15000)

    def _solve_slider(self, page, captcha_img: dict) -> None:
        """打开面板 → 多信号估缺口 → 人手拖动。E006 加宽邻域；仍失败则换图最多 5 次。"""
        self._ensure_tncode_visible(page)

        def grab_img() -> Image.Image | None:
            if captcha_img.get("img") is not None:
                img = captcha_img["img"]
                captcha_img["img"] = None  # 用过即清，刷新后重新截获
                return img
            try:
                b64 = page.evaluate(
                    """() => {
                    if (typeof tncode !== 'undefined' && tncode._img) {
                      const c = document.createElement('canvas');
                      c.width = tncode._img.width || 240;
                      c.height = tncode._img.height || 450;
                      c.getContext('2d').drawImage(tncode._img, 0, 0);
                      return c.toDataURL('image/png');
                    }
                    return null;
                }"""
                )
                if b64 and b64.startswith("data:image"):
                    raw = base64.b64decode(b64.split(",", 1)[1])
                    return Image.open(BytesIO(raw)).convert("RGB")
            except Exception:
                pass
            return None

        def wait_img(timeout: float = 12.0) -> Image.Image:
            deadline = time.time() + timeout
            while time.time() < deadline:
                img = grab_img()
                if img is not None:
                    return img
                time.sleep(0.2)
            raise RuntimeError("未能获取验证码图片")

        def refresh_captcha() -> None:
            # 点刷新或调 tncode.refresh
            for sel in [".tncode_refresh", "#tncode_refresh", ".tools .tncode_refresh"]:
                try:
                    loc = page.locator(sel).first
                    if loc.count() and loc.is_visible():
                        loc.click(timeout=3000)
                        LOG.info("点击刷新验证码")
                        time.sleep(0.8)
                        return
                except Exception:
                    continue
            try:
                page.evaluate("() => { if (typeof tncode !== 'undefined' && tncode.refresh) tncode.refresh(); }")
                LOG.info("调用 tncode.refresh()")
                time.sleep(0.8)
            except Exception as e:
                LOG.warning("刷新验证码失败: %s", e)

        def wait_ok_or_err(timeout: float = 10.0) -> str:
            """返回 'ok' 或错误文案。"""
            deadline = time.time() + timeout
            while time.time() < deadline:
                time.sleep(0.25)
                try:
                    info = page.evaluate(
                        """() => {
                        const el = document.getElementById('clicaptcha-submit-info')
                          || document.querySelector('[name="clicaptcha-submit-info"]');
                        const entry = document.getElementById('tncode');
                        const err = document.querySelector('.tncode_msg_error');
                        const ok = document.querySelector('.tncode_msg_ok');
                        return {
                          token: el ? (el.value || '') : '',
                          entry: entry ? (entry.textContent || '').trim() : '',
                          err: err ? (err.textContent || '').trim() : '',
                          ok: ok ? (ok.textContent || '').trim() : '',
                          mark: (typeof tncode !== 'undefined') ? tncode._mark_offset : null
                        };
                    }"""
                    )
                    if info.get("token") and "_ok" in info["token"]:
                        return "ok"
                    if info.get("ok") and "成功" in info["ok"]:
                        return "ok"
                    if info.get("entry") == "验证成功":
                        return "ok"
                    for txt in (info.get("err"), info.get("entry")):
                        if not txt:
                            continue
                        if any(k in txt for k in ("失败", "不正确", "异常", "过期", "E00", "行为")):
                            return txt
                    if info.get("mark") is not None:
                        LOG.debug("当前 mark_offset=%s", info["mark"])
                except Exception:
                    continue
            return "timeout_no_ok"

        # 同一张图：多信号估缺口 + 加宽邻域；站点 E006 可换图有限次（精度优先）
        img = wait_img()
        LOG.info("已取得验证码图 %sx%s", img.size[0], img.size[1])
        seq = _build_drag_sequence(img, wide=False)
        LOG.info("拖动尝试序列: %s", seq)

        def reset_slider() -> None:
            page.evaluate(
                """() => {
                if (typeof tncode === 'undefined') return;
                tncode._doing = false;
                tncode._is_moving = false;
                tncode._mark_offset = 0;
                tncode._track_data = [];
                var obj = tncode._getElement('slide_block');
                if (obj) obj.style.cssText = 'transform: translate(0px, 0px)';
                try { tncode._draw_bg(); tncode._draw_mark(); } catch (e) {}
            }"""
            )
            time.sleep(0.2)

        last = "未尝试"
        idx = 0
        refreshes = 0
        max_refreshes = 5  # 换图上限：加宽精度后略增，仍封顶防刷爆
        while idx < len(seq) and idx < 18:
            gap = seq[idx]
            idx += 1
            for _ in range(50):
                ready = page.evaluate(
                    "() => !!(typeof tncode !== 'undefined' && tncode._img_loaded && !tncode._doing)"
                )
                if ready:
                    break
                time.sleep(0.1)

            block = page.locator(".slide_block").first
            block.wait_for(state="visible", timeout=10000)
            _prepare_slider_hit_target(page)
            try:
                block.hover(force=True, timeout=3000)
            except Exception:
                pass
            box = block.bounding_box()
            if not box:
                raise RuntimeError("滑块不可见")
            sx = box["x"] + box["width"] / 2
            sy = box["y"] + box["height"] / 2
            page.mouse.move(sx, sy)
            time.sleep(0.12)

            LOG.info("尝试 #%s distance=%.2f", idx, gap)
            _human_drag(page, sx, sy, float(gap))
            mo = page.evaluate("() => (typeof tncode !== 'undefined' ? tncode._mark_offset : null)")
            LOG.info("拖动后 tncode._mark_offset=%s（期望≈%.1f）", mo, gap)
            if mo is None or abs(float(mo) - float(gap)) > 8:
                LOG.warning("mark_offset 未跟上，重置后用 locator 再拖一次")
                reset_slider()
                _prepare_slider_hit_target(page)
                try:
                    block.hover(force=True, timeout=2000)
                except Exception:
                    pass
                box = block.bounding_box() or box
                sx = box["x"] + box["width"] / 2
                sy = box["y"] + box["height"] / 2
                # 直接在元素上按下再拖，提高命中率
                page.mouse.move(sx, sy)
                time.sleep(0.08)
                page.mouse.down()
                time.sleep(0.15)
                # 简易人手轨迹（已在 down 状态，复用 _human_drag 会再 down —— 改为只 move）
                import math as _math
                n = 36
                for i in range(1, n + 1):
                    tt = i / n
                    e = _ease_in_out_cubic(tt)
                    wob = 3.2 * _math.sin(2 * _math.pi * 1.1 * tt) + random.gauss(0, 0.4)
                    page.mouse.move(sx + float(gap) * e, sy + wob)
                    time.sleep(0.012)
                page.mouse.move(sx + float(gap), sy)
                time.sleep(0.1)
                page.mouse.up()
                mo = page.evaluate("() => (typeof tncode !== 'undefined' ? tncode._mark_offset : null)")
                LOG.info("重拖后 mark_offset=%s", mo)

            # 坐标仍未命中时：JS 在滑块元素上 dispatch 鼠标事件
            if mo is None or abs(float(mo or 0) - float(gap)) > 8:
                LOG.warning("locator 重拖仍未跟上，改用 JS MouseEvent 拖动")
                reset_slider()
                _prepare_slider_hit_target(page)
                time.sleep(0.15)
                mo2 = _js_slider_drag(page, float(gap))
                LOG.info("JS 拖动后 mark_offset=%s（期望≈%.1f）", mo2, gap)
                if mo2 is not None:
                    mo = mo2

            # mark_offset 仍为 0：多半没点到滑块，别空等 8s
            if mo is None or abs(float(mo) - 0) < 0.1:
                last = "mark_offset_stuck_0"
                LOG.warning("滑块未通过: %s", last)
                hard_err = False
                e006 = False
                need_refresh = refreshes < max_refreshes and idx >= 2
                if need_refresh:
                    if captcha_img.get("img") is None:
                        refresh_captcha()
                    refreshes += 1
                    img = wait_img()
                    seq = _build_drag_sequence(img, wide=True)
                    idx = 0
                    LOG.info("换图后新序列(#%s, wide): %s", refreshes, seq)
                    time.sleep(random.uniform(0.75, 1.15))
                    continue
                reset_slider()
                time.sleep(random.uniform(0.45, 0.65))
                continue

            result = wait_ok_or_err(timeout=8.0)
            if result == "ok":
                LOG.info("滑块验证通过（_ok）")
                return
            last = result
            LOG.warning("滑块未通过: %s", result)
            hard_err = (
                "行为异常" in result
                or "过期" in result
                or "E003" in result
                or "E005" in result
            )
            e006 = ("位置不正确" in result) or ("E006" in result)
            # 勿因「拖动中途截获新图」就立刻换图——会浪费刷新并把邻域序列用尽前丢掉。
            # 仅：硬错误立即换；E006 在本图试够 ≥3 次后再换；换图上限 max_refreshes。
            need_refresh = hard_err or (e006 and idx >= 3 and refreshes < max_refreshes)
            if need_refresh and refreshes < max_refreshes:
                if captcha_img.get("img") is None:
                    refresh_captcha()
                else:
                    # 已有新图则用掉拦截图，不额外点刷新
                    pass
                refreshes += 1
                img = wait_img()
                seq = _build_drag_sequence(img, wide=True)
                idx = 0
                LOG.info("换图后新序列(#%s, wide): %s", refreshes, seq)
                time.sleep(random.uniform(0.75, 1.15))
                continue
            # 本图继续：E006 时把未试过的宽邻域补进序列（精度搜索，非盲目乱拖）
            if e006 and idx >= 2:
                base_now = seq[0] if seq else 0.0
                for d in (6, -6, 7, -7, 8, -8, 9, -9, 10, -10):
                    xi = _clamp_mark_offset(base_now + d)
                    if xi not in seq:
                        seq.append(xi)
                if len(seq) > 16:
                    seq[:] = seq[:16]
            reset_slider()
            time.sleep(random.uniform(0.45, 0.65))
        raise RuntimeError(f"滑块拖动后未得到 _ok（最后: {last}）")



    def _submit_login(self, page) -> None:
        token = page.evaluate(
            """() => {
              const el = document.getElementById('clicaptcha-submit-info')
                || document.querySelector('[name="clicaptcha-submit-info"]');
              return el ? (el.value || '') : '';
            }"""
        )
        if "_ok" not in (token or ""):
            raise RuntimeError("提交登录前 captcha token 无 _ok")
        LOG.info("captcha token 已就绪（len=%s）", len(token))

        # 密码框 focus 会被站点脚本清空 —— 提交前重新填写用户名/密码
        user_sel = 'form[name="login"] input[name="username"], form[id^="loginform_"] input[name="username"]'
        pwd_sel = 'form[name="login"] input[name="password"], form[id^="loginform_"] input[name="password"]'
        page.locator(user_sel).first.fill(self.cfg.username)
        page.locator(pwd_sel).first.fill(self.cfg.password)
        time.sleep(0.2)

        # base64 编码 + ajaxpost（不要依赖 button 可见性 / 不要 form.submit）
        info = page.evaluate(
            """() => {
              const form = document.querySelector('form[name="login"], form[id^="loginform_"]');
              if (!form) return {ok:false, reason:'no_form'};
              const passwordInput = form.querySelector('input[name="password"]');
              if (!passwordInput || !passwordInput.value) return {ok:false, reason:'no_password'};
              if (!passwordInput.value.startsWith('base64://')) {
                passwordInput.value = 'base64://' + btoa(passwordInput.value);
              }
              const tokenEl = document.getElementById('clicaptcha-submit-info');
              const token = tokenEl ? tokenEl.value : '';
              if (!token || token.indexOf('_ok') === -1) return {ok:false, reason:'no_token'};
              const id = form.id;
              const hash = id.includes('_') ? id.split('_').pop() : '';
              if (typeof ajaxpost !== 'function') return {ok:false, reason:'no_ajaxpost', id:id};
              // Discuz ajaxpost
              try {
                window.pwdclear = 1;
                ajaxpost(id, 'returnmessage_' + hash, 'returnmessage_' + hash, 'onerror');
                return {ok:true, id:id, hash:hash, token_len: token.length, pwd_pref: passwordInput.value.slice(0,9)};
              } catch (e) {
                return {ok:false, reason: String(e), id:id};
              }
            }"""
        )
        LOG.info("ajaxpost 触发结果: %s", {k: info.get(k) for k in info} if isinstance(info, dict) else info)
        if not (isinstance(info, dict) and info.get("ok")):
            # 回退 force 点击
            page.locator("#captcha_submit").click(force=True)
            LOG.info("回退点击 #captcha_submit")

        for i in range(50):
            time.sleep(0.4)
            cookies = {c["name"]: c["value"] for c in page.context.cookies()}
            auth_keys = [k for k in cookies if k.endswith("_auth")]
            msg = page.evaluate(
                """() => {
                  const hashNodes = [...document.querySelectorAll('[id^="returnmessage_"]')];
                  return hashNodes.map(n => (n.innerHTML || n.textContent || '').trim()).filter(Boolean).join(' || ');
                }"""
            )
            # 去掉无关键的「找回密码」噪声：只看 returnmessage
            content = page.content()
            if auth_keys:
                LOG.info("登录成功 auth=%s", auth_keys)
                break
            if msg and "找回密码" not in msg:
                LOG.info("登录回执 HTML: %s", msg[:200])
            if "欢迎您回来" in content or "欢迎您回来" in (msg or ""):
                LOG.info("登录成功（欢迎您回来）")
                break
            if "密码错误" in content or "密码错误" in (msg or ""):
                raise RuntimeError("登录失败: 密码错误")
            if "location.href" in (msg or "") or "succeedhandle" in (msg or "").lower():
                LOG.info("登录成功（Discuz succeedhandle）")
                break
            try:
                uid = page.evaluate("() => (typeof discuz_uid !== 'undefined' ? String(discuz_uid) : '')")
                if uid and uid not in ("", "0"):
                    LOG.info("登录成功 discuz_uid=%s", uid)
                    break
            except Exception:
                pass
            if "action=login" not in page.url:
                LOG.info("已离开登录页 URL=%s", page.url)
                break
        else:
            cookies = {c["name"]: c["value"] for c in page.context.cookies()}
            LOG.warning("登录后仍无明确成功迹象 cookie=%s url=%s", sorted(cookies.keys()), page.url)

        cookies = {c["name"]: c["value"] for c in page.context.cookies()}
        LOG.info("登录后 cookie 键: %s", sorted(cookies.keys())[:16])
        LOG.info("登录步骤完成，当前 URL=%s", page.url)

    def _sign_status_from_html(self, html: str) -> str | None:
        """严格判定 k_misign 状态。禁止用裸「成功/奖励/空 CDATA」（会误报）。"""
        if re.search(r"今日已签|已经签过|您今日已经签到|今天已签到|今日已经签到", html):
            return "今日已签到"
        # 主题用图片按钮：已签 class=btnvisted
        if "btnvisted" in html:
            return "今日已签到"
        if re.search(r"签到成功|签到完成|恭喜你签到成功", html):
            return "签到成功"
        return None

    def _qiandao_response_status(self, body: str) -> str | None:
        """解析 operation=qiandao 的 AJAX/页面响应。空 CDATA 不算成功。"""
        if not body:
            return None
        text = re.sub(r"<[^>]+>", " ", body)
        text = re.sub(r"\s+", " ", text).strip()
        # 去掉空 CDATA 残留
        if re.search(r"今日已签|已经签过|您今日已经签到|今天已签到", body):
            return "今日已签到"
        if re.search(r"签到成功|签到完成|恭喜你签到成功", body):
            return "签到成功"
        # 明确失败
        if re.search(r"未登录|需要先登录|验证码|请先|错误|失败", body) and not re.search(
            r"签到成功|今日已签", body
        ):
            return f"签到失败: {text[:120]}"
        # 空 CDATA / 几乎空响应 → 不宣称成功
        stripped = re.sub(r"<!\[CDATA\[\s*\]\]>", "", body)
        stripped = re.sub(r"<[^>]+>", "", stripped).strip()
        if len(stripped) < 2:
            LOG.warning("qiandao 响应几乎为空(含空 CDATA)，不当作成功: %r", body[:180])
            return None
        LOG.info("qiandao 响应摘要: %s", text[:180])
        return None

    def _qdleft_state(self, page) -> dict:
        """读取签到大按钮状态（主题多为无文字的图片按钮）。
        未签: <a class="btn J_chkitot" href="...qiandao...">
        已签: <span class="btn btnvisted"></span>  （是 span，不是 a）
        """
        return page.evaluate(
            """() => {
              const box = document.querySelector('.qdleft');
              const el = box
                ? (box.querySelector('.btnvisted, a.J_chkitot, a.btn, span.btn')
                   || box.querySelector('a, span.btn'))
                : document.querySelector('.btnvisted, a.J_chkitot, a.btn');
              if (!el) return {found:false};
              const cls = (el.className||'').toString();
              return {
                found: true,
                tag: el.tagName,
                cls: cls,
                href: el.getAttribute('href')||'',
                id: el.id||'',
                text: ((el.innerText||el.getAttribute('title')||'')+'').trim().slice(0,40),
                html: el.outerHTML.slice(0,300),
                isVisited: /\\bbtnvisted\\b/.test(cls),
                isLoginLink: /action=login/i.test(el.getAttribute('href')||''),
              };
            }"""
        )

    def _extract_formhash(self, html: str) -> str | None:
        m = re.search(r'formhash["\']?\s*[:=]\s*["\']([a-fA-F0-9]{6,16})["\']', html)
        if m:
            return m.group(1)
        m = re.search(r'name="formhash"\s+value="([a-fA-F0-9]{6,16})"', html)
        if m:
            return m.group(1)
        m = re.search(r'formhash=([a-fA-F0-9]{6,16})', html)
        if m:
            return m.group(1)
        return None

    def _verify_signed_on_page(self, page, sign_url: str) -> str:
        """重新打开签到页，用按钮 class / 用户可见文案核验是否真的已签。"""
        time.sleep(0.5)
        resp = self._goto_with_retry(page, sign_url)
        if resp and resp.status in (520, 522, 523, 524):
            raise RuntimeError(f"核验签到页 HTTP {resp.status}，停止")
        try:
            page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass
        time.sleep(1.5)
        # 等图片按钮渲染
        try:
            page.wait_for_selector(".qdleft a, .qdleft .btnvisted, a.J_chkitot, .btnvisted", timeout=5000)
        except Exception:
            pass
        LOG.info("核验时 URL=%s", page.url)
        html = page.content()
        debug_dir = Path("/root/laowang-checkin/debug")
        try:
            debug_dir.mkdir(parents=True, exist_ok=True)
            (debug_dir / "last_sign_page.html").write_text(html[:200000], encoding="utf-8")
        except Exception:
            pass
        qd = self._qdleft_state(page)
        LOG.info("核验 qdleft 按钮: %s", qd)
        try:
            if page.locator(".qdleft .btnvisted, span.btn.btnvisted, .btnvisted").count() > 0:
                LOG.info("检测到 btnvisted（主题已签图片按钮）")
                return "今日已签到"
        except Exception:
            pass
        if qd.get("isVisited"):
            return "今日已签到"
        snippet = page.evaluate(
            """() => {
              const body = document.body ? document.body.innerText : '';
              const keys = ['今日已签','已经签过','连续签到','签到成功','立即签到','签到'];
              const hits = [];
              for (const k of keys) {
                const i = body.indexOf(k);
                if (i >= 0) hits.push(body.slice(Math.max(0,i-10), i+24).replace(/\\s+/g,' '));
              }
              return hits.slice(0, 6);
            }"""
        )
        LOG.info("签到页可见文案片段: %s", snippet)
        visible = page.evaluate("() => (document.body && document.body.innerText) || ''")
        try:
            (debug_dir / "last_sign_visible.txt").write_text(visible[:6000], encoding="utf-8")
        except Exception:
            pass
        # 1) 图片按钮已签
        if qd.get("isVisited") or (qd.get("cls") and re.search(r"\bbtnvisted\b", qd["cls"])):
            return "今日已签到"
        st = self._sign_status_from_html(html)
        if st == "今日已签到" or (visible and re.search(r"今日已签|已经签过", visible)):
            return "今日已签到"
        if st == "签到成功":
            if not (visible and re.search(r"今日已签|已经签过", visible)) and not qd.get("isVisited"):
                LOG.warning("出现签到成功文案但未见「今日已签」/btnvisted，判为未确认")
                return "签到未确认（无「今日已签」）"
            return "签到成功"
        # 仍显示可点的签到按钮
        if qd.get("found") and not qd.get("isVisited") and not qd.get("isLoginLink"):
            return "未签到（仍有签到按钮）"
        if qd.get("isLoginLink"):
            return "未登录（签到按钮指向登录）"
        if visible and re.search(r"立即签到|点击签到", visible) and not re.search(r"今日已签", visible):
            return "未签到（页面仍有立即签到）"
        return "签到状态未识别"

    def _dismiss_overlays(self, page) -> None:
        """关掉挡点击的弹层（如 #save_info）。"""
        for sel in [
            "#save_info .close",
            "#save_info button.close",
            "#save_info [data-dismiss='modal']",
            "#save_info .btn",
            ".modal.fade.in .close",
            "text=我知道了",
            "text=关闭",
            "text=确定",
        ]:
            try:
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible():
                    loc.click(timeout=1500, force=True)
                    LOG.info("关闭弹层: %s", sel)
                    time.sleep(0.3)
            except Exception:
                continue
        try:
            page.evaluate(
                """() => {
                  const m = document.getElementById('save_info');
                  if (m) {
                    m.classList.remove('in', 'show');
                    m.style.display = 'none';
                    m.setAttribute('aria-hidden', 'true');
                  }
                  document.querySelectorAll('.modal-backdrop').forEach(el => el.remove());
                  document.body.classList.remove('modal-open');
                  document.body.style.removeProperty('padding-right');
                }"""
            )
        except Exception:
            pass

    def _solve_qiandao_captcha_if_needed(self, page, captcha_img: dict | None = None) -> None:
        """qiandao 若跳到验证页面，拖滑块并提交。"""
        html = page.content()
        url = page.url
        title = ""
        try:
            title = page.title() or ""
        except Exception:
            pass
        if not (
            "验证页面" in html
            or "验证页面" in title
            or "v2_captcha_form" in html
            or ("点击进行验证" in html and "operation=qiandao" in url)
        ):
            return
        LOG.info("qiandao 需要验证码，开始处理 URL=%s", url)
        bag = captcha_img if captcha_img is not None else {"img": None}

        def on_response(resp):
            try:
                if "tncode.php" in resp.url and resp.status == 200:
                    body = resp.body()
                    if body and len(body) > 1000:
                        bag["img"] = Image.open(BytesIO(body)).convert("RGB")
            except Exception:
                pass

        page.on("response", on_response)
        self._solve_slider(page, bag)
        # 提交验证表单
        for sel in ["#submit-btn", "button[type=submit]", "#v2_captcha_form button", "text=提交"]:
            try:
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible():
                    loc.click(timeout=4000)
                    LOG.info("提交验证码表单: %s", sel)
                    break
            except Exception:
                continue
        try:
            page.wait_for_load_state("domcontentloaded", timeout=8000)
        except Exception:
            pass
        time.sleep(1.0)

    def _do_checkin(self, page, sign_url: str) -> str:
        LOG.info("打开签到页 %s", sign_url)
        resp = self._goto_with_retry(page, sign_url)
        if resp and resp.status in (520, 522, 523, 524):
            raise RuntimeError(f"签到页 HTTP {resp.status}，停止")
        try:
            page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass
        time.sleep(1.2)
        try:
            page.wait_for_selector(".qdleft a, .qdleft .btnvisted, a.J_chkitot, .btnvisted", timeout=6000)
        except Exception:
            pass
        LOG.info("签到页 URL=%s", page.url)
        html = page.content()
        qd = self._qdleft_state(page)
        LOG.info("签到 qdleft 按钮: %s", qd)
        controls = page.evaluate(
            """() => [...document.querySelectorAll('a,button,input,div[onclick]')].map(el => ({
              tag: el.tagName, id: el.id||'', cls: (el.className||'').toString().slice(0,60),
              text: ((el.innerText||el.value||'')+'').trim().slice(0,30),
              href: el.getAttribute('href')||''
            })).filter(x => /签|qiandao|sign|JD_sign|btnvisted|J_chkitot|qdleft/i.test(
              x.text+x.href+x.id+x.cls)).slice(0,30)"""
        )
        LOG.info("签到相关控件: %s", controls)
        if "action=login" in page.url or re.search(r"discuz_uid\s*=\s*['\"]0['\"]", html):
            raise RuntimeError("未登录，无法签到")
        if qd.get("isVisited"):
            LOG.info("打开签到页即显示 btnvisted（已签）")
            return "今日已签到"
        pre = self._sign_status_from_html(html)
        if pre == "今日已签到":
            LOG.info("打开签到页即显示已签")
            return "今日已签到"

        # 监听 qiandao 响应（禁止把空 CDATA 当成功）
        ajax_hits: list[str] = []

        def on_qiandao(resp):
            try:
                u = resp.url
                if "qiandao" not in u and "k_misign" not in u:
                    return
                if "operation=qiandao" not in u and "qiandao" not in u:
                    return
                body = ""
                try:
                    body = resp.text()
                except Exception:
                    body = ""
                st = self._qiandao_response_status(body)
                LOG.info("捕获 qiandao HTTP %s url=%s st=%s body[:160]=%r",
                         resp.status, u.split("?")[0], st, (body or "")[:160])
                if st:
                    ajax_hits.append(st)
            except Exception as e:
                LOG.debug("qiandao 监听: %s", e)

        page.on("response", on_qiandao)

        self._dismiss_overlays(page)
        time.sleep(0.4)

        clicked = False
        # 主题：.qdleft a.btn.J_chkitot（无文字图片按钮）；已签为 .btnvisted
        for sel in [
            ".qdleft a.btn.J_chkitot",
            ".qdleft a.J_chkitot",
            ".qdleft a.btn:not(.btnvisted)",
            "a.J_chkitot",
            'a[href*="operation=qiandao"]',
            'a[href*="k_misign:sign"][href*="qiandao"]',
            "#JD_sign",
            ".btnqiandao",
            "text=立即签到",
            'a:has-text("立即签到")',
        ]:
            try:
                loc = page.locator(sel).first
                if not loc.count():
                    continue
                href = ""
                try:
                    href = loc.get_attribute("href") or ""
                except Exception:
                    pass
                if "action=login" in href:
                    LOG.info("跳过指向登录的按钮: %s", sel)
                    continue
                if loc.is_visible():
                    try:
                        loc.click(timeout=4000, force=True)
                    except Exception:
                        page.evaluate(
                            """() => {
                              const el = document.querySelector('.qdleft a.btn.J_chkitot, .qdleft a.J_chkitot, a[href*="operation=qiandao"]');
                              if (el) el.click();
                            }"""
                        )
                    clicked = True
                    LOG.info("点击签到: %s href=%s", sel, href[:120])
                    break
            except Exception as e:
                LOG.debug("点击候选失败 %s: %s", sel, e)
                continue

        time.sleep(1.2)
        # 签到也可能再出滑块
        try:
            if page.locator(".slide_block").count() and page.locator(".slide_block").first.is_visible():
                LOG.info("签到页再次出现滑块，再拖一次")
                captcha_img: dict = {"img": None}
                b64 = page.evaluate(
                    """() => {
                    if (typeof tncode !== 'undefined' && tncode._img) {
                      const c = document.createElement('canvas');
                      c.width = tncode._img.width || 240;
                      c.height = tncode._img.height || 450;
                      c.getContext('2d').drawImage(tncode._img, 0, 0);
                      return c.toDataURL('image/png');
                    }
                    return null;
                }"""
                )
                if b64 and b64.startswith("data:image"):
                    raw = base64.b64decode(b64.split(",", 1)[1])
                    captcha_img["img"] = Image.open(BytesIO(raw)).convert("RGB")
                self._solve_slider(page, captcha_img)
                for sel in [".qdleft a.btn.J_chkitot", ".qdleft a.btn", 'a[href*="operation=qiandao"]']:
                    try:
                        loc = page.locator(sel).first
                        if loc.count() and loc.is_visible():
                            href = loc.get_attribute("href") or ""
                            if "action=login" in href:
                                continue
                            loc.click(timeout=3000)
                            clicked = True
                            break
                    except Exception:
                        continue
                time.sleep(1.0)
        except Exception as e:
            LOG.debug("签到滑块处理: %s", e)

        if not clicked:
            formhash = self._extract_formhash(html)
            # href 里带 qiandao
            m = re.search(r'href="([^"]*operation=qiandao[^"]*)"', html)
            if m:
                href = m.group(1).replace("&amp;", "&")
                if not href.startswith("http"):
                    href = self.cfg.base_url.rstrip("/") + "/" + href.lstrip("/")
                LOG.info("直接打开签到链接: %s", href.split("formhash=")[0] + "formhash=***")
                self._goto_with_retry(page, href)
                time.sleep(1.0)
                self._solve_qiandao_captcha_if_needed(page)
                LOG.info("qiandao 后 URL=%s", page.url)
                clicked = True
            elif formhash:
                # format=empty 常返回 XML；务必再核验页面，空 CDATA 不算成功
                qurl = (
                    self.cfg.base_url.rstrip("/")
                    + "/plugin.php?id=k_misign:sign&operation=qiandao&format=empty&formhash="
                    + formhash
                )
                LOG.info("回退 GET qiandao format=empty (formhash 已隐藏)")
                self._goto_with_retry(page, qurl)
                time.sleep(1.0)
                self._solve_qiandao_captcha_if_needed(page)
                clicked = True
            else:
                LOG.warning("未找到可点击签到按钮，且无 formhash/qiandao 链接")

        # 点击后也可能落到验证页
        self._solve_qiandao_captcha_if_needed(page)
        time.sleep(0.8)
        # 有时点签到后仍停在签到页但按钮未变：再点一次（已关遮罩）
        qd2 = self._qdleft_state(page)
        if qd2.get("found") and not qd2.get("isVisited") and not qd2.get("isLoginLink"):
            self._dismiss_overlays(page)
            try:
                page.evaluate(
                    """() => {
                      const el = document.querySelector('.qdleft a.btn.J_chkitot, .qdleft a.J_chkitot');
                      if (el) el.click();
                    }"""
                )
                LOG.info("二次 JS 点击 qdleft 签到按钮")
                time.sleep(1.0)
                self._solve_qiandao_captcha_if_needed(page)
            except Exception as e:
                LOG.debug("二次点击失败: %s", e)

        if ajax_hits:
            LOG.info("AJAX 宣称: %s（仍以页面 btnvisted/今日已签 核验为准）", ajax_hits)

        # 关键：以重新打开的签到页 btnvisted /「今日已签」为准
        time.sleep(0.8)
        verified = self._verify_signed_on_page(page, sign_url)
        LOG.info("核验结果: %s", verified)
        return verified

def _sanitize_mail_detail(msg: str, *, limit: int = 400) -> str:
    """去掉可能敏感的长串，只保留可读错误摘要。"""
    s = re.sub(r"\s+", " ", (msg or "").strip())
    s = re.sub(r"(?i)(password|passwd|smtp_password|auth)=\S+", r"\1=***", s)
    s = re.sub(r"base64://\S+", "base64://***", s)
    if len(s) > limit:
        s = s[: limit - 3] + "..."
    return s or "(无详细信息)"


def _steps(*lines: str) -> str:
    return "\n".join(lines)


def _failure_playbook(msg: str) -> tuple[str, str, str]:
    """根据错误文案归类：短标题、原因说明、逐步解决命令。"""
    m = (msg or "").lower()
    raw = msg or ""

    proxy_keys = (
        "err_connection",
        "err_tunnel",
        "err_proxy",
        "err_ssl",
        "err_timed_out",
        "err_name_not_resolved",
        "connection_closed",
        "unexpected_eof",
        "ssl:",
        "proxy",
        "ensure_proxy",
        "timeout",
        "timed out",
        "unreachable",
        "net::",
        "goto 失败",
        "urlerror",
    )
    slider_keys = (
        "滑块",
        "mark_offset",
        "timeout_no_ok",
        "_ok",
        "e006",
        "e003",
        "e005",
        "位置不正确",
        "行为异常",
        "验证码",
        "tncode",
        "captcha",
    )
    install_keys = ("playwright", "chromium", "请先安装")

    if "密码错误" in raw or "登录失败: 密码错误" in raw:
        return (
            "账号密码被拒绝（登录失败）",
            "站点返回密码错误或登录校验未通过。",
            _steps(
                "解决步骤：",
                "1) SSH 登录服务器",
                "   ssh root@111.229.125.57",
                "",
                "2) 打开配置，核对 username / password / base_url（勿把密码发到聊天里）",
                "   nano /root/laowang-checkin/config.yaml",
                "",
                "3) 改完后手动重跑",
                "   cd /root/laowang-checkin",
                "   .venv/bin/python ensure_proxy.py --config config.yaml",
                "   .venv/bin/python checkin.py --config config.yaml -v",
            ),
        )

    if "未登录" in raw or "无法签到" in raw:
        return (
            "会话未登录 / Cookie 无效",
            "打开签到页时判定为未登录，可能是登录滑块未真正通过，或站点踢下线。",
            _steps(
                "解决步骤：",
                "1) SSH 登录服务器",
                "   ssh root@111.229.125.57",
                "",
                "2) 先确保代理可用，再带日志重跑（看是否卡在登录滑块）",
                "   cd /root/laowang-checkin",
                "   .venv/bin/python ensure_proxy.py --config config.yaml",
                "   .venv/bin/python checkin.py --config config.yaml -v",
                "",
                "3) 若日志反复出现 mark_offset=0 或滑块失败，把 cron.log 末尾发我排查：",
                "   tail -n 120 /root/laowang-checkin/cron.log",
            ),
        )

    if any(k in m for k in install_keys) or "请先安装" in raw:
        return (
            "运行环境缺失（Playwright / Chromium）",
            "当前 Python 环境找不到 Playwright 或浏览器内核。",
            _steps(
                "解决步骤：",
                "1) SSH 登录服务器",
                "   ssh root@111.229.125.57",
                "",
                "2) 重装依赖与浏览器",
                "   cd /root/laowang-checkin",
                "   .venv/bin/pip install -r requirements.txt",
                "   .venv/bin/playwright install chromium",
                "   # 若缺系统库，再执行：",
                "   .venv/bin/playwright install-deps chromium",
                "",
                "3) 重跑签到",
                "   .venv/bin/python ensure_proxy.py --config config.yaml",
                "   .venv/bin/python checkin.py --config config.yaml -v",
            ),
        )

    if any(k in m for k in slider_keys) or any(
        k in raw for k in ("滑块", "验证码", "E006", "E003", "E005")
    ):
        return (
            "滑块 / 验证码未通过",
            "登录页或签到二次验证的 tncode 滑块拖动失败（缺口估错、拖动未命中、或被判定位置不正确）。",
            _steps(
                "解决步骤：",
                "1) SSH 登录服务器",
                "   ssh root@111.229.125.57",
                "",
                "2) 确认代理正常（滑块页也要能稳定加载图片）",
                "   cd /root/laowang-checkin",
                "   .venv/bin/python ensure_proxy.py --config config.yaml",
                "",
                "3) 立即重试一次（程序已含遮罩处理与 JS 拖动回退）",
                "   .venv/bin/python checkin.py --config config.yaml -v",
                "",
                "4) 若仍失败，查看最近滑块日志：",
                '   grep -E "mark_offset|滑块|E006|JS 拖动" /root/laowang-checkin/cron.log | tail -n 40',
                "",
                "5) 连续多天失败时，站点可能换了验证码逻辑；把上述日志发给我即可继续改脚本。",
            ),
        )

    if any(k in m for k in proxy_keys) or any(
        k in raw for k in ("ERR_", "SSL", "代理", "Proxy", "Connection", "连接")
    ):
        return (
            "代理失效 / 节点不可用（无法打开站点）",
            "本机需经 mihomo(7890) 访问老王域名；当前出口节点挂了或订阅节点延迟检测全失败。",
            _steps(
                "解决步骤（按顺序执行）：",
                "1) 本机 SSH 登录云服务器",
                "   ssh root@111.229.125.57",
                "",
                "2) 看 mihomo 是否在跑",
                "   systemctl status mihomo --no-pager | head -n 20",
                "   # 若未运行：",
                "   systemctl restart mihomo",
                "   sleep 2",
                "",
                "3) 看当前代理组选中的节点",
                "   curl -sS http://127.0.0.1:9090/proxies/Proxies | python3 -m json.tool | head -n 30",
                "",
                "4) 手动切换到可用中继（例：台湾01；也可换成日志里 delay 正常的节点名）",
                """   curl -sS -X PUT http://127.0.0.1:9090/proxies/Proxies -H 'Content-Type: application/json' -d '{"name":"🇹🇼 台湾01-中继"}'""",
                "",
                "5) 用脚本自动探测并切换（推荐）",
                "   cd /root/laowang-checkin",
                "   .venv/bin/python ensure_proxy.py --config config.yaml",
                "",
                "6) 验证能打开站点后再签到",
                r"   curl -sS -m 15 -x http://127.0.0.1:7890 -o /dev/null -w 'http=%{http_code}\n' https://laowangtrd732.xyz/",
                "   .venv/bin/python checkin.py --config config.yaml -v",
                "",
                "7) 若 ensure_proxy 仍报 no live nodes：更新订阅并重启",
                "   systemctl start mihomo-update.service",
                "   systemctl restart mihomo",
                "   sleep 3",
                "   .venv/bin/python ensure_proxy.py --config config.yaml",
            ),
        )

    if "HTTP" in raw or "http " in m:
        return (
            "站点 HTTP 异常",
            "页面返回了非预期状态码，可能是域名失效、被墙、或论坛维护。",
            _steps(
                "解决步骤：",
                "1) SSH 登录服务器",
                "   ssh root@111.229.125.57",
                "",
                "2) 检查配置里的 base_url 是否仍是最新域名",
                "   grep base_url /root/laowang-checkin/config.yaml",
                "",
                "3) 经代理访问首页，看是否跳到新域名",
                r"   curl -sS -m 20 -x http://127.0.0.1:7890 -L -o /tmp/lw.html -w 'code=%{http_code} url=%{url_effective}\n' https://laowang.vip/",
                "   head -c 300 /tmp/lw.html; echo",
                "",
                "4) 若域名变了，改 config.yaml 后重跑",
                "   nano /root/laowang-checkin/config.yaml",
                "   cd /root/laowang-checkin",
                "   .venv/bin/python ensure_proxy.py --config config.yaml",
                "   .venv/bin/python checkin.py --config config.yaml -v",
            ),
        )

    return (
        "未归类失败（见下方原始摘要）",
        "未能匹配到常见模式，请按通用排查步骤重跑并把日志发我。",
        _steps(
            "通用排查步骤：",
            "1) SSH 登录服务器",
            "   ssh root@111.229.125.57",
            "",
            "2) 代理自愈 + 手动签到",
            "   cd /root/laowang-checkin",
            "   .venv/bin/python ensure_proxy.py --config config.yaml",
            "   .venv/bin/python checkin.py --config config.yaml -v",
            "",
            "3) 查看最近日志",
            "   tail -n 150 /root/laowang-checkin/cron.log",
        ),
    )


def _mail_classify(msg: str, ok: bool) -> tuple[str, str]:
    """生成邮件标题与正文；失败时附常见原因与逐步命令（不含密码等密钥）。"""
    if ok:
        subject = "【老王签到】成功"
        body = _steps(
            "自动签到已完成",
            "",
            f"结果摘要：{_sanitize_mail_detail(msg, limit=200)}",
            "",
        )
        return subject, body

    reason, detail, steps = _failure_playbook(msg)
    subject = f"【老王签到】失败 - {reason}"
    body = _steps(
        "自动签到未完成",
        "",
        "【判定原因】",
        reason,
        "",
        "【说明】",
        detail,
        "",
        "【原始错误摘要】",
        _sanitize_mail_detail(msg),
        "",
        "【解决办法】",
        steps,
        "",
        "——",
        "此邮件由 /root/laowang-checkin/checkin.py 自动发送。",
        "日志：/root/laowang-checkin/cron.log",
        "",
    )
    return subject, body

def notify_email(cfg: Config, msg: str, *, ok: bool) -> None:
    """QQ 邮箱 SMTP SSL 通知；失败只打日志，不泄露密码。"""
    to_addr = (cfg.notify_email or cfg.smtp_user or "").strip()
    user = (cfg.smtp_user or to_addr).strip()
    password = (cfg.smtp_password or "").strip()
    if not to_addr or not user or not password:
        LOG.debug("未配置邮件通知，跳过")
        return
    subject, body = _mail_classify(msg, ok)
    mime = MIMEText(body, "plain", "utf-8")
    mime["Subject"] = subject
    mime["From"] = user
    mime["To"] = to_addr
    host = cfg.smtp_host or "smtp.qq.com"
    port = int(cfg.smtp_port or 465)
    try:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, port, timeout=30, context=context) as smtp:
            smtp.login(user, password)
            smtp.sendmail(user, [to_addr], mime.as_string())
        LOG.info("邮件通知已发送 → %s（%s）", to_addr.split("@")[-1], subject)
    except Exception as e:
        LOG.warning("邮件通知失败: %s", type(e).__name__)


def main() -> int:
    parser = argparse.ArgumentParser(description="laowang Playwright 每日签到")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).with_name("config.yaml"),
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    if not args.config.is_file():
        LOG.error("找不到配置 %s", args.config)
        return 2
    cfg = Config.load(args.config)
    if not cfg.username or not cfg.password:
        LOG.error("请在 config.yaml 填写 username / password")
        return 2
    try:
        msg = PlaywrightCheckin(cfg).run()
    except Exception as e:
        LOG.error("%s", e)
        # 把真实异常摘要带进邮件，便于归类与给出解决步骤
        notify_email(cfg, str(e) or type(e).__name__, ok=False)
        return 1
    print(msg)
    ok = bool(msg) and not any(
        k in str(msg) for k in ("失败", "未签到", "未识别", "未确认", "未登录")
    )
    notify_email(cfg, str(msg), ok=ok)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
