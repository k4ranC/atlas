// Links to WhatsApp as a linked device (scan the QR once) and forwards every incoming message to Atlas.
import makeWASocket, { useMultiFileAuthState, DisconnectReason, fetchLatestBaileysVersion } from '@whiskeysockets/baileys';
import pino from 'pino';
import QRCode from 'qrcode';
import { mkdirSync, readdirSync, unlinkSync } from 'fs';

const HUB = process.env.ATLAS_URL || 'http://localhost:8765';
const AUTH = new URL('../data/wa_auth', import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1');

// Atlas launches this and owns it: when Atlas goes, so do we (a stray copy would fight the new one for the session).
const parent = Number(process.env.ATLAS_PID);
if (parent) setInterval(() => { try { process.kill(parent, 0); } catch { process.exit(0); } }, 3000);

const names = new Map();   // jid -> the name in his address book when WhatsApp shares it, else the sender's own profile name
const post = (body) => fetch(HUB + '/api/whatsapp_in', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) }).catch((e) => console.log('Atlas unreachable:', e.message));

async function start() {
  const { state, saveCreds } = await useMultiFileAuthState(decodeURIComponent(AUTH));
  const { version } = await fetchLatestBaileysVersion();
  // markOnlineOnConnect false: an "online" linked device makes WhatsApp mute the phone's notifications,
  // so Atlas reading a message silently was costing him every buzz. Messages still arrive here.
  const sock = makeWASocket({ version, auth: state, logger: pino({ level: 'silent' }), syncFullHistory: false, markOnlineOnConnect: false });
  sock.ev.on('creds.update', saveCreds);
  const learn = (cs) => cs.forEach((c) => { const n = c.name || c.notify || c.verifiedName; if (c.id && n && (c.name || !names.has(c.id))) names.set(c.id, n); });
  sock.ev.on('contacts.upsert', learn); sock.ev.on('contacts.update', learn);
  sock.ev.on('call', (calls) => calls.forEach((c) => { if (c.status === 'offer') post({ chat: c.from, name: names.get(c.from) || '', text: '', call: true, ts: Math.floor(Date.now() / 1000) }); }));
  sock.ev.on('connection.update', ({ connection, lastDisconnect, qr }) => {
    if (qr) {
      console.log('New QR: scan with WhatsApp > Settings > Linked devices > Link a device.');
      const dir = decodeURIComponent(new URL('../data/screenwatch', import.meta.url).pathname).replace(/^\/([A-Za-z]:)/, '$1');
      mkdirSync(dir, { recursive: true });
      // A new QR comes every ~20s until he scans one: keep only the latest image.
      readdirSync(dir).filter((f) => f.startsWith('wa_qr_')).forEach((f) => { try { unlinkSync(dir + '/' + f); } catch {} });
      const file = dir + '/wa_qr_' + Date.now() + '.png';
      QRCode.toFile(file, qr, { width: 420 }).then(() => fetch(HUB + '/api/internal/card', { method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ id: 'wa_qr', kind: 'media', kicker: '', title: 'Link WhatsApp', highlight: 'WhatsApp > Settings > Linked devices > Link a device', media: { src: file } }) })).catch((e) => console.log(e.message));
    }
    if (connection === 'open') { console.log('WhatsApp linked and listening.'); fetch(HUB + '/api/internal/remove_card', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ id: 'wa_qr' }) }).catch(() => {}); }
    if (connection === 'close') {
      const code = lastDisconnect?.error?.output?.statusCode;
      // Exit 3 tells Atlas to set the dead link aside and start again, which puts a fresh QR on the HUD.
      if (code === DisconnectReason.loggedOut) { console.log('Logged out by WhatsApp.'); process.exit(3); }
      setTimeout(start, 3000);
    }
  });
  sock.ev.on('messages.upsert', async ({ messages, type }) => {
    if (type !== 'notify') return;
    for (const m of messages) {
      if (!m.message) continue;
      const mine = !!m.key.fromMe;
      const text = m.message.conversation || m.message.extendedTextMessage?.text || m.message.imageMessage?.caption || '';
      const who = m.key.participant || m.key.remoteJid;   // in a group the sender is the participant, not the group
      if (m.pushName && !names.has(who)) names.set(who, m.pushName);
      const body = { chat: m.key.remoteJid, group: m.key.remoteJid.endsWith('@g.us'), name: mine ? (names.get(m.key.remoteJid) || '') : (names.get(who) || m.pushName || ''), mine, text, ts: Number(m.messageTimestamp) || Math.floor(Date.now() / 1000) };
      try { await fetch(HUB + '/api/whatsapp_in', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) }); }
      catch (e) { console.log('Atlas unreachable:', e.message); }
    }
  });
}
start();
