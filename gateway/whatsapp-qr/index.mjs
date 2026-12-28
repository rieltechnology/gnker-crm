/**
 * WhatsApp QR gateway — Baileys (unofficial WhatsApp Web protocol).
 *
 * COMPLETELY SEPARATE from the official Cloud API channel: this
 * process holds scanned sessions for disposable/throwaway numbers
 * only. It has no broadcast endpoint, no automation hooks, and no
 * access to official conversations. The CRM enforces the
 * company-number blacklist per account; this gateway just reports
 * who each session is bound to (me_phone) so the CRM can
 * hard-reject a wrong scan.
 *
 * Multi small-number architecture: ONE process, one Baileys
 * socket + auth dir PER account (AUTH_DIR/<account_id>), sessions
 * in a Map keyed by account_id. Chosen over one container per
 * account because accounts are added dynamically in the CRM UI
 * (containers cannot be spawned per UI action) and memory is
 * shared: ~60-80MB base + ~25-45MB per session, vs ~80-150MB
 * per container. MAX_SESSIONS (default 10) caps the budget;
 * mem_limit 512m recommended. A legacy single-account auth state
 * at AUTH_DIR root is adopted by the first account that connects
 * (moved into its dir) so the existing scanned login survives.
 *
 * API (all but /health require header X-Gateway-Secret matching
 * GATEWAY_SECRET; with no secret configured everything is refused):
 *   GET  /status?account_id=N   -> {account_id, state, ...}
 *   GET  /statuses              -> {sessions: {N: {state, ...}}}
 *   POST /connect {account_id}  -> start QR login (idempotent)
 *   POST /logout  {account_id}  -> disconnect + wipe that auth
 *   POST /send    {account_id, to, text} single text only
 *   POST /check   {account_id, to} -> {exists} onWhatsApp pre-check
 *   POST /send-image {account_id, to, image_base64, mime, caption}
 * Calls without account_id use the legacy "default" session
 * (auth at AUTH_DIR root) for backward compatibility.
 *
 * Inbound messages and connection-state changes are POSTed to env
 * CRM_WEBHOOK_URL with the same secret header and account_id.
 */
import http from 'node:http';
import { mkdir, readdir, rename, rm, stat } from 'node:fs/promises';
import { timingSafeEqual } from 'node:crypto';
import QRCode from 'qrcode';
import {
  Browsers,
  DisconnectReason,
  makeWASocket,
  useMultiFileAuthState,
} from 'baileys';

const PORT = Number(process.env.PORT || 8791);
const HOST = process.env.HOST || '0.0.0.0';
const SECRET = process.env.GATEWAY_SECRET || '';
const CRM_WEBHOOK_URL = process.env.CRM_WEBHOOK_URL || '';
const AUTH_DIR = process.env.AUTH_DIR || '/data/auth';
const MAX_SESSIONS = Number(process.env.MAX_SESSIONS || 10);

const sessions = new Map(); // key -> session object
let legacyAdopted = false;

function log(...args) {
  console.log(new Date().toISOString(), ...args);
}

function sessionKey(accountId) {
  if (accountId === null || accountId === undefined || accountId === '') {
    return 'default';
  }
  const key = String(accountId);
  // Numeric CRM account ids only — never a path fragment.
  return /^\d+$/.test(key) ? key : null;
}

function authDirFor(key) {
  return key === 'default' ? AUTH_DIR : `${AUTH_DIR}/${key}`;
}

function getSession(key) {
  let session = sessions.get(key);
  if (!session) {
    session = {
      key,
      accountId: key === 'default' ? null : Number(key),
      sock: null,
      state: 'disconnected', // disconnected|qr|connecting|connected
      qrPngDataUrl: null,
      mePhone: null,
      meName: null,
      reconnectAttempt: 0,
      disconnectCode: null,
      reconnectTimer: null,
      wantConnected: false,
      starting: false,
    };
    sessions.set(key, session);
  }
  return session;
}

async function notifyCrm(session, payload) {
  if (!CRM_WEBHOOK_URL) return;
  try {
    const res = await fetch(CRM_WEBHOOK_URL, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        'x-gateway-secret': SECRET,
      },
      body: JSON.stringify({ account_id: session.accountId, ...payload }),
      signal: AbortSignal.timeout(10000),
    });
    if (!res.ok) log('crm webhook non-ok', res.status, payload.type);
  } catch (err) {
    log('crm webhook failed', payload.type, String(err?.message || err));
  }
}

