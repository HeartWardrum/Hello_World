#!/usr/bin/env node
/**
 * deepseek-bridge.mjs
 * Zero-dependency OpenAI-compatible API bridge for Web DeepSeek (chat.deepseek.com) -> OpenCode.
 * Uses Windows 11 built-in Microsoft Edge (CDP) + Node.js built-in HTTP & WebSocket.
 *
 * Usage:
 *   node deepseek-bridge.mjs                  # Start bridge on http://127.0.0.1:8787
 *   node deepseek-bridge.mjs --init-opencode  # Also write ~/.config/opencode/opencode.json
 *
 * Env vars:
 *   PORT=8787                 Local API port
 *   CDP_PORT=9222             Edge remote debugging port
 *   EDGE_PATH=...             Custom path to msedge.exe / chrome.exe
 *   DEBUG=1                   Enable verbose debug logs
 */

import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import crypto from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { spawn } from 'node:child_process';

const PORT = Number(process.env.PORT || 8787);
const CDP_PORT = Number(process.env.CDP_PORT || 9222);
const DEBUG = process.env.DEBUG === '1' || process.argv.includes('--debug');
const DEEPSEEK_URL = 'https://chat.deepseek.com/';
const PROFILE_DIR = path.join(
  process.env.LOCALAPPDATA || os.tmpdir(),
  'deepseek-bridge-edge'
);

const log = (...args) => console.log(`[${new Date().toLocaleTimeString()}]`, ...args);
const dbg = (...args) => { if (DEBUG) console.log('[DEBUG]', ...args); };

// ============================================================================
// 1. Optional OpenCode Config Initializer (--init-opencode)
// ============================================================================
function initOpencodeConfig() {
  const configDir = path.join(os.homedir(), '.config', 'opencode');
  const configPath = path.join(configDir, 'opencode.json');
  fs.mkdirSync(configDir, { recursive: true });

  let existing = {};
  if (fs.existsSync(configPath)) {
    try {
      existing = JSON.parse(fs.readFileSync(configPath, 'utf8'));
    } catch {
      const backup = `${configPath}.bak.${Date.now()}`;
      fs.copyFileSync(configPath, backup);
      log(`Backed up unparseable existing opencode.json to ${backup}`);
    }
  }

  existing.$schema = existing.$schema || 'https://opencode.ai/config.json';
  existing.provider = existing.provider || {};
  existing.provider['deepseek-web'] = {
    npm: '@ai-sdk/openai-compatible',
    name: 'DeepSeek Web (Local Bridge)',
    options: {
      baseURL: `http://127.0.0.1:${PORT}/v1`,
      apiKey: 'deepseek-web-local',
    },
    models: {
      'deepseek-web': {
        name: 'DeepSeek Web (Auto)',
        tools: true,
        limit: { context: 128000, output: 8192 },
      },
      'deepseek-chat': {
        name: 'DeepSeek Web (V3 Chat)',
        tools: true,
        limit: { context: 128000, output: 8192 },
      },
      'deepseek-reasoner': {
        name: 'DeepSeek Web (R1 DeepThink)',
        tools: true,
        limit: { context: 128000, output: 8192 },
      },
    },
  };
  existing.model = 'deepseek-web/deepseek-web';

  fs.writeFileSync(configPath, JSON.stringify(existing, null, 2) + '\n', 'utf8');
  log(`OpenCode config updated: ${configPath}`);
}

// ============================================================================
// 2. Browser Launcher & Minimal Zero-Dependency CDP Client
// ============================================================================
function findBrowserPath() {
  if (process.env.EDGE_PATH && fs.existsSync(process.env.EDGE_PATH)) {
    return process.env.EDGE_PATH;
  }
  const candidates = [
    'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
    'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
    path.join(process.env.LOCALAPPDATA || '', 'Microsoft\\Edge\\Application\\msedge.exe'),
    'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe',
  ];
  for (const p of candidates) {
    if (p && fs.existsSync(p)) return p;
  }
  throw new Error('Could not find Microsoft Edge or Chrome. Set EDGE_PATH env var.');
}

