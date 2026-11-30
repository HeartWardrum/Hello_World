#!/usr/bin/env node
/**
 * DeepSeek Web -> OpenAI-Compatible API Proxy for OpenCode
 * Zero dependencies! Uses Node.js (>=22) built-in http/fetch/WebSocket + Win11 Edge (CDP).
 *
 * Usage:
 *   node deepseek-proxy.mjs
 *
 * Optional env vars:
 *   PORT=8765          Local OpenAI API port (default: 8765)
 *   CDP_PORT=9222      Browser DevTools port (default: 9222)
 *   BROWSER_PATH=...   Custom Edge/Chrome executable path
 *   DEBUG=1            Print raw SSE lines & tool parsing logs
 */

import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import crypto from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { spawn } from 'node:child_process';

const PORT = Number(process.env.PORT || 8765);
const CDP_PORT = Number(process.env.CDP_PORT || 9222);
const DEBUG = process.env.DEBUG === '1' || process.env.DEBUG === 'true';
const DEEPSEEK_URL = 'https://chat.deepseek.com/';
const PROFILE_DIR = path.join(
  process.env.LOCALAPPDATA || os.tmpdir(),
  'deepseek-web-proxy-profile'
);

const MODELS = [
  { id: 'deepseek-chat', object: 'model', created: 1735689600, owned_by: 'deepseek-web' },
  { id: 'deepseek-reasoner', object: 'model', created: 1735689600, owned_by: 'deepseek-web' },
];

