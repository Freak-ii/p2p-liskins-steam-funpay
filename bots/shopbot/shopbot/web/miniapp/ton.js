/* Минимальные ячейки TON для оплаты через TON Connect прямо в мини-приложении (без внешних библиотек).
   tonPay.tonMessage(...)    — перевод TON с комментарием «DPB-<заказ>»
   tonPay.usdtMessage(...)   — перевод USDT (жетон, TEP-74) с тем же комментарием
   Сообщения — в формате sendTransaction TON Connect: {address, amount, payload(BOC base64)}. */
(function (root) {
  "use strict";

  function Bits() { this.bits = []; }
  Bits.prototype.bit = function (b) { this.bits.push(b ? 1 : 0); return this; };
  Bits.prototype.uint = function (value, n) {
    let v = BigInt(value);
    for (let i = n - 1; i >= 0; i--) this.bits.push(Number((v >> BigInt(i)) & 1n));
    return this;
  };
  Bits.prototype.int = function (value, n) {
    let v = BigInt(value);
    if (v < 0n) v = (1n << BigInt(n)) + v;
    return this.uint(v, n);
  };
  Bits.prototype.bytes = function (arr) { for (const b of arr) this.uint(b, 8); return this; };
  Bits.prototype.coins = function (value) {            // VarUInteger 16: длина в байтах (4 бита) + число
    let v = BigInt(value);
    if (v === 0n) return this.uint(0, 4);
    let len = 0;
    for (let t = v; t > 0n; t >>= 8n) len++;
    return this.uint(len, 4).uint(v, len * 8);
  };
  Bits.prototype.address = function (a) {              // MsgAddressInt addr_std, без anycast
    if (!a) return this.uint(0, 2);                     // addr_none
    return this.uint(2, 2).bit(0).int(a.wc, 8).bytes(a.hash);
  };

  // ------------------------------------------------------------------ BOC одной ячейки без ссылок
  function boc(bits) {
    const b = bits.bits.slice();
    if (b.length > 1023) throw new Error("ячейка больше 1023 бит");
    const full = Math.floor(b.length / 8), part = b.length % 8 ? 1 : 0;
    if (part) { b.push(1); while (b.length % 8) b.push(0); }   // тег завершения
    const data = [];
    for (let i = 0; i < b.length; i += 8) {
      let x = 0;
      for (let j = 0; j < 8; j++) x = (x << 1) | b[i + j];
      data.push(x);
    }
    const cell = [0, full * 2 + part].concat(data);   // d1: 0 ссылок; d2: длина данных
    const out = [0xb5, 0xee, 0x9c, 0x72,
      0x01,              // has_idx=0 has_crc32c=0 has_cache_bits=0 flags=0 size_bytes=1
      0x01,              // off_bytes=1
      0x01, 0x01, 0x00,  // cells=1 roots=1 absent=0
      cell.length,       // tot_cells_size
      0x00]              // root index
      .concat(cell);
    return b64(out);
  }

  const B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  function b64(bytes) {
    let s = "";
    for (let i = 0; i < bytes.length; i += 3) {
      const n = (bytes[i] << 16) | ((bytes[i + 1] || 0) << 8) | (bytes[i + 2] || 0);
      s += B64[(n >> 18) & 63] + B64[(n >> 12) & 63] +
        (i + 1 < bytes.length ? B64[(n >> 6) & 63] : "=") + (i + 2 < bytes.length ? B64[n & 63] : "=");
    }
    return s;
  }
  function unb64(s) {
    s = s.replace(/-/g, "+").replace(/_/g, "/").replace(/=+$/, "");
    const out = [];
    let buf = 0, n = 0;
    for (const ch of s) {
      const v = B64.indexOf(ch);
      if (v < 0) throw new Error("плохой base64");
      buf = (buf << 6) | v; n += 6;
      if (n >= 8) { n -= 8; out.push((buf >> n) & 255); }
    }
    return out;
  }

  // ------------------------------------------------------------------ адреса
  function crc16(bytes) {
    let crc = 0;
    for (const byte of bytes) {
      crc ^= byte << 8;
      for (let i = 0; i < 8; i++) crc = crc & 0x8000 ? ((crc << 1) ^ 0x1021) & 0xffff : (crc << 1) & 0xffff;
    }
    return crc;
  }
  function parseAddress(s) {
    s = String(s || "").trim();
    let m = /^(-?\d+):([0-9a-fA-F]{64})$/.exec(s);
    if (m) {
      const hash = [];
      for (let i = 0; i < 64; i += 2) hash.push(parseInt(m[2].slice(i, i + 2), 16));
      return { wc: parseInt(m[1], 10), hash: hash, bounceable: true };
    }
    const raw = unb64(s);
    if (raw.length !== 36) throw new Error("неверный адрес TON");
    const crc = crc16(raw.slice(0, 34));
    if (((crc >> 8) & 255) !== raw[34] || (crc & 255) !== raw[35]) throw new Error("адрес TON с ошибкой");
    const wc = raw[1] > 127 ? raw[1] - 256 : raw[1];
    return { wc: wc, hash: raw.slice(2, 34), bounceable: (raw[0] & 0x11) === 0x11 };
  }
  function friendly(a, bounceable) {
    const body = [bounceable ? 0x11 : 0x51, a.wc & 255].concat(a.hash);
    const crc = crc16(body);
    return b64(body.concat([(crc >> 8) & 255, crc & 255])).replace(/\+/g, "-").replace(/\//g, "_");
  }

  function utf8(s) { return Array.from(new TextEncoder().encode(String(s))); }
  function commentBits(text) { return new Bits().uint(0, 32).bytes(utf8(text)); }

  // ------------------------------------------------------------------ сообщения TON Connect
  function tonMessage(to, nano, comment) {
    const a = parseAddress(to);
    return { address: friendly(a, a.bounceable), amount: String(BigInt(nano)), payload: boc(commentBits(comment)) };
  }

  // queryId — любое 64-битное число; units — USDT × 10^6; forward 1 нанотон, чтобы комментарий дошёл до магазина
  function usdtMessage(opts) {
    const dest = parseAddress(opts.to), resp = parseAddress(opts.from), jw = parseAddress(opts.jettonWallet);
    const p = new Bits()
      .uint(0x0f8a7ea5, 32).uint(opts.queryId || Date.now(), 64)
      .coins(opts.units).address(dest).address(resp)
      .bit(0)                          // custom_payload: нет
      .coins(opts.forwardNano == null ? 1 : opts.forwardNano)
      .bit(0)                          // forward_payload в той же ячейке
      .uint(0, 32).bytes(utf8(opts.comment || ""));
    return { address: friendly(jw, true), amount: String(BigInt(opts.attachNano || 50000000)), payload: boc(p) };
  }

  const api = { Bits: Bits, boc: boc, parseAddress: parseAddress, friendly: friendly, tonMessage: tonMessage,
    usdtMessage: usdtMessage, commentBits: commentBits };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.tonPay = api;
})(typeof window !== "undefined" ? window : globalThis);
