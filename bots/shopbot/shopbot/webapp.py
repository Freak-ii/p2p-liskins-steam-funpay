"""API мини-приложения: вся покупка внутри окна магазина, чат бота — только для уведомлений.

Покупатель открывает мини-приложение (кнопка «Магазин», t.me/<бот>?startapp, кнопка в канале). Страница
(web/miniapp/index.html) ходит сюда за каталогом, расчётом цены, созданием заказа, статусом оплаты/выдачи,
историей, балансом, уровнем, рефералкой и поддержкой. Те же функции, что в чате бота, через тот же движок Shop.

Кто покупатель — только по подписи Telegram: страница присылает Telegram.WebApp.initData в заголовке
X-Telegram-Init-Data, сервер проверяет HMAC-SHA256 (ключ = HMAC("WebAppData", токен бота)) и свежесть auth_date.
Без верной подписи — 401. В демо-режиме для предпросмотра в браузере можно передать X-Demo-User: <id>.

Маршруты (все /api/app/…) отдаёт и панель (порт 8806), и маленький публичный сервер туннеля (порт 8807):
через туннель наружу видна только витрина и это API, панель владельца — нет.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from aiohttp import web

from shopbot import economy as E
from shopbot.engine import STATUS_TITLES, parse_trade_url, parse_username
from shopbot.payments import USDT_TON_MASTER
from shopbot.pricing import METHOD_TITLES, apply_method
from shopbot.services import delivery_text, service_price
from shopbot.suppliers import SupplierError

log = logging.getLogger("webapp")
PAGE_DIR = Path(__file__).parent / "web" / "miniapp"

INIT_MAX_AGE = 24 * 3600              # initData старше суток не принимаем (Telegram выдаёт новую при каждом открытии)
PRODUCTS = ("stars", "gift", "premium", "steam_keys", "service")
TAG_RE = re.compile(r"<[^>]+>")
# этапы для полоски прогресса заказа
STAGE = {"awaiting_payment": 0, "awaiting_asset": 0, "paid": 1, "received": 1, "delivering": 2,
         "payout_pending": 2, "manual": 2, "need_recipient": 2, "delivered": 3, "paid_out": 3}
FINAL = {"delivered", "paid_out", "refunded", "expired", "cancelled", "rejected"}


# ---------------------------------------------------------------------- подпись Telegram
def init_data_hash(fields: dict[str, str], bot_token: str) -> str:
    """Подпись initData: data_check_string = «key=value» по алфавиту через \\n, все поля кроме hash."""
    dcs = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()


def verify_init_data(raw: str, bot_token: str, *, max_age: float = INIT_MAX_AGE,
                     now: float | None = None) -> dict | None:
    """Проверить Telegram.WebApp.initData. Возвращает {"user": {...}, "start_param": str, "auth_date": int}
    или None, если подпись неверна, данные устарели или нет пользователя."""
    if not raw or not bot_token or len(raw) > 8192:
        return None
    try:
        fields = dict(parse_qsl(raw, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    got = fields.pop("hash", "")
    if not got or not hmac.compare_digest(init_data_hash(fields, bot_token), got.lower()):
        return None
    try:
        auth = int(fields.get("auth_date") or 0)
        user = json.loads(fields.get("user") or "null")
    except ValueError:
        return None
    t = time.time() if now is None else now
    if not auth or t - auth > max_age or auth - t > 300:
        return None
    if not isinstance(user, dict) or not isinstance(user.get("id"), int):
        return None
    return {"user": user, "start_param": str(fields.get("start_param") or ""), "auth_date": auth}


def sign_init_data(user: dict, bot_token: str, *, auth_date: int | None = None, **extra: str) -> str:
    """Собрать подписанную initData (для тестов и демо-предпросмотра)."""
    from urllib.parse import urlencode
    fields = {"user": json.dumps(user, separators=(",", ":"), ensure_ascii=False),
              "auth_date": str(int(time.time()) if auth_date is None else auth_date), **extra}
    fields["hash"] = init_data_hash(fields, bot_token)
    return urlencode(fields)


def plain(text: str) -> str:
    return TAG_RE.sub("", str(text or "")).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


class WebAppError(Exception):
    def __init__(self, text: str, status: int = 400):
        super().__init__(text)
        self.status = status


# ---------------------------------------------------------------------- API
class WebAppAPI:
    def __init__(self, app_state):
        self.st = app_state                      # shopbot.__main__.App: shop, bot, cfg, db
        self._hits: dict[int, list[float]] = {}
        self._checked: dict[str, float] = {}

    # --- служебное
    @property
    def shop(self):
        return self.st.shop

    @property
    def cfg(self):
        return self.st.cfg

    @property
    def db(self):
        return self.st.db

    @property
    def bot(self):
        return self.st.bot

    def _token(self) -> str:
        return str(self.cfg.get("telegram.bot_token") or "")

    def auth(self, request) -> dict:
        raw = request.headers.get("X-Telegram-Init-Data", "")
        info = verify_init_data(raw, self._token()) if raw else None
        if info is None and self.shop.demo:
            demo = request.headers.get("X-Demo-User", "") or request.query.get("demo_user", "")
            if demo.isdigit():
                info = {"user": {"id": int(demo), "first_name": "Демо", "username": f"demo{demo}"},
                        "start_param": "", "auth_date": int(time.time())}
        if info is None:
            raise WebAppError("Откройте магазин из Telegram — не удалось проверить вход", 401)
        u = info["user"]
        uid = int(u["id"])
        hits = [t for t in self._hits.get(uid, []) if time.time() - t < 60]
        if len(hits) >= int(self.cfg.get("miniapp.rate_per_minute") or 120):
            raise WebAppError("Слишком часто, подождите минуту", 429)
        hits.append(time.time())
        self._hits[uid] = hits
        ref = None
        ref_code, src, _ = E.parse_start(info["start_param"])
        if ref_code:
            r = self.db.user_by_ref(ref_code)
            ref = r["id"] if r and r["id"] != uid else None
        row, new = self.db.touch_user(uid, u.get("username") or "", u.get("first_name") or "",
                                      u.get("language_code") or "ru", referred_by=ref)
        if new:
            days = float(self.cfg.get("sources.window_days") or 30)
            if src:
                self.db.set_source(uid, src, days)
            elif ref:
                self.db.set_source(uid, "ref", days)
        if row["blocked"]:
            raise WebAppError("Доступ ограничен — напишите в поддержку", 403)
        return {"uid": uid, "tg": u, "user": row, "new": new}

    def _own(self, who: dict, oid: str):
        o = self.db.order(oid)
        if o is None or int(o["user_id"]) != who["uid"]:
            raise WebAppError("Заказ не найден", 404)
        return o

    def hidden(self) -> set[str]:
        orbit = getattr(self.shop, "orbit", None)
        return set(orbit.menu_hidden()) if orbit is not None else set()

    def is_open(self, product: str) -> bool:
        return product not in self.hidden() and self.shop.rtba.is_open(f"buy.{product}")

    # --- каталог
    def catalog(self) -> dict:
        c, sh = self.cfg, self.shop
        out: dict[str, Any] = {}
        if self.is_open("stars"):
            s = c.get("catalog.stars") or {}
            out["stars"] = {"denominations": list(s.get("denominations") or []), "min": int(s.get("min") or 50),
                            "max": int(s.get("max") or 20000)}
        if self.is_open("gift"):
            out["gift"] = {"items": [{k: g.get(k) for k in ("id", "emoji", "title", "stars")} for g in sh.gifts()]}
        if self.is_open("premium"):
            out["premium"] = {"months": [int(m) for m in c.get("catalog.premium.months") or []]}
        if self.is_open("steam_keys"):
            k = c.get("catalog.steam_keys") or {}
            out["steam_keys"] = {"title": k.get("title"), "usd": k.get("steam_value_usd"),
                                 "max": int(k.get("max_qty") or 50)}
        if self.is_open("service"):
            items = [self._service(it) for it in sh.services.catalog.items() if sh.rtba.is_open(f"svc.{it['id']}")]
            items = [i for i in items if i["variants"]]
            if items:
                out["service"] = {"items": items}
        return out

    def _service(self, it: dict) -> dict:
        sh = self.shop
        vs = []
        for v in it.get("variants") or []:
            row = {"id": str(v["id"]), "title": v.get("title")}
            if it.get("kind") == "topup":
                row.update(min_rub=int(v.get("min_rub") or 100), max_rub=int(v.get("max_rub") or 15000))
            else:
                ch = sh.services.choose(f"{it['id']}:{v['id']}")
                if ch is None:
                    continue
                row["price_rub"] = round(service_price(self.cfg, it, v, ch["cost_rub"])[0])
            vs.append(row)
        fields = sh.services.catalog.fields(it)
        return {"id": it["id"], "emoji": it.get("emoji", ""), "title": it["title"], "short": it.get("short", ""),
                "kind": it.get("kind", "code"), "notice": plain(it.get("notice") or ""),
                "notice_hash": sh.services.catalog.notice_hash(it["id"]), "fields": fields,
                "ask": {f: plain((it.get("ask") or {}).get(f) or "") for f in fields}, "variants": vs}

    def boot(self, who: dict) -> dict:
        c = self.cfg
        u = who["user"]
        bot = self.bot.bot_username if self.bot is not None else "your_shop_bot"
        ch = str(c.get("channel.chat_id") or "")
        return {
            "shop": {"name": c.get("general.shop_name"), "bot": bot, "channel": ch[1:] if ch.startswith("@") else "",
                     "support": str(c.get("general.support_username") or "").lstrip("@"), "demo": self.shop.demo,
                     "test_mode": bool(c.get("general.dry_run")) and not self.shop.demo},
            "me": self.me(who, short=True),
            "catalog": self.catalog(),
            "can_write": bool(u["last_seen"]),
            "methods": METHOD_TITLES,
        }

    # --- расчёт
    def _clean_req(self, d: dict) -> tuple[str, str, int]:
        product = str(d.get("product") or "")
        if product not in PRODUCTS:
            raise WebAppError("Нет такого товара")
        if not self.is_open(product):
            raise WebAppError("Этот раздел сейчас недоступен — загляните чуть позже")
        item = str(d.get("item") or "")[:64]
        try:
            amount = int(d.get("amount") or 1)
        except (TypeError, ValueError):
            raise WebAppError("Количество — числом") from None
        if product == "gift":
            g = self.shop.gift(item)
            if g is None:
                raise WebAppError("Нет такого подарка")
            amount = int(g["stars"])
        elif product == "premium":
            if item not in {str(m) for m in self.cfg.get("catalog.premium.months") or []}:
                raise WebAppError("Нет такого срока")
            amount = 1
        elif product == "service":
            it, v = self.shop.services.catalog.variant(item)
            if it is None or v is None or not self.shop.rtba.is_open(f"svc.{it['id']}"):
                raise WebAppError("Этот товар сейчас недоступен")
            if it.get("kind") != "topup":
                amount = 1
        err = (self.shop.services.catalog.validate(item, amount) if product == "service"
               else self.shop.validate_amount(product, amount))
        if err:
            raise WebAppError(err)
        return product, item, amount

    async def quote(self, who: dict, d: dict) -> dict:
        product, item, amount = self._clean_req(d)
        sh = self.shop
        try:
            q = await sh.quote_buy(who["user"], product, item, amount)
        except (SupplierError, ValueError) as e:
            raise WebAppError(f"Сейчас не получается посчитать цену: {e}") from e
        options = []
        for m in sh.methods_for(product):
            if m == "balance":
                u = who["user"]
                have = float(u["balance_rub"] or 0) + E.bonus_usable(self.cfg, u, q.price_rub - q.discount_rub)
                if have + 1e-9 < q.price_rub - q.discount_rub:
                    continue
            assets = (self.cfg.get(f"payments.{m}.assets") or ["USDT"]) if m in ("crypto", "wallet") else [""]
            for a in assets:
                qq = apply_method(self.cfg, type(q)(**{**q.__dict__, "lines": []}), m, sh.rates, a or "USDT")
                amt = (f"{qq.pay_amount:g} {qq.asset}" if m in ("crypto", "wallet") else
                       f"{int(qq.pay_amount)} ⭐" if m == "stars" else
                       f"подарки на {int(qq.pay_amount)} ⭐" if m == "gift" else
                       f"скины на {qq.pay_amount:g} $" if m == "skins" else f"{qq.total_rub:.2f} ₽")
                note = (f"курс {qq.rate:.2f} ₽" if m == "wallet" else
                        f"комиссия {qq.fee_pct:g}%" if qq.fee_pct else "без комиссии")
                options.append({"method": m, "asset": a, "title": METHOD_TITLES[m] + (f" {a}" if a else ""),
                                "amount": amt, "note": note, "total_rub": qq.total_rub,
                                "inside": m in ("wallet", "stars", "balance")})
        return {"title": q.title, "price_rub": q.price_rub, "discount_rub": q.discount_rub, "tier": q.tier,
                "options": options, "me_username": who["tg"].get("username") or ""}

    # --- заказ
    def _recipient(self, who: dict, product: str, raw: str) -> str:
        raw = str(raw or "").strip()[:200]
        if product == "steam_keys":
            url = parse_trade_url(raw) or (who["user"]["trade_url"] if raw == "last" else None)
            if not url:
                raise WebAppError("Нужна ссылка на обмен Steam целиком (steamcommunity.com/tradeoffer/new/…)")
            self.db.exec("UPDATE users SET trade_url=? WHERE id=?", (url, who["uid"]))
            return url
        if raw in ("me", "@me"):
            raw = who["tg"].get("username") or ""
            if not raw:
                raise WebAppError("У вас нет @username в Telegram — впишите получателя")
        name = parse_username(raw)
        if not name:
            raise WebAppError("Не вижу @username: латиница, цифры и _, 4–32 символа")
        return name

    async def create(self, who: dict, d: dict) -> dict:
        product, item, amount = self._clean_req(d)
        sh = self.shop
        method = str(d.get("method") or "")
        asset = str(d.get("asset") or "USDT").upper()
        if method not in sh.methods_for(product):
            raise WebAppError("Этот способ оплаты сейчас недоступен")
        secret, consent = None, None
        if product == "service":
            it, _v = sh.services.catalog.variant(item)
            c = d.get("consent") or {}
            if not c.get("accepted") or str(c.get("hash") or "") != sh.services.catalog.notice_hash(it["id"]):
                raise WebAppError("Сначала прочитайте, как вы получите товар, и подтвердите")
            consent = {"ts": time.time(), "hash": c["hash"], "via": "miniapp"}
            fields = {}
            for f in sh.services.catalog.fields(it):
                val = str((d.get("fields") or {}).get(f) or "").strip()
                if not val or len(val) > 128 or (f == "login" and " " in val):
                    raise WebAppError("Заполните логин" if f == "login" else "Заполните пароль")
                fields[f] = val
            recipient = fields.get("login") or "chat"
            secret = fields or None
        else:
            recipient = self._recipient(who, product, d.get("recipient"))
        try:
            o, pay = await sh.create_buy(who["uid"], product, item, amount, recipient, method, asset,
                                         secret=secret, consent=consent)
        except (ValueError, SupplierError) as e:
            raise WebAppError(str(e)) from e
        self.db.event(o["id"], "created_in_miniapp")
        if method == "stars" and pay.get("invoice"):
            await self._invoice_link(o)
        return self.order_view(self.db.order(o["id"]), pay)

    async def _invoice_link(self, o) -> str:
        """Счёт в звёздах открывается прямо в мини-приложении (Telegram.WebApp.openInvoice)."""
        p = self.db.one("SELECT url FROM payments WHERE id=?", (o["payment_id"],))
        if p is not None and str(p["url"] or "").startswith("https://t.me/"):
            return p["url"]
        title = ("Заказ " if o["kind"] == "buy" else "Продажа звёзд ") + o["id"]
        desc = (self.shop.product_title(o["product"], o["item"], int(o["amount"])) if o["kind"] == "buy"
                else f"Передача {int(o['pay_amount'])} ⭐ магазину")
        link = await self.bot.create_invoice_link(o["id"], title, desc, int(o["pay_amount"])) if self.bot else ""
        if link:
            self.db.exec("UPDATE payments SET url=? WHERE id=?", (link, o["payment_id"]))
        return link or ""

    def pay_info(self, o, pay: dict | None = None) -> dict:
        m = o["pay_method"]
        ttl_left = max(0, int(float(o["expires_at"] or 0) - time.time()))
        info: dict[str, Any] = {"method": m, "title": METHOD_TITLES.get(m, m), "ttl_left": ttl_left}
        p = self.db.one("SELECT * FROM payments WHERE id=?", (o["payment_id"],)) if o["payment_id"] else None
        if m == "wallet":
            w = self.shop.providers.get("wallet")
            addr = getattr(w, "address", "")
            comment = f"DPB-{o['id']}"
            info.update(address=addr, comment=comment, asset=o["pay_currency"], amount=float(o["pay_amount"]),
                        exact=o["pay_currency"] == "USDT")
            if w is not None and addr:
                info.update(w.links(o["pay_currency"], float(o["pay_amount"]), comment))
                info["tonconnect"] = {"to": addr, "asset": o["pay_currency"], "comment": comment,
                                      "nano": (int(round(float(o["pay_amount"]) * 1e9))
                                               if o["pay_currency"] == "TON" else 0),
                                      "units": (int(round(float(o["pay_amount"]) * 1e6))
                                                if o["pay_currency"] == "USDT" else 0),
                                      "jetton_master": USDT_TON_MASTER}
        elif m == "stars":
            info.update(stars=int(o["pay_amount"]), invoice=str(p["url"] or "") if p is not None else "")
        elif m == "gift":
            info.update(stars=int(o["pay_amount"]), account=self.cfg.get("payments.gift.account")
                        or self.cfg.get("buyback.gifts.gift_account") or "")
        elif m == "skins":
            info.update(usd=float(o["pay_amount"]), trade_url=self.cfg.get("payments.skins.trade_url") or "",
                        market=self.cfg.get("payments.skins.market") or "")
        elif m in ("card", "crypto"):
            url = str((pay or {}).get("url") or (p["url"] if p is not None else "") or "")
            info.update(url=url if url.startswith("https://") or self.shop.demo else "",
                        amount=f"{float(o['total_rub']):.2f} ₽" if m == "card" else
                        f"{float(o['pay_amount']):g} {o['pay_currency']}")
        if self.shop.demo and o["status"] in ("awaiting_payment", "awaiting_asset"):
            info["demo"] = True
        return info

    def order_view(self, o, pay: dict | None = None, *, full: bool = True) -> dict:
        sh = self.shop
        st = o["status"]
        title = sh.product_title(o["product"], o["item"], int(o["amount"] or 0))
        if o["kind"] == "sell":
            title = "Продажа " + (f"{int(o['amount'])} ⭐" if o["product"] == "stars" else title)
        v: dict[str, Any] = {
            "id": o["id"], "kind": o["kind"], "product": o["product"], "title": title, "status": st,
            "status_title": STATUS_TITLES.get(st, st), "stage": STAGE.get(st, 0), "final": st in FINAL,
            "total_rub": float(o["total_rub"] or 0), "created_at": float(o["created_at"] or 0),
            "recipient": ("" if o["product"] in ("steam_keys",) else o["recipient"]),
            "payout": (f"{float(o['payout_amount']):g} {'⭐' if o['payout_kind'] == 'stars' else o['payout_asset']}"
                       if o["kind"] == "sell" else ""),
            "fail_reason": o["fail_reason"] if st in ("refunded", "need_recipient", "cancelled", "rejected") else "",
        }
        if not full:
            return v
        v["lines"] = [[a, b] for a, b in json.loads(o["breakdown"] or "[]")]
        if st in ("awaiting_payment", "awaiting_asset"):
            v["pay"] = self.pay_info(o, pay)
            if o["kind"] == "sell" and o["product"] == "gift":
                v["pay"] = {"method": "give_gift", "account": self.cfg.get("buyback.gifts.gift_account") or "",
                            "ttl_left": v["pay"]["ttl_left"]}
        if st == "need_recipient":
            v["fix"] = "trade_url" if o["product"] == "steam_keys" else "username"
        if o["product"] == "service" and st == "delivered":
            it = sh.services.catalog.item(sh.services.catalog.split(o["item"])[0]) or {}
            j = self.db.one("SELECT expires_at FROM service_jobs WHERE order_id=? ORDER BY updated_at DESC LIMIT 1",
                            (o["id"],))
            v["delivery"] = plain(delivery_text(it, sh.services.payload(o["id"]),
                                                float(j["expires_at"] or 0) if j else 0))
        if o["kind"] == "buy" and st == "delivered":
            r = self.db.one("SELECT rating, text FROM reviews WHERE order_id=?", (o["id"],))
            v["review"] = {"rating": int(r["rating"]), "text": r["text"] or ""} if r else None
        v["timeline"] = [{"ts": float(e["ts"]), "kind": e["kind"]} for e in self.db.events(o["id"])][-12:]
        return v

    async def check(self, who: dict, oid: str) -> dict:
        """«Я оплатил» и автообновление: проверить именно этот платёж, не чаще раза в 5 секунд."""
        o = self._own(who, oid)
        if o["status"] in ("awaiting_payment", "awaiting_asset") and o["payment_id"] and \
                time.time() - self._checked.get(oid, 0) >= 5:
            self._checked[oid] = time.time()
            try:
                await self.shop._check_payment(o, time.time())      # оплачено → движок сам выдаёт
            except Exception as e:  # noqa: BLE001 — проверка не должна ронять окно
                log.warning("проверка оплаты %s: %s", oid, e)
            o = self.db.order(oid)
        return self.order_view(o)

    async def fix_recipient(self, who: dict, oid: str, raw: str) -> dict:
        o = self._own(who, oid)
        if o["status"] != "need_recipient":
            raise WebAppError("Получателя у этого заказа менять не нужно")
        if o["product"] == "steam_keys":
            url = self._recipient(who, "steam_keys", raw)
            await self.shop.set_recipient(oid, url)
        else:
            await self.shop.set_recipient(oid, self._recipient(who, o["product"], raw))
        if self.db.session(who["uid"])[0] == "fix_recipient":
            self.db.set_session(who["uid"], "")
        return self.order_view(self.db.order(oid))

    async def review(self, who: dict, oid: str, d: dict) -> dict:
        self._own(who, oid)
        try:
            rating = max(1, min(5, int(d.get("rating") or 5)))
        except (TypeError, ValueError):
            rating = 5
        msg = await self.shop.add_review(who["uid"], oid, rating, str(d.get("text") or "")[:1000])
        return {"message": plain(msg), "order": self.order_view(self.db.order(oid))}

    # --- кабинет
    def me(self, who: dict, *, short: bool = False) -> dict:
        u = self.db.user(who["uid"])
        t = E.tier_for(self.cfg, self.db, u)
        out: dict[str, Any] = {
            "id": u["id"], "name": u["first_name"] or "", "username": u["username"] or "",
            "balance_rub": round(float(u["balance_rub"] or 0), 2), "bonus_rub": round(float(u["bonus_rub"] or 0), 2),
            "stars": int(u["stars_credit"] or 0), "tier": t.title, "trade_url": bool(u["trade_url"]),
            "orders": int(u["orders_count"] or 0),
        }
        if short:
            return out
        unit = {"rub": "₽", "bonus": "₽ бонус", "stars": "⭐", "usdt": "USDT"}
        out["ledger"] = [{"ts": float(r["ts"]), "delta": float(r["delta"]), "unit": unit.get(r["account"], ""),
                          "note": r["note"] or r["kind"]}
                         for r in self.db.q("SELECT * FROM ledger WHERE user_id=? ORDER BY id DESC LIMIT 20",
                                            (u["id"],))]
        tiers = sorted(self.cfg.get("loyalty.tiers") or [], key=lambda x: float(x.get("min_rub") or 0))
        out["level"] = {"title": t.title, "turnover": round(t.turnover), "next_title": t.next_title or "",
                        "next_left": round(max(0.0, t.next_rub - t.turnover)) if t.next_title else 0,
                        "window_days": int(self.cfg.get("loyalty.window_days") or 30),
                        "tiers": [{"id": x["id"], "title": x.get("title"), "min_rub": float(x.get("min_rub") or 0),
                                   "discount_pct": x.get("discount_pct", 0),
                                   "buyback_bonus_pct": x.get("buyback_bonus_pct", 0), "current": x["id"] == t.id}
                                  for x in tiers]}
        bot = self.bot.bot_username if self.bot is not None else "your_shop_bot"
        c = self.cfg
        out["referral"] = {
            "link": f"https://t.me/{bot}?start=ref_{u['ref_code']}",
            "app_link": f"https://t.me/{bot}?startapp=ref_{u['ref_code']}",
            "reward_pct": c.get("referral.reward_pct"), "friend_pct": c.get("referral.friend_discount_pct"),
            "friend_max_rub": c.get("referral.friend_discount_max_rub"),
            "friends": int(self.db.scalar("SELECT COUNT(*) FROM users WHERE referred_by=?", (u["id"],), 0)),
            "earned": round(float(self.db.scalar("SELECT SUM(delta) FROM ledger WHERE user_id=? AND "
                                                 "kind='ref_reward'", (u["id"],), 0) or 0), 2)}
        rv = E.review_stats(self.db)
        out["rating"] = {"avg": rv["avg"], "count": rv["count"]}
        return out

    def orders(self, who: dict) -> list[dict]:
        rows = self.db.q("SELECT * FROM orders WHERE user_id=? ORDER BY created_at DESC LIMIT 50", (who["uid"],))
        return [self.order_view(o, full=False) for o in rows]

    def fees(self) -> list[str]:
        if self.bot is None:
            return []
        text = self.bot.fees_text(self.shop.rates.snapshot())
        return [plain(x) for x in text.split("\n")[1:] if x.strip()]

    # --- выкуп
    def sell_catalog(self, who: dict) -> dict:
        rt, c, sh = self.shop.rtba, self.cfg, self.shop
        out: dict[str, Any] = {"fee_pct": c.get("buyback.fee_pct")}
        if rt.is_open("sell.stars"):
            out["stars"] = {"min": int(c.get("buyback.stars.min") or 100), "max": int(c.get("buyback.stars.max") or 50000)}
        if rt.is_open("sell.gift"):
            gifts = []
            for g in sh.gifts():
                pays = {}
                if rt.is_open("payout.stars") and c.get("buyback.gifts.pay_stars"):
                    pays["stars"] = f"{int(sh.quote_sell('gift', 0, 'stars', g['id']).net)} ⭐"
                if rt.is_open("payout.crypto") and c.get("buyback.gifts.pay_crypto"):
                    pays["usdt"] = f"{sh.quote_sell('gift', 0, 'usdt', g['id']).net:.2f} USDT"
                if pays:
                    gifts.append({"id": g["id"], "emoji": g.get("emoji"), "title": g.get("title"),
                                  "convert": g.get("convert"), "payouts": pays})
            if gifts:
                out["gifts"] = gifts
        return out

    def sell_quote(self, who: dict, d: dict) -> dict:
        n = self._sell_amount(d)
        q = self.shop.quote_sell("stars", n, "usdt", user=who["user"])
        return {"amount": n, "net": q.net, "asset": q.asset, "lines": [[a, b] for a, b in q.lines]}

    def _sell_amount(self, d: dict) -> int:
        lo, hi = int(self.cfg.get("buyback.stars.min") or 100), int(self.cfg.get("buyback.stars.max") or 50000)
        try:
            n = int(d.get("amount") or 0)
        except (TypeError, ValueError):
            n = 0
        if not lo <= n <= hi:
            raise WebAppError(f"Можно продать от {lo} до {hi} ⭐")
        return n

    async def sell(self, who: dict, d: dict) -> dict:
        product = str(d.get("product") or "")
        try:
            if product == "stars":
                o, _pay = await self.shop.create_sell(who["uid"], "stars", self._sell_amount(d), "usdt")
                await self._invoice_link(o)
            elif product == "gift":
                gid = str(d.get("gift") or "")
                payout = "stars" if d.get("payout") == "stars" else "usdt"
                if self.shop.gift(gid) is None:
                    raise WebAppError("Нет такого подарка")
                o, _info = await self.shop.create_sell(who["uid"], "gift", 0, payout, gid)
                g = self.shop.gift(gid) or {}
                await self.shop.notify("INFO", "gift_incoming", f"Выкуп #{o['id']}: ждём {g.get('emoji', '')} "
                                       f"{g.get('title', gid)} от {who['uid']}",
                                       [("✔ Подарок пришёл", f"adm:gift:{o['id']}")])
            else:
                raise WebAppError("Что продаём?")
        except ValueError as e:
            raise WebAppError(str(e)) from e
        return self.order_view(self.db.order(o["id"]))

    async def withdraw(self, who: dict) -> dict:
        return {"message": plain(await self.shop.withdraw_stars(who["uid"])), "me": self.me(who, short=True)}

    async def support(self, who: dict, d: dict) -> dict:
        text = str(d.get("text") or "").strip()[:1500]
        if len(text) < 3:
            raise WebAppError("Опишите вопрос чуть подробнее")
        oid = str(d.get("order") or "")[:20]
        if oid:
            self._own(who, oid)
        u = who["tg"]
        who_txt = f"@{u.get('username')}" if u.get("username") else u.get("first_name") or ""
        from html import escape
        await self.shop.notify("WARNING", "support", f"💬 Вопрос из мини-приложения от {escape(who_txt)} "
                               f"(id {who['uid']}){' по заказу #' + oid if oid else ''}:\n{escape(text)}")
        self.db.audit(f"tg:{who['uid']}", "support", oid, text[:200])
        return {"message": "Отправили. Ответим в чате с ботом — обычно в течение 15 минут."}

    async def demo_pay(self, who: dict, oid: str) -> dict:
        o = self._own(who, oid)
        if not self.shop.demo:
            raise WebAppError("Только в демо", 403)
        if o["pay_method"] in ("gift", "skins"):
            await self.shop.confirm_asset(oid, who="demo")
        elif o["kind"] == "sell" and o["product"] == "gift":
            await self.shop.confirm_gift_received(oid, who="demo")
        else:
            prov = next((p for p in self.shop.providers.values()
                         if o["payment_id"] in getattr(p, "payments", {})), None)
            if prov is not None:
                prov.pay(o["payment_id"])
            elif o["pay_method"] == "stars":
                sp = self.shop.providers.get("stars")
                if hasattr(sp, "paid"):
                    sp.paid[o["payment_id"]] = "demo"
                await self.shop.on_paid(oid)
            await self.shop.poll_payments()
        for _ in range(3):
            await self.shop.poll_deliveries()
        return self.order_view(self.db.order(oid))

    async def jetton_wallet(self, who: dict, owner: str) -> dict:
        """Адрес жетон-кошелька USDT покупателя: перевод USDT через TON Connect уходит на него."""
        owner = str(owner or "").strip()
        if not re.fullmatch(r"-?\d:[0-9a-fA-F]{64}|[A-Za-z0-9_\-+/]{48}", owner):
            raise WebAppError("Неверный адрес кошелька")
        w = self.shop.providers.get("wallet")
        if w is None or not hasattr(w, "_get"):
            raise WebAppError("Оплата на кошелёк недоступна")
        try:
            d = await w._get("jetton/wallets", {"owner_address": owner, "jetton_address": USDT_TON_MASTER,
                                                "limit": 1})
        except Exception as e:  # noqa: BLE001
            raise WebAppError(f"Сеть TON не ответила: {e}") from e
        rows = d.get("jetton_wallets") or []
        if not rows:
            if self.shop.demo:
                return {"address": "0:" + "cd" * 32, "balance": 10 ** 9}
            raise WebAppError("В этом кошельке нет USDT")
        return {"address": rows[0].get("address"), "balance": int(rows[0].get("balance") or 0)}

    def manifest(self, request) -> dict:
        """tonconnect-manifest.json: кошелёк показывает название и иконку магазина при подтверждении."""
        host = request.headers.get("X-Forwarded-Host") or request.host
        local = host.split(":")[0] in ("127.0.0.1", "localhost")
        base = f"{'http' if local else 'https'}://{host}"
        return {"url": base, "name": str(self.cfg.get("general.shop_name") or "Shop"),
                "iconUrl": f"{base}/api/app/icon.png"}

    # ------------------------------------------------------------------ маршруты
    def routes(self) -> list:
        def h(fn, *, body: bool = False, oid: bool = False, query: str = ""):
            async def handler(request):
                try:
                    who = self.auth(request)
                    args: list = [who]
                    if oid:
                        args.append(request.match_info["oid"])
                    if query:
                        args.append(request.query.get(query, ""))
                    if body:
                        try:
                            d = await request.json()
                        except (ValueError, UnicodeDecodeError):
                            d = None
                        if not isinstance(d, dict):
                            raise WebAppError("Ожидается JSON")
                        args.append(d)
                    res = fn(*args)
                    if hasattr(res, "__await__"):
                        res = await res
                    return web.json_response({"ok": True, "data": res}, headers=CORS)
                except WebAppError as e:
                    return web.json_response({"ok": False, "error": str(e)}, status=e.status, headers=CORS)
                except Exception:  # noqa: BLE001
                    log.exception("мини-приложение: %s", request.path)
                    return web.json_response({"ok": False, "error": "Что-то пошло не так, попробуйте ещё раз"},
                                             status=500, headers=CORS)
            return handler

        async def preflight(request):
            return web.Response(status=204, headers=CORS)

        async def manifest(request):
            return web.json_response(self.manifest(request), headers={**CORS, "Cache-Control": "max-age=3600"})

        async def icon(request):
            return web.FileResponse(PAGE_DIR / "icon.png", headers={**CORS, "Cache-Control": "max-age=86400"})

        P = "/api/app"
        return [
            web.options(P + "/{tail:.*}", preflight),
            web.get(P + "/tonconnect-manifest.json", manifest),
            web.get(P + "/icon.png", icon),
            web.get(P + "/boot", h(self.boot)),
            web.get(P + "/jetton_wallet", h(self.jetton_wallet, query="owner")),
            web.get(P + "/me", h(self.me)),
            web.get(P + "/orders", h(self.orders)),
            web.get(P + "/fees", h(lambda who: self.fees())),
            web.get(P + "/catalog", h(lambda who: self.catalog())),
            web.post(P + "/quote", h(self.quote, body=True)),
            web.post(P + "/order", h(self.create, body=True)),
            web.get(P + "/order/{oid}", h(lambda who, oid: self.order_view(self._own(who, oid)), oid=True)),
            web.post(P + "/order/{oid}/check", h(self.check, oid=True)),
            web.post(P + "/order/{oid}/recipient", h(lambda who, oid, d: self.fix_recipient(who, oid,
                                                                                           d.get("recipient")),
                                                     oid=True, body=True)),
            web.post(P + "/order/{oid}/review", h(self.review, oid=True, body=True)),
            web.post(P + "/order/{oid}/demo_pay", h(self.demo_pay, oid=True)),
            web.get(P + "/sell", h(self.sell_catalog)),
            web.post(P + "/sell/quote", h(self.sell_quote, body=True)),
            web.post(P + "/sell", h(self.sell, body=True)),
            web.post(P + "/withdraw", h(self.withdraw)),
            web.post(P + "/support", h(self.support, body=True)),
        ]


# Страница может лежать на GitHub Pages, а API — на туннеле: вход по подписи в заголовке, без cookie,
# поэтому разрешаем любой источник.
CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Content-Type, X-Telegram-Init-Data, "
        "X-Demo-User", "Access-Control-Allow-Methods": "GET, POST, OPTIONS", "Access-Control-Max-Age": "600"}


def is_public(path: str) -> bool:
    """Пути, которые панель пропускает без токена владельца (у API своя проверка подписи Telegram)."""
    return path.startswith("/api/app/")