const log = (...args) => console.log(`[${new Date().toLocaleTimeString()}]`, ...args);
const dbg = (...args) => { if (DEBUG) console.log('[DEBUG]', ...args); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ============================================================================
// 1. Browser Launcher (Win11 Edge / Chrome) & CDP Client (Native WebSocket)
// ============================================================================

function findBrowser() {
  if (process.env.BROWSER_PATH && fs.existsSync(process.env.BROWSER_PATH)) {
    return process.env.BROWSER_PATH;
  }
  const candidates = [
    'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
    'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
    'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe',
    path.join(process.env.LOCALAPPDATA || '', 'Google\\Chrome\\Application\\chrome.exe'),
  ];
  for (const p of candidates) {
    if (p && fs.existsSync(p)) return p;
  }
  throw new Error('未找到 Edge 或 Chrome，请通过环境变量 BROWSER_PATH 指定浏览器路径。');
}

async function fetchCdpTargets() {
  const res = await fetch(`http://127.0.0.1:${CDP_PORT}/json/list`);
  if (!res.ok) throw new Error(`CDP /json/list HTTP ${res.status}`);
  return res.json();
}

async function ensureBrowserRunning() {
  try {
    await fetchCdpTargets();
    log(`已连接到现有浏览器调试端口 (${CDP_PORT})`);
    return;
  } catch {
    // Not running yet, launch browser
  }
  const exe = findBrowser();
  fs.mkdirSync(PROFILE_DIR, { recursive: true });
  log(`正在启动浏览器: ${path.basename(exe)} (端口 ${CDP_PORT})`);
  const child = spawn(
    exe,
    [
      `--remote-debugging-port=${CDP_PORT}`,
      `--user-data-dir=${PROFILE_DIR}`,
      '--no-first-run',
      '--no-default-browser-check',
      DEEPSEEK_URL,
    ],
    { detached: true, stdio: 'ignore' }
  );
  child.unref();

  for (let i = 0; i < 40; i++) {
    await sleep(300);
    try {
      await fetchCdpTargets();
      log('浏览器已启动。如果是首次使用，请在浏览器窗口中登录 DeepSeek。');
      return;
    } catch {
      // keep waiting
    }
  }
  throw new Error(`等待浏览器调试端口 ${CDP_PORT} 超时。请检查端口是否被占用。`);
}

class CDPClient {
  constructor(wsUrl) {
    this.wsUrl = wsUrl;
    this.ws = null;
    this.nextId = 1;
    this.pending = new Map();
    this.listeners = new Map();
  }

  async connect() {
    await new Promise((resolve, reject) => {
      const ws = new WebSocket(this.wsUrl);
      this.ws = ws;
      ws.addEventListener('open', () => resolve());
      ws.addEventListener('error', (e) => reject(new Error(`CDP WebSocket 错误: ${e.message || e}`)));
      ws.addEventListener('close', () => {
        for (const [, p] of this.pending) p.reject(new Error('CDP 连接已关闭'));
        this.pending.clear();
        this.ws = null;
      });
      ws.addEventListener('message', (ev) => {
        try {
          const msg = JSON.parse(String(ev.data));
          if (msg.id && this.pending.has(msg.id)) {
            const { resolve: res, reject: rej } = this.pending.get(msg.id);
            this.pending.delete(msg.id);
            if (msg.error) rej(new Error(`CDP ${msg.error.code}: ${msg.error.message}`));
            else res(msg.result);
          } else if (msg.method) {
            const cbs = this.listeners.get(msg.method);
            if (cbs) for (const cb of cbs) cb(msg.params);
          }
        } catch (err) {
          dbg('CDP message parse error:', err);
        }
      });
    });
  }

  on(method, cb) {
    if (!this.listeners.has(method)) this.listeners.set(method, new Set());
    this.listeners.get(method).add(cb);
    return () => this.listeners.get(method)?.delete(cb);
  }

  send(method, params = {}) {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
      return Promise.reject(new Error('CDP 未连接'));
    }
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  async eval(expression, awaitPromise = true) {
    const res = await this.send('Runtime.evaluate', {
      expression,
      returnByValue: true,
      awaitPromise,
    });
    if (res.exceptionDetails) {
      throw new Error(
        res.exceptionDetails.exception?.description ||
          res.exceptionDetails.text ||
          '页面脚本执行失败'
      );
    }
    return res.result?.value;
  }

  isOpen() {
    return this.ws && this.ws.readyState === WebSocket.OPEN;
  }
}

// In-page passive fetch & XHR observer: clones/reads the SSE response from DeepSeek's
// own frontend without altering any request, header, auth, or anti-bot mechanism.
const PAGE_OBSERVER_SCRIPT = `(() => {
  if (window.__dsProxyHooked) return;
  window.__dsProxyHooked = true;
  if (document.readyState === 'loading') window.__dsProxyHookedAtBoot = true;

  const emit = (obj) => {
    try {
      if (typeof window.__dsBridge === 'function') {
        window.__dsBridge(JSON.stringify(obj));
      }
    } catch (_) {}
  };

  const shouldObserve = (url, ct) => {
    const u = String(url || '');
    const c = String(ct || '').toLowerCase();
    return (
      u.includes('/chat/completion') ||
      u.includes('/chat/regenerate') ||
      u.includes('/chat/continue') ||
      (c.includes('text/event-stream') && !u.includes('telemetry') && !u.includes('analytics'))
    );
  };

  // 1. Passive window.fetch observer
  const origFetch = window.fetch.bind(window);
  window.fetch = async function(...args) {
    const res = await origFetch(...args);
    try {
      const req = args[0];
      const url = typeof req === 'string' ? req : (req && req.url ? req.url : '');
      const ct = (res.headers && res.headers.get('content-type')) || '';
      if (shouldObserve(url, ct)) {
        const cloned = res.clone();
        if (!res.ok) {
          cloned.text().then((body) => {
            emit({ type: 'sse_error', status: res.status, body: body.slice(0, 500) });
          }).catch(() => {});
        } else if (cloned.body) {
          (async () => {
            const reader = cloned.body.getReader();
            const decoder = new TextDecoder('utf-8');
            let buf = '';
            emit({ type: 'sse_start', url });
            try {
              while (true) {
                const { value, done } = await reader.read();
                if (done) break;
                buf += decoder.decode(value, { stream: true });
                const lines = buf.split(/\\r?\\n/);
                buf = lines.pop() || '';
                for (const line of lines) {
                  emit({ type: 'sse_line', line });
                }
              }
              if (buf) emit({ type: 'sse_line', line: buf });
            } catch (e) {
              emit({ type: 'sse_error', status: 0, body: String(e) });
            } finally {
              emit({ type: 'sse_done' });
            }
          })();
        }
      }
    } catch (_) {}
    return res;
  };

  // 2. Passive XMLHttpRequest observer (in case DeepSeek uses XHR for streaming)
  const origOpen = XMLHttpRequest.prototype.open;
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function(method, url, ...rest) {
    this.__dsUrl = typeof url === 'string' ? url : String(url || '');
    return origOpen.call(this, method, url, ...rest);
  };
  XMLHttpRequest.prototype.send = function(...args) {
    let offset = 0;
    let started = false;
    let buf = '';
    const flushChunk = () => {
      try {
        const ct = this.getResponseHeader('content-type') || '';
        if (!shouldObserve(this.__dsUrl, ct)) return;
        if (!started) {
          started = true;
          emit({ type: 'sse_start', url: this.__dsUrl });
        }
        const text = typeof this.responseText === 'string' ? this.responseText : '';
        if (text.length > offset) {
          buf += text.slice(offset);
          offset = text.length;
          const lines = buf.split(/\\r?\\n/);
          buf = lines.pop() || '';
          for (const line of lines) emit({ type: 'sse_line', line });
        }
      } catch (_) {}
    };
    this.addEventListener('progress', flushChunk);
    this.addEventListener('loadend', () => {
      flushChunk();
      if (started) {
        if (buf) emit({ type: 'sse_line', line: buf });
        emit({ type: 'sse_done' });
      }
    });
    return origSend.apply(this, args);
  };
})();`;

// ============================================================================
// 2. DeepSeek Web Controller
// ============================================================================

class DeepSeekWebBridge {
  constructor() {
    this.cdp = null;
    this.activeHandlers = new Set();
    this.queue = Promise.resolve();
    this.queueLength = 0;
  }

  async ensureConnected() {
    if (this.cdp && this.cdp.isOpen()) return this.cdp;

    await ensureBrowserRunning();
    let targets = await fetchCdpTargets();
    let page = targets.find((t) => t.type === 'page' && t.url.includes('chat.deepseek.com'));

    if (!page) {
      const res = await fetch(
        `http://127.0.0.1:${CDP_PORT}/json/new?${encodeURIComponent(DEEPSEEK_URL)}`,
        { method: 'PUT' }
      ).catch(() => fetch(`http://127.0.0.1:${CDP_PORT}/json/new?${encodeURIComponent(DEEPSEEK_URL)}`));
      page = await res.json();
      await sleep(1500);
    }

    if (!page?.webSocketDebuggerUrl) {
      throw new Error('无法获取 DeepSeek 标签页的 WebSocket 调试地址。');
    }

    const cdp = new CDPClient(page.webSocketDebuggerUrl);
    await cdp.connect();
    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');
    await cdp.send('Network.enable');
    await cdp.send('Runtime.addBinding', { name: '__dsBridge' });
    await cdp.send('Page.addScriptToEvaluateOnNewDocument', { source: PAGE_OBSERVER_SCRIPT });

    // If the DeepSeek page was already loaded before CDP attached, its JS bundle may have
    // cached window.fetch. Reload once so PAGE_OBSERVER_SCRIPT runs at document_start.
    const bootState = await cdp.eval(`({
      hookedAtBoot: Boolean(window.__dsProxyHookedAtBoot),
      url: location.href,
      hasTextarea: Boolean(document.querySelector('textarea'))
    })`, false);
    if (!bootState?.hookedAtBoot && bootState?.hasTextarea && !String(bootState.url).includes('sign_in')) {
      log('刷新 DeepSeek 页面以在启动阶段注入流监听...');
      await cdp.send('Page.reload', { ignoreCache: false });
      await sleep(1500);
    } else {
      await cdp.eval(PAGE_OBSERVER_SCRIPT, false);
    }

    const emitEvt = (evt) => {
      for (const fn of this.activeHandlers) fn(evt);
    };

    cdp.on('Runtime.bindingCalled', (params) => {
      if (params.name !== '__dsBridge') return;
      try {
        emitEvt(JSON.parse(params.payload));
      } catch (e) {
        dbg('binding payload parse error:', e);
      }
    });

    // Native CDP Network observer: captures raw SSE response body even if fetch/XHR hook misses
    const trackedNetReqs = new Map();
    cdp.on('Network.responseReceived', (params) => {
      const resp = params.response || {};
      const url = String(resp.url || '');
      const mime = String(resp.mimeType || '').toLowerCase();
      const isCompletion =
        url.includes('/chat/completion') ||
        url.includes('/chat/regenerate') ||
        url.includes('/chat/continue') ||
        (mime.includes('text/event-stream') && url.includes('deepseek'));
      if (isCompletion) {
        trackedNetReqs.set(params.requestId, url);
        emitEvt({ type: 'net_start', requestId: params.requestId, url });
      }
    });
    cdp.on('Network.dataReceived', (params) => {
      if (trackedNetReqs.has(params.requestId)) {
        emitEvt({ type: 'net_progress', requestId: params.requestId });
      }
    });
    cdp.on('Network.loadingFinished', async (params) => {
      if (!trackedNetReqs.has(params.requestId)) return;
      trackedNetReqs.delete(params.requestId);
      try {
        const res = await cdp.send('Network.getResponseBody', { requestId: params.requestId });
        const body = res.base64Encoded
          ? Buffer.from(res.body || '', 'base64').toString('utf-8')
          : String(res.body || '');
        emitEvt({ type: 'net_body', requestId: params.requestId, body });
      } catch (e) {
        dbg('Network.getResponseBody error:', e.message);
        emitEvt({ type: 'net_done', requestId: params.requestId });
      }
    });
    cdp.on('Network.loadingFailed', (params) => {
      if (trackedNetReqs.has(params.requestId)) {
        trackedNetReqs.delete(params.requestId);
        emitEvt({ type: 'net_done', requestId: params.requestId });
      }
    });

    this.cdp = cdp;
    log('已绑定 DeepSeek 网页标签页');
    return cdp;
  }

  enqueue(task) {
    this.queueLength++;
    const run = this.queue.then(task, task);
    this.queue = run.finally(() => {
      this.queueLength--;
    });
    return run;
  }

  async prepareNewChat(cdp, wantReasoner) {
    // Navigate to fresh chat page so each stateless OpenAI API call has clean context
    const currentUrl = await cdp.eval('location.href', false);
    if (!String(currentUrl).startsWith(DEEPSEEK_URL) || String(currentUrl).includes('/a/chat/s/')) {
      await cdp.send('Page.navigate', { url: DEEPSEEK_URL });
      await sleep(1200);
    }

    // Wait for textarea (or detect login page)
    for (let i = 0; i < 40; i++) {
      const state = await cdp.eval(`(() => {
        const url = location.href;
        const ta = document.querySelector('textarea');
        if (ta && !ta.disabled) return { ready: true, url };
        if (url.includes('sign_in') || url.includes('login')) return { needLogin: true, url };
        return { ready: false, url };
      })()`, false);
      if (state?.ready) break;
      if (state?.needLogin) {
        throw new Error('DeepSeek 尚未登录！请在弹出的 Edge 浏览器窗口中完成登录，然后重试。');
      }
      if (i === 39) {
        throw new Error('未找到 DeepSeek 输入框（可能未登录或页面正在加载），请检查浏览器窗口。');
      }
      await sleep(300);
    }

    // Re-ensure observer hook is present
    await cdp.eval(PAGE_OBSERVER_SCRIPT, false);

    // Best-effort toggle for DeepThink (R1) based on requested model
    await cdp.eval(`((wantReasoner) => {
      try {
        const candidates = [...document.querySelectorAll('button, [role="button"]')];
        const btn = candidates.find((el) => {
          const t = (el.innerText || el.textContent || '').trim();
          return /^(DeepThink|深度思考)/i.test(t) || t.includes('DeepThink') || t.includes('深度思考');
        });
        if (!btn) return;
        const cls = (btn.className || '').toString();
        const style = getComputedStyle(btn);
        const isOn =
          btn.getAttribute('aria-pressed') === 'true' ||
          btn.getAttribute('data-state') === 'checked' ||
          cls.includes('selected') ||
          cls.includes('active') ||
          cls.includes('checked') ||
          (style.backgroundColor && !['rgba(0, 0, 0, 0)', 'transparent', 'rgb(255, 255, 255)'].includes(style.backgroundColor) && style.color.includes('77, 107, 254'));
        if (Boolean(isOn) !== Boolean(wantReasoner)) {
          btn.click();
        }
      } catch (_) {}
    })(${JSON.stringify(Boolean(wantReasoner))})`, false);
  }

  async submitPrompt(cdp, promptText) {
    const ok = await cdp.eval(`(async (text) => {
      const ta = document.querySelector('textarea');
      if (!ta) return { ok: false, reason: 'no textarea' };
      ta.focus();
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
      setter.call(ta, text);
      ta.dispatchEvent(new Event('input', { bubbles: true }));
      ta.dispatchEvent(new Event('change', { bubbles: true }));
      await new Promise((r) => setTimeout(r, 120));

      // Try pressing Enter first
      ta.dispatchEvent(new KeyboardEvent('keydown', {
        key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true
      }));
      await new Promise((r) => setTimeout(r, 250));

      // If textarea still has text, click the send button
      if (ta.value && ta.value.trim().length > 0) {
        const root = ta.closest('form') || ta.parentElement?.parentElement?.parentElement || document;
        const buttons = [...root.querySelectorAll('button, [role="button"]')].filter((b) => {
          const rect = b.getBoundingClientRect();
          return rect.width > 0 && rect.height > 0 && !b.disabled && b.getAttribute('aria-disabled') !== 'true';
        });
        const sendBtn = buttons[buttons.length - 1];
        if (sendBtn) sendBtn.click();
      }
      return { ok: true };
    })(${JSON.stringify(promptText)})`, true);

    if (!ok?.ok) throw new Error(`发送消息失败: ${ok?.reason || 'unknown'}`);
  }

  async stopGeneration(cdp) {
    try {
      await cdp.eval(`(() => {
        const ta = document.querySelector('textarea');
        const root = ta?.parentElement?.parentElement?.parentElement || document;
        const stopBtn = [...root.querySelectorAll('button, [role="button"]')].find((b) => {
          const label = (b.getAttribute('aria-label') || b.innerText || '').toLowerCase();
          return label.includes('stop') || label.includes('停止');
        });
        if (stopBtn) stopBtn.click();
      })()`, false);
    } catch {
      // ignore
    }
  }

  /**
   * Streams { reasoning?, content? } deltas from DeepSeek Web for a single prompt.
   */
  async streamCompletion({ prompt, model, signal, onDelta }) {
    return this.enqueue(async () => {
      const cdp = await this.ensureConnected();
      const wantReasoner = String(model || '').includes('reasoner') || String(model || '').includes('r1');
      await this.prepareNewChat(cdp, wantReasoner);

      const parser = createDeepSeekSSEParser(onDelta);

      await new Promise(async (resolve, reject) => {
        let settled = false;
        let started = false;
        let domPollTimer = null;
        let domLastText = '';
        let domStableTicks = 0;

        const finish = (err) => {
          if (settled) return;
          settled = true;
          clearTimeout(startTimer);
          clearTimeout(idleTimer);
          if (domPollTimer) clearInterval(domPollTimer);
          this.activeHandlers.delete(handler);
          signal?.removeEventListener('abort', onAbort);
          if (err) reject(err);
          else resolve();
        };

        const onAbort = () => {
          this.stopGeneration(cdp);
          finish(new Error('客户端已取消请求'));
        };
        signal?.addEventListener('abort', onAbort, { once: true });

        let idleTimer = null;
        const resetIdle = () => {
          clearTimeout(idleTimer);
          idleTimer = setTimeout(() => {
            finish(new Error('DeepSeek 响应超时（90秒无新数据）'));
          }, 90_000);
        };

        const startTimer = setTimeout(() => {
          if (!started && !domLastText) {
            finish(new Error('等待 DeepSeek 开始响应超时（30秒）。请检查浏览器窗口是否需要登录或人机验证。'));
          }
        }, 30_000);

        // Safety net: if SSE hook doesn't fire within 4s (e.g. Service Worker / custom transport),
        // fall back to reading incremental DOM text from the latest assistant markdown block.
        const initialBlockCount = await cdp.eval(
          `document.querySelectorAll('.ds-markdown, [class*="markdown"]').length`,
          false
        ).catch(() => 0);

        domPollTimer = setInterval(async () => {
          if (settled || started) {
            clearInterval(domPollTimer);
            domPollTimer = null;
            return;
          }
          try {
            const snap = await cdp.eval(`((prevCount) => {
              const blocks = [...document.querySelectorAll('.ds-markdown, [class*="markdown"]')];
              if (blocks.length <= prevCount) return null;
              const last = blocks[blocks.length - 1];
              const text = (last.innerText || '').trim();
              const ta = document.querySelector('textarea');
              const root = ta?.parentElement?.parentElement?.parentElement || document;
              const isGenerating = [...root.querySelectorAll('button, [role="button"]')].some((b) => {
                const lbl = (b.getAttribute('aria-label') || b.innerText || '').toLowerCase();
                return lbl.includes('stop') || lbl.includes('停止');
              });
              return { text, isGenerating };
            })(${Number(initialBlockCount) || 0})`, false);
            if (!snap || !snap.text) return;
            clearTimeout(startTimer);
            resetIdle();
            if (snap.text.length > domLastText.length && snap.text.startsWith(domLastText)) {
              const delta = snap.text.slice(domLastText.length);
              domLastText = snap.text;
              domStableTicks = 0;
              onDelta({ content: delta });
            } else if (snap.text !== domLastText) {
              domLastText = snap.text;
              domStableTicks = 0;
            } else {
              domStableTicks++;
            }
            if (!snap.isGenerating && domStableTicks >= 3) {
              log('通过 DOM 兜底模式捕获完成');
              finish();
            }
          } catch (_) {}
        }, 800);

        let gotSseLine = false;
        const handler = (evt) => {
          if (evt.type === 'sse_start') {
            started = true;
            clearTimeout(startTimer);
            resetIdle();
            dbg('SSE started:', evt.url);
          } else if (evt.type === 'sse_line') {
            started = true;
            gotSseLine = true;
            clearTimeout(startTimer);
            resetIdle();
            dbg('SSE:', evt.line);
            const done = parser.feedLine(evt.line);
            if (done) finish();
          } else if (evt.type === 'sse_done') {
            dbg('SSE done');
            finish();
          } else if (evt.type === 'sse_error') {
            finish(new Error(`DeepSeek 返回错误 (${evt.status}): ${evt.body}`));
          } else if (evt.type === 'net_start') {
            started = true;
            clearTimeout(startTimer);
            resetIdle();
            dbg('CDP Network completion started:', evt.url);
          } else if (evt.type === 'net_progress') {
            resetIdle();
          } else if (evt.type === 'net_body') {
            if (!gotSseLine && evt.body) {
              log('通过 CDP Network 捕获原始 SSE 响应');
              for (const line of evt.body.split(/\r?\n/)) {
                parser.feedLine(line);
              }
            }
            finish();
          } else if (evt.type === 'net_done') {
            if (gotSseLine) finish();
          }
        };

        this.activeHandlers.add(handler);
        try {
          await this.submitPrompt(cdp, prompt);
        } catch (err) {
          finish(err);
        }
      });
    });
  }
}

// ============================================================================
// 3. DeepSeek Web SSE Parser (Supports both JSON-patch & OpenAI-like formats)
// ============================================================================

export function createDeepSeekSSEParser(onDelta) {
  let currentEvent = '';
  let currentPath = '';
  let currentChannel = 'content'; // 'content' | 'reasoning'

  function emit(channel, text) {
    if (!text) return;
    if (channel === 'reasoning') onDelta({ reasoning: text });
    else onDelta({ content: text });
  }

  function processPatch(obj) {
    if (!obj || typeof obj !== 'object') return false;

    // 1. OpenAI-like delta format
    const delta = obj.choices?.[0]?.delta;
    if (delta) {
      if (delta.reasoning_content) emit('reasoning', delta.reasoning_content);
      if (delta.content) {
        emit(delta.type === 'thinking' ? 'reasoning' : 'content', delta.content);
      }
      if (obj.choices?.[0]?.finish_reason) return true;
      return false;
    }

    // 2. DeepSeek Web JSON-patch / fragments format
    if (typeof obj.p === 'string') {
      currentPath = obj.p;
      if (currentPath.includes('thinking')) currentChannel = 'reasoning';
      else if (currentPath === 'response/content') currentChannel = 'content';
    }

    if (obj.o === 'BATCH' && Array.isArray(obj.v)) {
      for (const item of obj.v) {
        if (processPatch(item)) return true;
      }
      return false;
    }

    if (currentPath === 'response/status' && obj.v === 'FINISHED') {
      return true;
    }

    if (obj.v && typeof obj.v === 'object' && !Array.isArray(obj.v)) {
      const frags = obj.v?.response?.fragments;
      if (Array.isArray(frags)) {
        for (const f of frags) {
          if (f.type === 'THINK') currentChannel = 'reasoning';
          else if (f.type === 'RESPONSE') currentChannel = 'content';
          if (typeof f.content === 'string' && f.content) emit(currentChannel, f.content);
        }
      }
      if (typeof obj.v?.response?.thinking_content === 'string') {
        emit('reasoning', obj.v.response.thinking_content);
      }
      if (typeof obj.v?.response?.content === 'string') {
        emit('content', obj.v.response.content);
      }
      return false;
    }

    if (Array.isArray(obj.v)) {
      for (const item of obj.v) {
        if (item && typeof item === 'object') {
          if (item.type === 'THINK') currentChannel = 'reasoning';
          else if (item.type === 'RESPONSE') currentChannel = 'content';
          if (typeof item.content === 'string' && item.content) {
            emit(currentChannel, item.content);
          }
        }
      }
      return false;
    }

    if (typeof obj.v === 'string') {
      if (currentPath.includes('status') && obj.v === 'FINISHED') return true;
      if (!currentPath || currentPath.includes('content')) {
        emit(currentChannel, obj.v);
      }
    }
    return false;
  }

  return {
    feedLine(rawLine) {
      const line = rawLine.trim();
      if (!line) {
        currentEvent = '';
        return false;
      }
      if (line.startsWith('event:')) {
        currentEvent = line.slice(6).trim();
        if (currentEvent === 'close' || currentEvent === 'finish') return true;
        return false;
      }
      if (!line.startsWith('data:')) return false;
      const payload = line.slice(5).trim();
      if (!payload) return false;
      if (payload === '[DONE]') return true;

      try {
        const obj = JSON.parse(payload);
        return processPatch(obj);
      } catch {
        return false;
      }
    },
  };
}

// ============================================================================
// 4. OpenAI Messages + Tools <-> DeepSeek Prompt & <tool_call> Bridge
// ============================================================================

function flattenContent(content) {
  if (typeof content === 'string') return content;
  if (Array.isArray(content)) {
    return content
      .map((part) => {
        if (typeof part === 'string') return part;
        if (part?.type === 'text') return part.text || '';
        return JSON.stringify(part);
      })
      .join('\n');
  }
  return content == null ? '' : String(content);
}

export function buildPromptFromOpenAI(messages = [], tools = []) {
  const sections = [];

  if (Array.isArray(tools) && tools.length > 0) {
    const toolDefs = tools.map((t) => {
      const fn = t.function || t;
      return {
        name: fn.name,
        description: fn.description || '',
        parameters: fn.parameters || { type: 'object', properties: {} },
      };
    });

    sections.push(
      [
        '### TOOL CALLING PROTOCOL (STRICT)',
        'You have access to the following tools. Whenever you need to read files, edit code, run commands, or search the project, you MUST invoke tools by outputting one or more XML blocks in this exact format:',
        '<tool_call>',
        '{"name": "tool_name", "arguments": {"param": "value"}}',
        '</tool_call>',
        'Rules:',
        '1. Inside <tool_call>...</tool_call>, output ONLY valid JSON with keys "name" and "arguments" (an object).',
        '2. Use the EXACT parameter names from each tool\'s JSON Schema below (e.g., use "filePath" if the schema says "filePath", NOT "path").',
        '3. Do NOT wrap the JSON in markdown code fences inside <tool_call>, and prefer <tool_call> over DSML tags.',
        '4. You may output multiple <tool_call> blocks in one turn if needed.',
        '5. After outputting <tool_call> block(s), STOP and wait for the <tool_result> from the user.',
        '6. If no tool is needed, reply normally in plain text / markdown.',
        '',
        'Available tools (JSON Schema):',
        JSON.stringify(toolDefs),
      ].join('\n')
    );
  }

  for (const msg of messages) {
    const role = msg.role || 'user';
    const text = flattenContent(msg.content);

    if (role === 'system' || role === 'developer') {
      sections.push(`[SYSTEM]\n${text}`);
    } else if (role === 'user') {
      sections.push(`[USER]\n${text}`);
    } else if (role === 'assistant') {
      const parts = [];
      if (text) parts.push(text);
      if (Array.isArray(msg.tool_calls)) {
        for (const tc of msg.tool_calls) {
          const fn = tc.function || {};
          let args = fn.arguments;
          try {
            if (typeof args === 'string') args = JSON.parse(args);
          } catch {
            // keep string
          }
          parts.push(`<tool_call>\n${JSON.stringify({ name: fn.name, arguments: args ?? {} })}\n</tool_call>`);
        }
      }
      sections.push(`[ASSISTANT]\n${parts.join('\n')}`);
    } else if (role === 'tool') {
      const nameAttr = msg.name ? ` name="${msg.name}"` : '';
      const idAttr = msg.tool_call_id ? ` call_id="${msg.tool_call_id}"` : '';
      sections.push(`[TOOL]\n<tool_result${nameAttr}${idAttr}>\n${text}\n</tool_result>`);
    }
  }

  sections.push('[ASSISTANT]');
  return sections.join('\n\n');
}

// Normalize common parameter name mismatches (e.g. DeepSeek outputting `path` when OpenCode expects `filePath`)
function alignToolArgs(toolName, rawArgs, tools = []) {
  if (!rawArgs || typeof rawArgs !== 'object' || Array.isArray(rawArgs)) return rawArgs ?? {};
  const toolSpec = (tools || []).find((t) => (t.function?.name || t.name) === toolName);
  const props = toolSpec?.function?.parameters?.properties || toolSpec?.parameters?.properties;
  if (!props || typeof props !== 'object') return rawArgs;

  const allowedKeys = new Set(Object.keys(props));
  const aliasGroups = [
    ['filePath', 'file_path', 'path', 'filename', 'file'],
    ['command', 'cmd'],
    ['oldString', 'old_string', 'old_str'],
    ['newString', 'new_string', 'new_str'],
    ['pattern', 'regex', 'query'],
  ];

  const mapped = {};
  for (const [k, v] of Object.entries(rawArgs)) {
    if (allowedKeys.has(k)) {
      mapped[k] = v;
      continue;
    }
    const group = aliasGroups.find((g) => g.includes(k));
    const targetKey = group?.find((cand) => allowedKeys.has(cand));
    if (targetKey && !(targetKey in mapped)) {
      mapped[targetKey] = v;
    } else {
      mapped[k] = v;
    }
  }
  return mapped;
}

function parseDsmlBlock(block, tools = []) {
  const calls = [];
  const invokeRegex = /<[｜|]+DSML[｜|]+\s*invoke\s+name="([^"]+)"\s*>([\s\S]*?)<\/[｜|]+DSML[｜|]+\s*invoke\s*>/gi;
  const paramRegex = /<[｜|]+DSML[｜|]+\s*parameter\s+name="([^"]+)"(?:\s+string="(true|false)")?\s*>([\s\S]*?)<\/[｜|]+DSML[｜|]+\s*parameter\s*>/gi;

  let invMatch;
  while ((invMatch = invokeRegex.exec(block)) !== null) {
    const name = invMatch[1].trim();
    const inner = invMatch[2];
    const args = {};
    let pMatch;
    paramRegex.lastIndex = 0;
    while ((pMatch = paramRegex.exec(inner)) !== null) {
      const pName = pMatch[1].trim();
      const isString = pMatch[2] !== 'false';
      let pVal = pMatch[3];
      // Trim single leading/trailing newline if DSML wrapped multiline content cleanly
      if (pVal.startsWith('\n')) pVal = pVal.slice(1);
      if (pVal.endsWith('\n')) pVal = pVal.slice(0, -1);
      if (!isString) {
        try {
          pVal = JSON.parse(pVal.trim());
        } catch {
          // keep as string
        }
      }
      args[pName] = pVal;
    }
    const aligned = alignToolArgs(name, args, tools);
    calls.push({
      id: `call_${crypto.randomBytes(8).toString('hex')}`,
      type: 'function',
      function: { name, arguments: JSON.stringify(aligned) },
    });
  }
  return calls;
}