async function fetchJson(url, timeoutMs = 3000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(url, { signal: controller.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } finally {
    clearTimeout(timer);
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function ensureBrowserRunning() {
  try {
    await fetchJson(`http://127.0.0.1:${CDP_PORT}/json/version`, 1500);
    return;
  } catch {
    // Launch Edge with dedicated profile so it never collides with user's normal Edge
  }

  const browserPath = findBrowserPath();
  fs.mkdirSync(PROFILE_DIR, { recursive: true });
  log(`Launching browser: ${browserPath}`);
  log(`Profile dir: ${PROFILE_DIR}`);

  const child = spawn(
    browserPath,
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
    await sleep(500);
    try {
      await fetchJson(`http://127.0.0.1:${CDP_PORT}/json/version`, 1500);
      return;
    } catch {
      // keep waiting
    }
  }
  throw new Error(`Browser did not expose CDP on port ${CDP_PORT} within 20s.`);
}

// Page-side script: read-only tap on DeepSeek's own /api/v0/chat/completion SSE stream.
// Does NOT modify requests, headers, or auth — only clones the Response to observe tokens.
const PAGE_TAP_SCRIPT = `
(() => {
  if (window.__dsBridgeTapInstalled) return;
  window.__dsBridgeTapInstalled = true;

  const emit = (payload) => {
    try {
      if (typeof window.__deepseekBridgeEvent === 'function') {
        window.__deepseekBridgeEvent(JSON.stringify(payload));
      }
    } catch {}
  };

  const origFetch = window.fetch;
  window.fetch = async function(...args) {
    const res = await origFetch.apply(this, args);
    try {
      const reqUrl = typeof args[0] === 'string' ? args[0] : (args[0]?.url || '');
      if (reqUrl.includes('/chat/completion') && !reqUrl.includes('pow') && res.ok && res.body) {
        const clone = res.clone();
        (async () => {
          emit({ type: 'start', url: reqUrl });
          const reader = clone.body.getReader();
          const decoder = new TextDecoder();
          let buf = '';
          let activeFragment = 'RESPONSE'; // 'THINK' or 'RESPONSE'

          const processObj = (obj) => {
            if (!obj || typeof obj !== 'object') return;

            // Format A: OpenAI-like choices[0].delta
            if (Array.isArray(obj.choices) && obj.choices[0]?.delta) {
              const d = obj.choices[0].delta;
              if (d.reasoning_content) emit({ type: 'think', text: d.reasoning_content });
              if (d.content) emit({ type: 'content', text: d.content });
              if (obj.choices[0].finish_reason) emit({ type: 'done' });
              return;
            }

            // Format B: DeepSeek v0 JSON-patch SSE stream
            // Case B1: Batch array in obj.v
            if (Array.isArray(obj.v) && !obj.p) {
              for (const item of obj.v) processObj(item);
              return;
            }

            const p = typeof obj.p === 'string' ? obj.p : '';

            // Fragment creation: p === 'response/fragments' (or response.fragments)
            if (p.endsWith('fragments') && Array.isArray(obj.v)) {
              for (const frag of obj.v) {
                if (frag && typeof frag === 'object') {
                  if (frag.type === 'THINK' || frag.type === 'REASONING') activeFragment = 'THINK';
                  else if (frag.type === 'RESPONSE' || frag.type === 'TEXT') activeFragment = 'RESPONSE';
                  if (typeof frag.content === 'string' && frag.content) {
                    emit({ type: activeFragment === 'THINK' ? 'think' : 'content', text: frag.content });
                  }
                }
              }
              return;
            }

            // Initial full response object
            if (obj.v && typeof obj.v === 'object' && obj.v.response && Array.isArray(obj.v.response.fragments)) {
              for (const frag of obj.v.response.fragments) {
                if (frag.type === 'THINK') activeFragment = 'THINK';
                else if (frag.type === 'RESPONSE') activeFragment = 'RESPONSE';
                if (typeof frag.content === 'string' && frag.content) {
                  emit({ type: activeFragment === 'THINK' ? 'think' : 'content', text: frag.content });
                }
              }
              return;
            }

            // Status finished
            if (p.endsWith('status') && obj.v === 'FINISHED') {
              emit({ type: 'done' });
              return;
            }

            // Direct string chunk on current fragment
            if (typeof obj.v === 'string') {
              if (p.includes('thinking') || p.includes('reasoning')) {
                activeFragment = 'THINK';
              } else if (p && !p.endsWith('/content') && !p.includes('fragments')) {
                // Ignore non-content string patches like response/status, title, etc.
                return;
              }
              if (obj.v) {
                emit({ type: activeFragment === 'THINK' ? 'think' : 'content', text: obj.v });
              }
            }
          };

          try {
            while (true) {
              const { value, done } = await reader.read();
              if (done) break;
              buf += decoder.decode(value, { stream: true });
              let nl;
              while ((nl = buf.indexOf('\\n')) !== -1) {
                const line = buf.slice(0, nl).trim();
                buf = buf.slice(nl + 1);
                if (!line) continue;
                if (line === 'event: close' || line === 'data: [DONE]') {
                  emit({ type: 'done' });
                  continue;
                }
                if (line.startsWith('data:')) {
                  const dataStr = line.slice(5).trim();
                  if (!dataStr || dataStr === '[DONE]') continue;
                  try {
                    processObj(JSON.parse(dataStr));
                  } catch {}
                }
              }
            }
          } catch (err) {
            emit({ type: 'error', message: String(err) });
          } finally {
            emit({ type: 'done' });
          }
        })();
      }
    } catch {}
    return res;
  };
})();
`;

class CDPClient {
  constructor() {
    this.ws = null;
    this.nextId = 1;
    this.pending = new Map();
    this.eventListeners = new Set();
    this.connected = false;
  }

  async connect() {
    if (this.connected && this.ws && this.ws.readyState === WebSocket.OPEN) {
      return;
    }
    await ensureBrowserRunning();
    const targets = await fetchJson(`http://127.0.0.1:${CDP_PORT}/json/list`);
    let target = targets.find(
      (t) => t.type === 'page' && t.url && t.url.includes('chat.deepseek.com')
    );
    if (!target) {
      target = targets.find((t) => t.type === 'page' && t.webSocketDebuggerUrl);
    }
    if (!target) {
      throw new Error('No browser page target found. Please open a tab in the Edge window.');
    }

    await new Promise((resolve, reject) => {
      const ws = new WebSocket(target.webSocketDebuggerUrl);
      this.ws = ws;
      ws.addEventListener('open', () => {
        this.connected = true;
        resolve();
      });
      ws.addEventListener('error', (err) => {
        this.connected = false;
        reject(new Error(`CDP WebSocket error: ${err.message || err}`));
      });
      ws.addEventListener('close', () => {
        this.connected = false;
        for (const { reject: rej } of this.pending.values()) {
          rej(new Error('CDP WebSocket closed'));
        }
        this.pending.clear();
      });
      ws.addEventListener('message', (evt) => {
        try {
          const msg = JSON.parse(String(evt.data));
          if (msg.id && this.pending.has(msg.id)) {
            const { resolve: res, reject: rej } = this.pending.get(msg.id);
            this.pending.delete(msg.id);
            if (msg.error) rej(new Error(msg.error.message || JSON.stringify(msg.error)));
            else res(msg.result);
          } else if (msg.method) {
            for (const fn of this.eventListeners) fn(msg);
          }
        } catch (e) {
          dbg('CDP parse error:', e);
        }
      });
    });

    await this.send('Page.enable');
    await this.send('Runtime.enable');
    await this.send('Runtime.addBinding', { name: '__deepseekBridgeEvent' });
    await this.send('Page.addScriptToEvaluateOnNewDocument', { source: PAGE_TAP_SCRIPT });
    await this.evaluate(PAGE_TAP_SCRIPT);

    const url = await this.evaluate('location.href');
    if (!String(url).includes('chat.deepseek.com')) {
      await this.navigate(DEEPSEEK_URL);
    }
    log('Connected to DeepSeek tab via CDP.');
  }

  send(method, params = {}) {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
      return Promise.reject(new Error('CDP not connected'));
    }
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  async evaluate(expression) {
    const res = await this.send('Runtime.evaluate', {
      expression,
      returnByValue: true,
      awaitPromise: true,
    });
    if (res.exceptionDetails) {
      throw new Error(res.exceptionDetails.text || 'JS evaluation error');
    }
    return res.result?.value;
  }

  async navigate(url) {
    await this.send('Page.navigate', { url });
    await sleep(1200);
    await this.evaluate(PAGE_TAP_SCRIPT);
  }

  onBindingEvent(callback) {
    const handler = (msg) => {
      if (msg.method === 'Runtime.bindingCalled' && msg.params?.name === '__deepseekBridgeEvent') {
        try {
          callback(JSON.parse(msg.params.payload));
        } catch {}
      }
    };
    this.eventListeners.add(handler);
    return () => this.eventListeners.delete(handler);
  }
}

// ============================================================================
// 3. Tool-Calling Prompt Bridge (OpenAI tools <-> DeepSeek Web Text)
// ============================================================================
function normalizeContent(content) {
  if (content == null) return '';
  if (typeof content === 'string') return content;
  if (Array.isArray(content)) {
    return content
      .map((part) => {
        if (typeof part === 'string') return part;
        if (part.type === 'text') return part.text || '';
        if (part.type === 'image_url') return '[Image]';
        return JSON.stringify(part);
      })
      .join('\n');
  }
  return String(content);
}

function formatToolsInstruction(tools, toolChoice) {
  if (!Array.isArray(tools) || tools.length === 0) return '';

  const toolSpecs = tools.map((t) => {
    const fn = t.function || t;
    return {
      name: fn.name,
      description: (fn.description || '').slice(0, 600),
      parameters: fn.parameters || { type: 'object', properties: {} },
    };
  });

  let choiceHint = '';
  if (toolChoice === 'required') {
    choiceHint = '\nIMPORTANT: You MUST invoke at least one tool in this turn.';
  } else if (toolChoice && typeof toolChoice === 'object' && toolChoice.function?.name) {
    choiceHint = `\nIMPORTANT: You MUST invoke the tool "${toolChoice.function.name}" in this turn.`;
  }

  return [
    '=== AVAILABLE TOOLS ===',
    'You have access to the following tools. Whenever you need to call a tool, output a fenced code block with language `tool_call` containing a single valid JSON object with keys `"name"` and `"arguments"`.',
    'Example:',
    '```tool_call',
    '{"name": "read", "arguments": {"filePath": "src/index.ts"}}',
    '```',
    'Rules for tool calls:',
    '1. You may output multiple ```tool_call blocks in a single turn if needed.',
    '2. Inside each ```tool_call block, output ONLY valid JSON (no comments, no trailing commas).',
    '3. After outputting tool_call block(s), STOP and wait for the [Tool Result] messages. Do NOT fabricate tool outputs.',
    '4. When no tool is needed, reply normally without ```tool_call blocks.',
    choiceHint,
    '',
    JSON.stringify(toolSpecs),
    '=== END TOOLS ===',
  ].join('\n');
}

function formatSingleMessage(msg) {
  const role = msg.role === 'developer' ? 'system' : msg.role;
  const text = normalizeContent(msg.content);

  if (role === 'system') {
    return `[System Instructions]\n${text}`;
  }
  if (role === 'user') {
    return text;
  }
  if (role === 'assistant') {
    const parts = [];
    if (text) parts.push(text);
    if (Array.isArray(msg.tool_calls)) {
      for (const tc of msg.tool_calls) {
        const fnName = tc.function?.name || tc.name;
        let fnArgs = tc.function?.arguments ?? tc.arguments ?? {};
        if (typeof fnArgs === 'string') {
          try { fnArgs = JSON.parse(fnArgs); } catch {}
        }
        parts.push('```tool_call\n' + JSON.stringify({ name: fnName, arguments: fnArgs }) + '\n```');
      }
    }
    return `[Assistant]\n${parts.join('\n')}`;
  }
  if (role === 'tool') {
    const header = `[Tool Result${msg.name ? `: ${msg.name}` : ''}${msg.tool_call_id ? ` (id: ${msg.tool_call_id})` : ''}]`;
    return `${header}\n${text}`;
  }
  return `[${role}]\n${text}`;
}

function tryParseJson(raw) {
  const s = raw.trim();
  try {
    return JSON.parse(s);
  } catch {
    // Strip trailing commas before } or ]
    const cleaned = s.replace(/,\s*([}\]])/g, '$1');
    try {
      return JSON.parse(cleaned);
    } catch {
      return null;
    }
  }
}

export function extractToolCalls(fullText) {
  const toolCalls = [];
  const patterns = [
    /```(?:tool_call|tool-call|json\s*tool_call)\s*\n([\s\S]*?)```/gi,
    /<tool_call>\s*([\s\S]*?)\s*<\/tool_call>/gi,
  ];

  let cleanedText = fullText;
  for (const regex of patterns) {
    cleanedText = cleanedText.replace(regex, (match, inner) => {
      const parsed = tryParseJson(inner);
      if (parsed && typeof parsed === 'object' && typeof parsed.name === 'string') {
        const args = parsed.arguments ?? parsed.parameters ?? {};
        toolCalls.push({
          id: `call_${crypto.randomBytes(6).toString('hex')}`,
          type: 'function',
          function: {
            name: parsed.name,
            arguments: typeof args === 'string' ? args : JSON.stringify(args),
          },
        });
        return '';
      }
      return match;
    });
  }

  return {
    text: cleanedText.trim(),
    toolCalls,
  };
}

// ============================================================================
// 4. Smart Session Manager (Incremental Follow-Ups + Auto New Chat)
// ============================================================================
class SessionTracker {
  constructor() {
    // Map<sessionKey, { url: string | null, sentCount: number, lastHashes: string[] }>
    this.sessions = new Map();
  }

  hashMsg(msg) {
    return crypto
      .createHash('sha1')
      .update(JSON.stringify({
        role: msg.role,
        content: msg.content,
        tool_calls: msg.tool_calls,
        tool_call_id: msg.tool_call_id,
      }))
      .digest('hex')
      .slice(0, 12);
  }

  planPrompt(messages, tools, toolChoice) {
    const hashes = messages.map((m) => this.hashMsg(m));
    const toolsHash = crypto
      .createHash('sha1')
      .update(JSON.stringify(tools || []))
      .digest('hex')
      .slice(0, 8);

    // Session key = hash of first non-empty system + first user message + tools
    const firstSys = messages.find((m) => m.role === 'system' || m.role === 'developer');
    const firstUser = messages.find((m) => m.role === 'user');
    const sessionKey = crypto
      .createHash('sha1')
      .update(
        (firstSys ? this.hashMsg(firstSys) : 'nosys') +
        ':' +
        (firstUser ? this.hashMsg(firstUser) : 'nouser') +
        ':' +
        toolsHash
      )
      .digest('hex')
      .slice(0, 16);

    const existing = this.sessions.get(sessionKey);
    const isPrefixMatch =
      existing &&
      existing.url &&
      hashes.length > existing.sentCount &&
      existing.lastHashes.every((h, idx) => hashes[idx] === h);

    if (isPrefixMatch) {
      // Incremental mode: only send the new messages appended since last turn!
      const deltaMessages = messages.slice(existing.sentCount);
      // Skip the assistant message we just received from DeepSeek (it's already in the web chat!)
      const toSend = deltaMessages.filter((m, idx) => !(idx === 0 && m.role === 'assistant'));
      let prompt = toSend.map(formatSingleMessage).join('\n\n');
      if (toolChoice === 'required' || (toolChoice && typeof toolChoice === 'object')) {
        prompt += `\n\n[Reminder: You must call a tool using \`\`\`tool_call JSON format.]`;
      }
      return {
        mode: 'incremental',
        sessionKey,
        targetUrl: existing.url,
        prompt: prompt || 'Continue.',
        hashes,
      };
    }

    // Fresh chat mode: send system + tools + full conversation
    const parts = [];
    const sysMsgs = messages.filter((m) => m.role === 'system' || m.role === 'developer');
    const nonSysMsgs = messages.filter((m) => m.role !== 'system' && m.role !== 'developer');

    if (sysMsgs.length > 0) {
      parts.push(sysMsgs.map(formatSingleMessage).join('\n\n'));
    }
    const toolsBlock = formatToolsInstruction(tools, toolChoice);
    if (toolsBlock) parts.push(toolsBlock);

    if (nonSysMsgs.length === 1 && nonSysMsgs[0].role === 'user') {
      parts.push(`[User Request]\n${normalizeContent(nonSysMsgs[0].content)}`);
    } else {
      parts.push(nonSysMsgs.map(formatSingleMessage).join('\n\n'));
    }

    return {
      mode: 'new',
      sessionKey,
      targetUrl: DEEPSEEK_URL,
      prompt: parts.join('\n\n'),
      hashes,
    };
  }

  recordTurn(sessionKey, url, hashes, assistantReply, toolCalls) {
    // Next turn from OpenCode will include our assistant message right after `hashes`
    const syntheticAssistant = {
      role: 'assistant',
      content: assistantReply || null,
      ...(toolCalls.length > 0 ? { tool_calls: toolCalls } : {}),
    };
    this.sessions.set(sessionKey, {
      url,
      sentCount: hashes.length,
      lastHashes: hashes,
      lastAssistantHash: this.hashMsg(syntheticAssistant),
    });
  }
}

// ============================================================================
// 5. DeepSeek Web Page Driver
// ============================================================================
const cdp = new CDPClient();
const sessionTracker = new SessionTracker();
let queueTail = Promise.resolve();

function enqueue(fn) {
  const run = queueTail.then(fn, fn);
  queueTail = run.catch(() => {});
  return run;
}

async function waitForTextarea(timeoutMs = 300000) {
  const start = Date.now();
  let warned = false;
  while (Date.now() - start < timeoutMs) {
    const ready = await cdp.evaluate(`Boolean(document.querySelector('textarea'))`);
    if (ready) return;
    if (!warned) {
      log('Waiting for DeepSeek chat box... Please log in to https://chat.deepseek.com in the Edge window.');
      warned = true;
    }
    await sleep(1500);
  }
  throw new Error('Timed out waiting for DeepSeek textarea (is the user logged in?).');
}

async function configureDeepThinkMode(model) {
  if (model !== 'deepseek-chat' && model !== 'deepseek-reasoner') return;
  const wantOn = model === 'deepseek-reasoner';
  try {
    await cdp.evaluate(`(() => {
      const wantOn = ${JSON.stringify(wantOn)};
      const buttons = Array.from(document.querySelectorAll('button, [role="button"]'));
      const btn = buttons.find((el) => /深度思考|DeepThink/i.test(el.textContent || ''));
      if (!btn) return 'not-found';
      const cls = (btn.className || '') + ' ' + (btn.getAttribute('aria-pressed') || '');
      const style = window.getComputedStyle(btn);
      const isSelected =
        btn.getAttribute('aria-pressed') === 'true' ||
        /selected|active|checked/i.test(cls) ||
        (style.color && /rgb\\(\\s*(59|77|37|29|41|61|71)/i.test(style.color));
      if (wantOn !== isSelected) btn.click();
      return 'ok';
    })()`);
  } catch (e) {
    dbg('configureDeepThinkMode ignored error:', e.message);
  }
}

async function sendPromptAndStream({ prompt, targetUrl, mode, model, onThink, onContent }) {
  await cdp.connect();

  const currentUrl = String(await cdp.evaluate('location.href'));
  if (mode === 'new') {
    if (currentUrl !== DEEPSEEK_URL && !currentUrl.endsWith('chat.deepseek.com/')) {
      await cdp.navigate(DEEPSEEK_URL);
    } else {
      // If already on a chat page with messages, force fresh navigation to root
      const hasMessages = await cdp.evaluate(
        `document.querySelectorAll('.ds-markdown, [class*="markdown"]').length > 0`
      );
      if (hasMessages) await cdp.navigate(DEEPSEEK_URL);
    }
  } else if (targetUrl && currentUrl !== targetUrl) {
    await cdp.navigate(targetUrl);
  }

  await waitForTextarea();
  await cdp.evaluate(PAGE_TAP_SCRIPT);
  await configureDeepThinkMode(model);

  let fullThink = '';
  let fullContent = '';
  let gotStreamEvent = false;

  const streamPromise = new Promise((resolve, reject) => {
    let settled = false;
    let idleTimer = null;

    const finish = (err) => {
      if (settled) return;
      settled = true;
      if (idleTimer) clearTimeout(idleTimer);
      unsub();
      if (err) reject(err);
      else resolve();
    };

    const resetIdleTimer = (ms = 120000) => {
      if (idleTimer) clearTimeout(idleTimer);
      idleTimer = setTimeout(() => {
        finish(gotStreamEvent ? null : new Error('Timed out waiting for DeepSeek response.'));
      }, ms);
    };

    const unsub = cdp.onBindingEvent((evt) => {
      dbg('SSE event:', evt.type, evt.text ? evt.text.slice(0, 40) : '');
      if (evt.type === 'start') {
        gotStreamEvent = true;
        resetIdleTimer(120000);
      } else if (evt.type === 'think' && evt.text) {
        gotStreamEvent = true;
        fullThink += evt.text;
        onThink?.(evt.text);
        resetIdleTimer(60000);
      } else if (evt.type === 'content' && evt.text) {
        gotStreamEvent = true;
        fullContent += evt.text;
        onContent?.(evt.text);
        resetIdleTimer(60000);
      } else if (evt.type === 'done') {
        gotStreamEvent = true;
        setTimeout(() => finish(null), 150);
      } else if (evt.type === 'error') {
        finish(new Error(evt.message || 'DeepSeek stream error'));
      }
    });

    resetIdleTimer(120000);
  });

  // Set textarea value cleanly in React and submit
  const setOk = await cdp.evaluate(`(() => {
    const ta = document.querySelector('textarea');
    if (!ta) return false;
    ta.focus();
    const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set;
    setter.call(ta, ${JSON.stringify(prompt)});
    ta.dispatchEvent(new Event('input', { bubbles: true }));
    ta.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
  })()`);

  if (!setOk) throw new Error('Failed to focus DeepSeek textarea.');
  await sleep(150);

  // Press Enter via CDP Input
  await cdp.send('Input.dispatchKeyEvent', {
    type: 'keyDown',
    key: 'Enter',
    code: 'Enter',
    windowsVirtualKeyCode: 13,
    nativeVirtualKeyCode: 13,
    text: '\r',
  });
  await cdp.send('Input.dispatchKeyEvent', {
    type: 'keyUp',
    key: 'Enter',
    code: 'Enter',
    windowsVirtualKeyCode: 13,
    nativeVirtualKeyCode: 13,
  });

  // Fallback: if textarea still has content after 400ms, click the Send button
  await sleep(400);
  const stillHasText = await cdp.evaluate(`Boolean(document.querySelector('textarea')?.value?.trim())`);
  if (stillHasText) {
    await cdp.evaluate(`(() => {
      const ta = document.querySelector('textarea');
      const container = ta?.closest('div')?.parentElement?.parentElement || document;
      const btns = Array.from(container.querySelectorAll('div[role="button"], button'))
        .filter((b) => b.getAttribute('aria-disabled') !== 'true' && b.querySelector('svg'));
      if (btns.length > 0) btns[btns.length - 1].click();
    })()`);
  }

  await streamPromise;

  // Fallback DOM read if SSE tap didn't capture text (e.g., if DeepSeek changed SSE schema)
  if (!fullContent && !fullThink) {
    const domText = await cdp.evaluate(`(() => {
      const blocks = document.querySelectorAll('.ds-markdown, [class*="markdown"]');
      if (!blocks.length) return '';
      return blocks[blocks.length - 1].innerText || '';
    })()`);
    if (domText) {
      fullContent = String(domText);
      onContent?.(fullContent);
    }
  }

  const finalUrl = String(await cdp.evaluate('location.href'));
  return { fullThink, fullContent, finalUrl };
}

// ============================================================================
// 6. OpenAI-Compatible HTTP Server (/v1/models, /v1/chat/completions)
// ============================================================================
function estimateTokens(str) {
  return Math.max(1, Math.ceil(String(str || '').length / 3.5));
}

function sendJson(res, status, obj) {
  const body = JSON.stringify(obj);
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Headers': '*',
    'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
  });
  res.end(body);
}