function statusPayload(session) {
  return {
    account_id: session.accountId,
    state: session.state,
    qr_png_data_url: session.state === 'qr' ? session.qrPngDataUrl : null,
    me_phone: session.mePhone,
    me_name: session.meName,
    disconnect_code: session.disconnectCode,
  };
}

async function setState(session, next) {
  const changed = next !== session.state;
  session.state = next;
  if (next !== 'qr') {
    session.qrPngDataUrl =
      next === 'connected' ? null : session.qrPngDataUrl;
  }
  if (changed) {
    log(
      `[${session.key}] state ->`, next,
      session.mePhone ? `me=${session.mePhone}` : '',
    );
    await notifyCrm(session, {
      type: 'connection',
      state: next,
      me_phone: session.mePhone,
      me_name: session.meName,
      disconnect_code: session.disconnectCode,
    });
  }
}

async function clearAuthDir(key) {
  const dir = authDirFor(key);
  await mkdir(dir, { recursive: true });
  for (const name of await readdir(dir)) {
    // Root dir also holds per-account subdirs — never wipe those
    // when clearing the legacy default session.
    if (key === 'default' && /^\d+$/.test(name)) continue;
    await rm(`${dir}/${name}`, { recursive: true, force: true });
  }
}

async function adoptLegacyAuth(key) {
  // One-time: move a pre-multi-account auth state (files at
  // AUTH_DIR root) into the first real account's dir.
  if (key === 'default' || legacyAdopted) return;
  legacyAdopted = true;
  const dir = authDirFor(key);
  await mkdir(dir, { recursive: true });
  const existing = await readdir(dir).catch(() => []);
  if (existing.length) return;
  const rootEntries = await readdir(AUTH_DIR).catch(() => []);
  for (const name of rootEntries) {
    if (/^\d+$/.test(name)) continue; // other accounts' dirs
    const from = `${AUTH_DIR}/${name}`;
    const info = await stat(from).catch(() => null);
    if (!info?.isFile()) continue;
    await rename(from, `${dir}/${name}`).catch((err) =>
      log(`[${key}] legacy auth adopt failed`, name, String(err)),
    );
  }
  log(`[${key}] adopted legacy auth state if present`);
}

function scheduleReconnect(session) {
  if (!session.wantConnected || session.reconnectTimer) return;
  session.reconnectAttempt += 1;
  const delay = Math.min(
    60000, 2000 * 2 ** (session.reconnectAttempt - 1),
  );
  log(`[${session.key}] reconnect in ${delay}ms (attempt ${session.reconnectAttempt})`);
  session.reconnectTimer = setTimeout(() => {
    session.reconnectTimer = null;
    startSocket(session).catch((err) =>
      log(`[${session.key}] reconnect failed`, String(err)),
    );
  }, delay);
}

function extractText(message) {
  if (!message) return '';
  return (
    message.conversation ||
    message.extendedTextMessage?.text ||
    message.imageMessage?.caption ||
    message.videoMessage?.caption ||
    (message.imageMessage ? '[图片]' : '') ||
    (message.videoMessage ? '[视频]' : '') ||
    ''
  );
}

