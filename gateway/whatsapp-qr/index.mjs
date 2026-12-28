/**
 * WhatsApp QR gateway — Baileys (unofficial WhatsApp Web protocol).
 *
 * COMPLETELY SEPARATE from the official Cloud API channel: this
 * process holds one scanned session for a disposable/throwaway
 * number only. It has no broadcast endpoint, no automation hooks,
 * and no access to official conversations. The CRM enforces the
 * company-number blacklist; this gateway just reports who it is
 * bound to (me_phone) so the CRM can hard-reject a wrong scan.
 *
 * API (all but /health require header X-Gateway-Secret == env
 * GATEWAY_SECRET; with no secret configured everything is refused):
 *   GET  /status  -> {state, qr_png_data_url, me_phone, me_name}
 *                    state: disconnected|qr|connecting|connected
 *   POST /connect -> start QR login (idempotent)
 *   POST /logout  -> disconnect and wipe auth state
 *   POST /send    -> {to, text} single text message only
 *
 * Inbound messages and connection-state changes are POSTed to env
 * CRM_WEBHOOK_URL with the same secret header.
 */
import http from 'node:http';
import { mkdir, readdir, rm } from 'node:fs/promises';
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

let sock = null;
let state = 'disconnected'; // disconnected | qr | connecting | connected
let qrPngDataUrl = null;
let mePhone = null;
let meName = null;
let reconnectAttempt = 0;
let reconnectTimer = null;
let wantConnected = false; // only auto-reconnect after explicit /connect
let starting = false;

function log(...args) {
  console.log(new Date().toISOString(), ...args);
}

async function notifyCrm(payload) {
  if (!CRM_WEBHOOK_URL) return;
  try {
    const res = await fetch(CRM_WEBHOOK_URL, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        'x-gateway-secret': SECRET,
      },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(10000),
    });
    if (!res.ok) log('crm webhook non-ok', res.status, payload.type);
  } catch (err) {
    log('crm webhook failed', payload.type, String(err?.message || err));
  }
}

function statusPayload() {
  return {
    state,
    qr_png_data_url: state === 'qr' ? qrPngDataUrl : null,
    me_phone: mePhone,
    me_name: meName,
  };
}

async function setState(next) {
  const changed = next !== state;
  state = next;
  if (next !== 'qr') qrPngDataUrl = next === 'connected' ? null : qrPngDataUrl;
  if (changed) {
    log('state ->', next, mePhone ? `me=${mePhone}` : '');
    await notifyCrm({
      type: 'connection',
      state: next,
      me_phone: mePhone,
      me_name: meName,
    });
  }
}

async function clearAuthDir() {
  await mkdir(AUTH_DIR, { recursive: true });
  for (const name of await readdir(AUTH_DIR)) {
    await rm(`${AUTH_DIR}/${name}`, { recursive: true, force: true });
  }
}

function scheduleReconnect() {
  if (!wantConnected || reconnectTimer) return;
  reconnectAttempt += 1;
  // Exponential backoff 2s -> 60s cap; never hammer WhatsApp.
  const delay = Math.min(60000, 2000 * 2 ** (reconnectAttempt - 1));
  log(`reconnect in ${delay}ms (attempt ${reconnectAttempt})`);
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    startSocket().catch((err) => log('reconnect failed', String(err)));
  }, delay);
}

function extractText(message) {
  if (!message) return '';
  return (
    message.conversation ||
    message.extendedTextMessage?.text ||
    message.imageMessage?.caption ||
    message.videoMessage?.caption ||
    ''
  );
}