function writeSse(res, obj) {
  res.write(`data: ${JSON.stringify(obj)}\n\n`);
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    let data = '';
    req.on('data', (chunk) => { data += chunk; });
    req.on('end', () => resolve(data));
    req.on('error', reject);
  });
}

export function createBridgeServer() {
  return http.createServer(async (req, res) => {
    if (req.method === 'OPTIONS') {
      res.writeHead(204, {
        'Access-Control-Allow-Origin': '*',
        'Access-Control-Allow-Headers': '*',
        'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
      });
      return res.end();
    }

    const urlPath = (req.url || '/').split('?')[0];

    if (req.method === 'GET' && urlPath === '/health') {
      return sendJson(res, 200, { ok: true, cdpConnected: cdp.connected });
    }

    if (req.method === 'GET' && (urlPath === '/v1/models' || urlPath === '/models')) {
      const now = Math.floor(Date.now() / 1000);
      return sendJson(res, 200, {
        object: 'list',
        data: [
          { id: 'deepseek-web', object: 'model', created: now, owned_by: 'deepseek-web-bridge' },
          { id: 'deepseek-chat', object: 'model', created: now, owned_by: 'deepseek-web-bridge' },
          { id: 'deepseek-reasoner', object: 'model', created: now, owned_by: 'deepseek-web-bridge' },
        ],
      });
    }

    if (req.method === 'POST' && (urlPath === '/v1/chat/completions' || urlPath === '/chat/completions')) {
      let body;
      try {
        body = JSON.parse(await readBody(req));
      } catch {
        return sendJson(res, 400, { error: { message: 'Invalid JSON body', type: 'invalid_request_error' } });
      }

      const model = body.model || 'deepseek-web';
      const messages = Array.isArray(body.messages) ? body.messages : [];
      const tools = Array.isArray(body.tools) ? body.tools : [];
      const toolChoice = body.tool_choice;
      const stream = Boolean(body.stream);
      const hasTools = tools.length > 0;
      const completionId = `chatcmpl-${crypto.randomBytes(8).toString('hex')}`;
      const created = Math.floor(Date.now() / 1000);

      const plan = sessionTracker.planPrompt(messages, tools, toolChoice);
      log(`-> Request model=${model} stream=${stream} tools=${tools.length} mode=${plan.mode} promptLen=${plan.prompt.length}`);

      try {
        await enqueue(async () => {
          if (stream) {
            res.writeHead(200, {
              'Content-Type': 'text/event-stream; charset=utf-8',
              'Cache-Control': 'no-cache, no-transform',
              'Connection': 'keep-alive',
              'Access-Control-Allow-Origin': '*',
            });
            // Send initial role chunk
            writeSse(res, {
              id: completionId,
              object: 'chat.completion.chunk',
              created,
              model,
              choices: [{ index: 0, delta: { role: 'assistant' }, finish_reason: null }],
            });
          }

          // When tools are enabled, buffer content once a potential tool_call marker appears
          let holdingForTools = false;
          let streamedContentLen = 0;
          let rawContentSoFar = '';

          const { fullThink, fullContent, finalUrl } = await sendPromptAndStream({
            prompt: plan.prompt,
            targetUrl: plan.targetUrl,
            mode: plan.mode,
            model,
            onThink: (chunk) => {
              if (stream) {
                writeSse(res, {
                  id: completionId,
                  object: 'chat.completion.chunk',
                  created,
                  model,
                  choices: [{ index: 0, delta: { reasoning_content: chunk }, finish_reason: null }],
                });
              }
            },
            onContent: (chunk) => {
              rawContentSoFar += chunk;
              if (!stream) return;
              if (!hasTools) {
                writeSse(res, {
                  id: completionId,
                  object: 'chat.completion.chunk',
                  created,
                  model,
                  choices: [{ index: 0, delta: { content: chunk }, finish_reason: null }],
                });
                streamedContentLen = rawContentSoFar.length;
                return;
              }
              // With tools enabled: stream safe prefix before any ``` or <tool_call
              if (!holdingForTools) {
                const markerIdx = rawContentSoFar.search(/```|<tool_call/i);
                if (markerIdx !== -1) {
                  holdingForTools = true;
                  if (markerIdx > streamedContentLen) {
                    const safePart = rawContentSoFar.slice(streamedContentLen, markerIdx);
                    writeSse(res, {
                      id: completionId,
                      object: 'chat.completion.chunk',
                      created,
                      model,
                      choices: [{ index: 0, delta: { content: safePart }, finish_reason: null }],
                    });
                    streamedContentLen = markerIdx;
                  }
                } else {
                  // Keep a 12-char lookahead so split markers across chunks don't leak
                  const safeEnd = Math.max(streamedContentLen, rawContentSoFar.length - 12);
                  if (safeEnd > streamedContentLen) {
                    const safePart = rawContentSoFar.slice(streamedContentLen, safeEnd);
                    writeSse(res, {
                      id: completionId,
                      object: 'chat.completion.chunk',
                      created,
                      model,
                      choices: [{ index: 0, delta: { content: safePart }, finish_reason: null }],
                    });
                    streamedContentLen = safeEnd;
                  }
                }
              }
            },
          });

          const { text: cleanedText, toolCalls } = hasTools
            ? extractToolCalls(fullContent)
            : { text: fullContent, toolCalls: [] };

          if (finalUrl.includes('/a/chat/s/')) {
            sessionTracker.recordTurn(plan.sessionKey, finalUrl, plan.hashes, cleanedText, toolCalls);
          }

          const finishReason = toolCalls.length > 0 ? 'tool_calls' : 'stop';
          const usage = {
            prompt_tokens: estimateTokens(plan.prompt),
            completion_tokens: estimateTokens(fullThink + fullContent),
            total_tokens: estimateTokens(plan.prompt) + estimateTokens(fullThink + fullContent),
          };

          log(`<- Done finish=${finishReason} toolCalls=${toolCalls.length} chars=${fullContent.length}`);

          if (stream) {
            if (hasTools) {
              // Flush any remaining non-tool-call text that wasn't streamed yet
              const remainingText = cleanedText.slice(streamedContentLen);
              if (remainingText) {
                writeSse(res, {
                  id: completionId,
                  object: 'chat.completion.chunk',
                  created,
                  model,
                  choices: [{ index: 0, delta: { content: remainingText }, finish_reason: null }],
                });
              }
              if (toolCalls.length > 0) {
                writeSse(res, {
                  id: completionId,
                  object: 'chat.completion.chunk',
                  created,
                  model,
                  choices: [{
                    index: 0,
                    delta: {
                      tool_calls: toolCalls.map((tc, index) => ({ index, ...tc })),
                    },
                    finish_reason: null,
                  }],
                });
              }
            }

            writeSse(res, {
              id: completionId,
              object: 'chat.completion.chunk',
              created,
              model,
              choices: [{ index: 0, delta: {}, finish_reason: finishReason }],
              usage,
            });
            res.write('data: [DONE]\n\n');
            res.end();
          } else {
            const message = {
              role: 'assistant',
              content: cleanedText || (toolCalls.length > 0 ? null : ''),
            };
            if (fullThink) message.reasoning_content = fullThink;
            if (toolCalls.length > 0) message.tool_calls = toolCalls;

            sendJson(res, 200, {
              id: completionId,
              object: 'chat.completion',
              created,
              model,
              choices: [{ index: 0, message, finish_reason: finishReason }],
              usage,
            });
          }
        });
      } catch (err) {
        log('Error handling request:', err.message);
        if (!res.headersSent) {
          sendJson(res, 500, { error: { message: err.message, type: 'bridge_error' } });
        } else {
          res.end();
        }
      }
      return;
    }

    sendJson(res, 404, { error: { message: `Not found: ${urlPath}` } });
  });
}

// ============================================================================
// 7. Entrypoint
// ============================================================================
const isMain = process.argv[1] && path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url));

if (isMain) {
  if (process.argv.includes('--init-opencode')) {
    initOpencodeConfig();
  }

  const server = createBridgeServer();
  server.listen(PORT, '127.0.0.1', async () => {
    log(`DeepSeek Web Bridge listening on http://127.0.0.1:${PORT}/v1`);
    log(`OpenCode baseURL: http://127.0.0.1:${PORT}/v1`);
    try {
      await cdp.connect();
      log('Ready! If not logged in yet, sign in to DeepSeek in the Edge window.');
    } catch (err) {
      log(`Browser connect deferred (${err.message}). Will retry on first API request.`);
    }
  });
}