async function startSocket(session) {
  if (session.sock || session.starting) return;
  session.starting = true;
  try {
    await adoptLegacyAuth(session.key);
    const dir = authDirFor(session.key);
    await mkdir(dir, { recursive: true });
    const { state: authState, saveCreds } =
      await useMultiFileAuthState(dir);
    await setState(session, 'connecting');
    const sock = makeWASocket({
      auth: authState,
      browser: Browsers?.windows
        ? Browsers.windows('Chrome')
        : ['Windows', 'Chrome', '126.0.0.0'],
      markOnlineOnConnect: false,
      syncFullHistory: false,
      generateHighQualityLinkPreview: false,
    });
    session.sock = sock;

    sock.ev.on('creds.update', saveCreds);

    sock.ev.on('connection.update', async (update) => {
      if (session.sock !== sock) return; // superseded socket
      const { connection, lastDisconnect, qr } = update;
      if (qr) {
        try {
          session.qrPngDataUrl = await QRCode.toDataURL(qr, {
            width: 320, margin: 2,
          });
        } catch (err) {
          log(`[${session.key}] qr render failed`, String(err));
          session.qrPngDataUrl = null;
        }
        await setState(session, 'qr');
      }
      if (connection === 'open') {
        session.reconnectAttempt = 0;
        session.disconnectCode = null;
        const me = sock?.user || {};
        session.mePhone =
          (me.id || '').split('@')[0].split(':')[0] || null;
        session.meName = me.name || me.verifiedName || null;
        await setState(session, 'connected');
      }
      if (connection === 'close') {
        const statusCode =
          lastDisconnect?.error?.output?.statusCode ??
          lastDisconnect?.error?.output?.payload?.statusCode;
        log(`[${session.key}] connection closed, statusCode =`, statusCode);
        session.disconnectCode = statusCode ?? null;
        session.sock = null;
        if (statusCode === DisconnectReason.loggedOut) {
          session.wantConnected = false;
          session.mePhone = null;
          session.meName = null;
          await clearAuthDir(session.key).catch((err) =>
            log(`[${session.key}] clear auth failed`, String(err)),
          );
          await setState(session, 'disconnected');
          return;
        }
        if (session.wantConnected) {
          await setState(session, 'connecting');
          scheduleReconnect(session);
        } else {
          await setState(session, 'disconnected');
        }
      }
    });

    sock.ev.on('messages.upsert', async ({ messages, type }) => {
      if (type !== 'notify') return;
      for (const msg of messages || []) {
        const jid = msg.key?.remoteJid || '';
        if (!jid.endsWith('@s.whatsapp.net')) continue;
        const text = extractText(msg.message);
        if (!text) continue;
        const peerPhone = jid.split('@')[0].split(':')[0];
        await notifyCrm(session, {
          type: 'message',
          direction: msg.key?.fromMe ? 'outgoing' : 'incoming',
          me_phone: session.mePhone,
          peer_phone: peerPhone,
          peer_name: msg.pushName || '',
          text,
          provider_id: msg.key?.id || null,
          timestamp: msg.messageTimestamp
            ? Number(msg.messageTimestamp)
            : null,
        });
      }
    });
  } finally {
    session.starting = false;
  }
}

async function logout(session) {
  session.wantConnected = false;
  if (session.reconnectTimer) {
    clearTimeout(session.reconnectTimer);
    session.reconnectTimer = null;
  }
  const current = session.sock;
  session.sock = null;
  if (current) {
    try {
      await current.logout();
    } catch {
      try { current.end?.(undefined); } catch { /* already closed */ }
    }
  }
  session.mePhone = null;
  session.meName = null;
  session.qrPngDataUrl = null;
  await clearAuthDir(session.key).catch((err) =>
    log(`[${session.key}] clear auth failed`, String(err)),
  );
  await setState(session, 'disconnected');
}

function secretOk(req) {
  if (!SECRET) return false;
  const given = req.headers['x-gateway-secret'] || '';
  const a = Buffer.from(String(given));
  const b = Buffer.from(SECRET);
  return a.length === b.length && timingSafeEqual(a, b);
}

function sendJson(res, code, payload) {
  res.writeHead(code, { 'content-type': 'application/json' });
  res.end(JSON.stringify(payload));
}