export function extractToolCalls(fullText, tools = []) {
  const toolCalls = [];
  // Matches:
  // 1) <tool_call>{...}</tool_call>
  // 2) <｜DSML｜function_calls>...</｜DSML｜function_calls> or <｜｜DSML｜｜ calls>...</｜｜DSML｜｜ calls>
  // 3) Standalone <｜DSML｜invoke ...>...</｜DSML｜invoke>
  const combinedRegex =
    /<tool_call>\s*([\s\S]*?)\s*<\/tool_call>|<[｜|]+DSML[｜|]+\s*(?:function_calls|calls)\s*>([\s\S]*?)<\/[｜|]+DSML[｜|]+\s*(?:function_calls|calls)\s*>|<[｜|]+DSML[｜|]+\s*invoke\s+name="[^"]+"\s*>[\s\S]*?<\/[｜|]+DSML[｜|]+\s*invoke\s*>/gi;

  let cleanedText = '';
  let lastIndex = 0;
  let match;

  while ((match = combinedRegex.exec(fullText)) !== null) {
    cleanedText += fullText.slice(lastIndex, match.index);
    lastIndex = combinedRegex.lastIndex;

    if (match[1] !== undefined) {
      let rawJson = match[1].trim();
      rawJson = rawJson.replace(/^```(?:json)?\s*/i, '').replace(/\s*```$/, '').trim();
      try {
        const parsed = JSON.parse(rawJson);
        if (parsed && typeof parsed.name === 'string') {
          let argsObj = parsed.arguments ?? {};
          if (typeof argsObj === 'string') {
            try { argsObj = JSON.parse(argsObj); } catch {}
          }
          const aligned = typeof argsObj === 'object' ? alignToolArgs(parsed.name, argsObj, tools) : argsObj;
          toolCalls.push({
            id: `call_${crypto.randomBytes(8).toString('hex')}`,
            type: 'function',
            function: {
              name: parsed.name,
              arguments: typeof aligned === 'string' ? aligned : JSON.stringify(aligned),
            },
          });
          continue;
        }
      } catch (e) {
        dbg('Failed to parse <tool_call> JSON:', rawJson, e);
      }
      cleanedText += match[0];
    } else {
      const dsmlCalls = parseDsmlBlock(match[0], tools);
      if (dsmlCalls.length > 0) {
        toolCalls.push(...dsmlCalls);
      } else {
        cleanedText += match[0];
      }
    }
  }

  cleanedText += fullText.slice(lastIndex);
  return { text: cleanedText.trim(), toolCalls };
}