async function startSocket() {
  if (sock || starting) return;
  starting = true;
  try {
    await mkdir(AUTH_DIR, { recursive: true });
    const { state: authState, saveCreds } =
      await useMultiFileAuthState(AUTH_DIR);
    await setState('connecting');
    sock = makeWASocket({
      auth: authState,
      // Normal desktop Chrome identity, as a person scanning from
      // WhatsApp Web would present. Not disguised as anything else.
      browser: Browsers?.windows ? Browsers.windows('Chrome') : ['Windows', 'Chrome', '126.0.0.0'],
      markOnlineOnConnect: false,
      syncFullHistory: false,
      generateHighQualityLinkPreview: false,
    });

    sock.ev.on('creds.update', saveCreds);

    sock.ev.on('connection.update', async (update) => {
      const { connection, lastDisconnect, qr } = update;
      if (qr) {
        try {
          qrPngDataUrl = await QRCode.toDataURL(qr, { width: 320, margin: 2 });
        } catch (err) {
          log('qr render failed', String(err));
          qrPngDataUrl = null;
        }
        await setState('qr');
      }
      if (connection === 'open') {
        reconnectAttempt = 0;
        const me = sock?.user || {};
        // me.id looks like "85291234567:12@s.whatsapp.net".
        mePhone = (me.id || '').split('@')[0].split(':')[0] || null;
        meName = me.name || me.verifiedName || null;
        await setState('connected');
      }
      if (connection === 'close') {
        const statusCode =
          lastDisconnect?.error?.output?.statusCode ??
          lastDisconnect?.error?.output?.payload?.statusCode;
        log('connection closed, statusCode =', statusCode);
        sock = null;
        if (statusCode === DisconnectReason.loggedOut) {
          // Session invalidated / logged out from the phone: wipe
          // auth so the next /connect starts a fresh QR login.
          wantConnected = false;
          mePhone = null;
          meName = null;
          await clearAuthDir().catch((err) => log('clear auth failed', String(err)));
          await setState('disconnected');
          return;
        }
        if (wantConnected) {
          await setState('connecting');
          scheduleReconnect();
        } else {
          await setState('disconnected');
        }
      }
    });

    sock.ev.on('messages.upsert', async ({ messages, type }) => {
      if (type !== 'notify') return;
      for (const msg of messages || []) {
        const jid = msg.key?.remoteJid || '';
        // 1:1 chats only: no groups, no status/broadcast lists.
        if (!jid.endsWith('@s.whatsapp.net')) continue;
        const text = extractText(msg.message);
        if (!text) continue;
        const peerPhone = jid.split('@')[0].split(':')[0];
        await notifyCrm({
          type: 'message',
          direction: msg.key?.fromMe ? 'outgoing' : 'incoming',
          me_phone: mePhone,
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
    starting = false;
  }
}

async function logout() {
  wantConnected = false;
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  const current = sock;
  sock = null;
  if (current) {
    try {
      await current.logout();
    } catch {
      try { current.end?.(undefined); } catch { /* already closed */ }
    }
  }
  mePhone = null;
  meName = null;
  qrPngDataUrl = null;
  await clearAuthDir().catch((err) => log('clear auth failed', String(err)));
  await setState('disconnected');
}

function secretOk(req) {
  if (!SECRET) return false; // unconfigured gateway refuses everything
  const given = req.headers['x-gateway-secret'] || '';
  const a = Buffer.from(String(given));
  const b = Buffer.from(SECRET);
  return a.length === b.length && timingSafeEqual(a, b);
}

function sendJson(res, code, payload) {
  const body = JSON.stringify(payload);
  res.writeHead(code, { 'content-type': 'application/json' });
  res.end(body);
}

async function readJson(req) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > 64 * 1024) throw new Error('body too large');
    chunks.push(chunk);
  }
  if (!chunks.length) return {};
  return JSON.parse(Buffer.concat(chunks).toString('utf8'));
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url || '/', 'http://localhost');
  try {
    if (req.method === 'GET' && url.pathname === '/health') {
      return sendJson(res, 200, { ok: true });
    }
    if (!secretOk(req)) {
      return sendJson(res, SECRET ? 401 : 503, {
        ok: false,
        error: SECRET ? 'bad secret' : 'gateway secret not configured',
      });
    }
    if (req.method === 'GET' && url.pathname === '/status') {
      return sendJson(res, 200, statusPayload());
    }
    if (req.method === 'POST' && url.pathname === '/connect') {
      wantConnected = true;
      reconnectAttempt = 0;
      if (!sock) await startSocket();
      return sendJson(res, 200, { ok: true, ...statusPayload() });
    }
    if (req.method === 'POST' && url.pathname === '/logout') {
      await logout();
      return sendJson(res, 200, { ok: true, ...statusPayload() });
    }
    if (req.method === 'POST' && url.pathname === '/send') {
      // Single text message only. There is deliberately no
      // broadcast / bulk endpoint on this channel.
      const body = await readJson(req);
      const to = String(body.to || '').replace(/\D+/g, '');
      const text = String(body.text || '').trim();
      if (!to || to.length < 8 || to.length > 15) {
        return sendJson(res, 400, { ok: false, error: 'invalid to' });
      }
      if (!text) return sendJson(res, 400, { ok: false, error: 'empty text' });
      if (state !== 'connected' || !sock) {
        return sendJson(res, 409, { ok: false, error: 'not connected', state });
      }
      const sent = await sock.sendMessage(`${to}@s.whatsapp.net`, { text });
      return sendJson(res, 200, {
        ok: true,
        provider_id: sent?.key?.id || null,
      });
    }
    return sendJson(res, 404, { ok: false, error: 'not found' });
  } catch (err) {
    log('request failed', req.method, url.pathname, String(err?.message || err));
    return sendJson(res, 500, { ok: false, error: 'gateway error' });
  }
});

server.listen(PORT, HOST, () => {
  log(`whatsapp-qr gateway listening on ${HOST}:${PORT} (auth dir ${AUTH_DIR})`);
  if (!SECRET) log('WARNING: GATEWAY_SECRET not set — all API calls refused');
  if (!CRM_WEBHOOK_URL) log('WARNING: CRM_WEBHOOK_URL not set — inbound messages will not reach the CRM');
});