async function readJson(req, maxBytes = 64 * 1024) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > maxBytes) throw new Error('body too large');
    chunks.push(chunk);
  }
  if (!chunks.length) return {};
  return JSON.parse(Buffer.concat(chunks).toString('utf8'));
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url || '/', 'http://localhost');
  try {
    if (req.method === 'GET' && url.pathname === '/health') {
      return sendJson(res, 200, { ok: true, sessions: sessions.size });
    }
    if (!secretOk(req)) {
      return sendJson(res, SECRET ? 401 : 503, {
        ok: false,
        error: SECRET ? 'bad secret' : 'gateway secret not configured',
      });
    }
    if (req.method === 'GET' && url.pathname === '/statuses') {
      const out = {};
      for (const session of sessions.values()) {
        out[session.key] = statusPayload(session);
      }
      return sendJson(res, 200, { ok: true, sessions: out });
    }
    if (req.method === 'GET' && url.pathname === '/status') {
      const key = sessionKey(url.searchParams.get('account_id'));
      if (key === null) {
        return sendJson(res, 400, { ok: false, error: 'invalid account_id' });
      }
      return sendJson(res, 200, statusPayload(getSession(key)));
    }
    if (req.method === 'POST' &&
        ['/connect', '/logout', '/send', '/send-image', '/check']
          .includes(url.pathname)) {
      // Image payloads are base64 (<=10MB decoded -> ~14MB body).
      const body = await readJson(
        req, url.pathname === '/send-image' ? 16 * 1024 * 1024 : 64 * 1024,
      );
      const key = sessionKey(body.account_id);
      if (key === null) {
        return sendJson(res, 400, { ok: false, error: 'invalid account_id' });
      }
      const session = getSession(key);
      if (url.pathname === '/connect') {
        const active = [...sessions.values()].filter(
          (s) => s.wantConnected || s.sock,
        ).length;
        if (!session.wantConnected && !session.sock &&
            active >= MAX_SESSIONS) {
          return sendJson(res, 429, {
            ok: false,
            error: `gateway session limit ${MAX_SESSIONS} reached`,
          });
        }
        session.wantConnected = true;
        session.reconnectAttempt = 0;
        if (!session.sock) await startSocket(session);
        return sendJson(res, 200, { ok: true, ...statusPayload(session) });
      }
      if (url.pathname === '/logout') {
        await logout(session);
        return sendJson(res, 200, { ok: true, ...statusPayload(session) });
      }
      // /send + /send-image — single message only, no broadcast.
      const to = String(body.to || '').replace(/\D+/g, '');
      if (!to || to.length < 8 || to.length > 15) {
        return sendJson(res, 400, { ok: false, error: 'invalid to' });
      }
      if (session.state !== 'connected' || !session.sock) {
        return sendJson(res, 409, {
          ok: false, error: 'not connected', state: session.state,
        });
      }
      const jid = `${to}@s.whatsapp.net`;
      if (url.pathname === '/check') {
        // Number pre-check only — sends nothing.
        const results = await session.sock.onWhatsApp(jid);
        const hit = Array.isArray(results) ? results[0] : null;
        return sendJson(res, 200, {
          ok: true, exists: Boolean(hit?.exists),
          jid: hit?.jid || null,
        });
      }
      if (url.pathname === '/send-image') {
        const mime = String(body.mime || '');
        if (!['image/jpeg', 'image/png', 'image/gif', 'image/webp']
            .includes(mime)) {
          return sendJson(res, 400, { ok: false, error: 'invalid mime' });
        }
        const image = Buffer.from(
          String(body.image_base64 || ''), 'base64',
        );
        if (!image.length || image.length > 10 * 1024 * 1024) {
          return sendJson(res, 400, {
            ok: false, error: 'invalid image size',
          });
        }
        const caption = String(body.caption || '').trim();
        const sent = await session.sock.sendMessage(jid, {
          image, mimetype: mime,
          ...(caption ? { caption } : {}),
        });
        return sendJson(res, 200, {
          ok: true, provider_id: sent?.key?.id || null,
        });
      }
      const text = String(body.text || '').trim();
      if (!text) return sendJson(res, 400, { ok: false, error: 'empty text' });
      const sent = await session.sock.sendMessage(jid, { text });
      return sendJson(res, 200, {
        ok: true, provider_id: sent?.key?.id || null,
      });
    }
    return sendJson(res, 404, { ok: false, error: 'not found' });
  } catch (err) {
    log('request failed', req.method, url.pathname, String(err?.message || err));
    return sendJson(res, 500, { ok: false, error: 'gateway error' });
  }
});

server.listen(PORT, HOST, () => {
  log(`whatsapp-qr gateway listening on ${HOST}:${PORT} (auth dir ${AUTH_DIR}, max sessions ${MAX_SESSIONS})`);
  if (!SECRET) log('WARNING: GATEWAY_SECRET not set — all API calls refused');
  if (!CRM_WEBHOOK_URL) log('WARNING: CRM_WEBHOOK_URL not set — inbound messages will not reach the CRM');
});