// Streaming splitter: streams normal text immediately while capturing <tool_call> and <｜DSML｜...> blocks
export function createToolStreamSplitter({ hasTools, tools = [], onText, onToolCall }) {
  if (!hasTools) {
    return {
      push(chunk) { if (chunk) onText(chunk); },
      flush() {},
    };
  }

  const OPEN_PATTERNS = [
    { kind: 'tool_call', open: /<tool_call>/i, close: /<\/tool_call>/i },
    { kind: 'dsml_calls', open: /<[｜|]+DSML[｜|]+\s*(?:function_calls|calls)\s*>/i, close: /<\/[｜|]+DSML[｜|]+\s*(?:function_calls|calls)\s*>/i },
    { kind: 'dsml_invoke', open: /<[｜|]+DSML[｜|]+\s*invoke\s+name="[^"]+"\s*>/i, close: /<\/[｜|]+DSML[｜|]+\s*invoke\s*>/i },
  ];

  let buf = '';
  let active = null; // { kind, close, rawOpen }
  let toolIndex = 0;

  return {
    push(chunk) {
      if (!chunk) return;
      buf += chunk;
      while (buf.length > 0) {
        if (!active) {
          let best = null;
          for (const pat of OPEN_PATTERNS) {
            const m = pat.open.exec(buf);
            if (m && (!best || m.index < best.index)) {
              best = { pat, index: m.index, rawOpen: m[0] };
            }
          }
          if (best) {
            if (best.index > 0) onText(buf.slice(0, best.index));
            buf = buf.slice(best.index + best.rawOpen.length);
            active = { kind: best.pat.kind, close: best.pat.close, rawOpen: best.rawOpen };
          } else {
            // Keep trailing segment starting from the last '<' (up to 40 chars) in case a tag is split across chunks
            const lastLt = buf.lastIndexOf('<');
            const safeLen = lastLt !== -1 && buf.length - lastLt < 40 ? lastLt : buf.length;
            if (safeLen > 0) {
              onText(buf.slice(0, safeLen));
              buf = buf.slice(safeLen);
            }
            break;
          }
        } else {
          const closeMatch = active.close.exec(buf);
          if (closeMatch) {
            const inner = buf.slice(0, closeMatch.index);
            const fullBlock = `${active.rawOpen}${inner}${closeMatch[0]}`;
            buf = buf.slice(closeMatch.index + closeMatch[0].length);
            active = null;
            const { toolCalls } = extractToolCalls(fullBlock, tools);
            if (toolCalls.length > 0) {
              for (const tc of toolCalls) onToolCall(tc, toolIndex++);
            } else {
              onText(fullBlock);
            }
          } else {
            break;
          }
        }
      }
    },
    flush() {
      if (!buf && !active) return;
      if (active) {
        const leftover = active.rawOpen + buf;
        const { text, toolCalls } = extractToolCalls(leftover, tools);
        if (toolCalls.length > 0) {
          if (text) onText(text);
          for (const tc of toolCalls) onToolCall(tc, toolIndex++);
        } else {
          onText(leftover);
        }
      } else if (buf) {
        onText(buf);
      }
      buf = '';
      active = null;
    },
  };
}

// ============================================================================
// 5. OpenAI-Compatible HTTP Server
// ============================================================================

function sendJson(res, status, data) {
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Headers': '*',
    'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
  });
  res.end(JSON.stringify(data));
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => {
      try {
        resolve(JSON.parse(Buffer.concat(chunks).toString('utf-8') || '{}'));
      } catch (e) {
        reject(new Error(`无效的 JSON 请求体: ${e.message}`));
      }
    });
    req.on('error', reject);
  });
}

function startServer() {
  const bridge = new DeepSeekWebBridge();

  const server = http.createServer(async (req, res) => {
    if (req.method === 'OPTIONS') {
      res.writeHead(204, {
        'Access-Control-Allow-Origin': '*',
        'Access-Control-Allow-Headers': '*',
        'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
      });
      return res.end();
    }

    const url = new URL(req.url || '/', `http://127.0.0.1:${PORT}`);

    if (req.method === 'GET' && (url.pathname === '/' || url.pathname === '/health')) {
      return sendJson(res, 200, {
        status: 'ok',
        connected: Boolean(bridge.cdp?.isOpen()),
        queueLength: bridge.queueLength,
        models: MODELS.map((m) => m.id),
      });
    }

    if (req.method === 'GET' && url.pathname === '/v1/models') {
      return sendJson(res, 200, { object: 'list', data: MODELS });
    }

    if (req.method === 'POST' && url.pathname === '/v1/chat/completions') {
      let body;
      try {
        body = await readJsonBody(req);
      } catch (err) {
        return sendJson(res, 400, { error: { message: err.message, type: 'invalid_request_error' } });
      }

      const model = body.model || 'deepseek-chat';
      const stream = Boolean(body.stream);
      const tools = Array.isArray(body.tools) ? body.tools : [];
      const hasTools = tools.length > 0;
      const prompt = buildPromptFromOpenAI(body.messages || [], tools);
      const completionId = `chatcmpl-${crypto.randomBytes(10).toString('hex')}`;
      const created = Math.floor(Date.now() / 1000);

      log(`收到请求: model=${model}, stream=${stream}, messages=${body.messages?.length || 0}, tools=${tools.length}, promptChars=${prompt.length}`);

      const abortController = new AbortController();
      res.on('close', () => {
        if (!res.writableEnded) abortController.abort();
      });

      if (stream) {
        res.writeHead(200, {
          'Content-Type': 'text/event-stream; charset=utf-8',
          'Cache-Control': 'no-cache',
          Connection: 'keep-alive',
          'Access-Control-Allow-Origin': '*',
        });

        const writeChunk = (delta, finishReason = null) => {
          if (res.writableEnded) return;
          const payload = {
            id: completionId,
            object: 'chat.completion.chunk',
            created,
            model,
            choices: [{ index: 0, delta, finish_reason: finishReason }],
          };
          res.write(`data: ${JSON.stringify(payload)}\n\n`);
        };

        writeChunk({ role: 'assistant' });
        let emittedToolCall = false;

        const splitter = createToolStreamSplitter({
          hasTools,
          tools,
          onText(text) {
            writeChunk({ content: text });
          },
          onToolCall(tc, idx) {
            emittedToolCall = true;
            writeChunk({
              tool_calls: [
                {
                  index: idx,
                  id: tc.id,
                  type: 'function',
                  function: { name: tc.function.name, arguments: tc.function.arguments },
                },
              ],
            });
          },
        });

        try {
          await bridge.streamCompletion({
            prompt,
            model,
            signal: abortController.signal,
            onDelta({ reasoning, content }) {
              if (reasoning) writeChunk({ reasoning_content: reasoning });
              if (content) splitter.push(content);
            },
          });
          splitter.flush();
          writeChunk({}, emittedToolCall ? 'tool_calls' : 'stop');
          res.write('data: [DONE]\n\n');
          res.end();
        } catch (err) {
          log('请求失败:', err.message);
          if (!res.writableEnded) {
            writeChunk({ content: `\n\n[DeepSeek Web Proxy Error: ${err.message}]` });
            writeChunk({}, 'stop');
            res.write('data: [DONE]\n\n');
            res.end();
          }
        }
        return;
      }

      // Non-streaming mode
      let fullReasoning = '';
      let fullContent = '';
      try {
        await bridge.streamCompletion({
          prompt,
          model,
          signal: abortController.signal,
          onDelta({ reasoning, content }) {
            if (reasoning) fullReasoning += reasoning;
            if (content) fullContent += content;
          },
        });

        const { text, toolCalls } = hasTools
          ? extractToolCalls(fullContent, tools)
          : { text: fullContent, toolCalls: [] };

        const message = {
          role: 'assistant',
          content: text || (toolCalls.length ? null : ''),
        };
        if (fullReasoning) message.reasoning_content = fullReasoning;
        if (toolCalls.length > 0) message.tool_calls = toolCalls;

        return sendJson(res, 200, {
          id: completionId,
          object: 'chat.completion',
          created,
          model,
          choices: [
            {
              index: 0,
              message,
              finish_reason: toolCalls.length > 0 ? 'tool_calls' : 'stop',
            },
          ],
          usage: { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 },
        });
      } catch (err) {
        log('请求失败:', err.message);
        return sendJson(res, 502, {
          error: { message: err.message, type: 'deepseek_web_proxy_error' },
        });
      }
    }

    sendJson(res, 404, { error: { message: `Not found: ${req.method} ${url.pathname}` } });
  });

  server.listen(PORT, '127.0.0.1', async () => {
    log('========================================================');
    log(`DeepSeek Web Proxy 已启动: http://127.0.0.1:${PORT}/v1`);
    log('支持模型: deepseek-chat / deepseek-reasoner (自动支持 OpenCode 工具调用)');
    log('========================================================');
    try {
      await bridge.ensureConnected();
      log('就绪！现在可以在项目目录下运行 opencode 了。');
    } catch (err) {
      log('初始化提示:', err.message);
      log('首次收到请求时将自动重试连接浏览器。');
    }
  });
}

// Only start server when executed directly (allows importing helpers for tests)
if (process.argv[1] && path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url))) {
  startServer();
}
