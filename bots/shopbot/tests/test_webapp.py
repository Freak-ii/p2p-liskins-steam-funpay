"""Мини-приложение: проверка подписи Telegram и весь путь покупки через API окна (без чата)."""
import asyncio
import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from shopbot.__main__ import App
from shopbot.miniapp import MiniApp, page_query, static_app
from shopbot.web.server import make_app
from shopbot.webapp import WebAppAPI, init_data_hash, sign_init_data, verify_init_data

TOKEN = "123456:TEST-token-for-webapp"
ALICE = {"id": 5551, "first_name": "Alice", "username": "alice_tg", "language_code": "ru"}
BOB = {"id": 5552, "first_name": "Bob", "username": "bob_tg"}


# ---------------------------------------------------------------------- подпись
def test_init_data_signature():
    raw = sign_init_data(ALICE, TOKEN, start_param="ref_abc")
    info = verify_init_data(raw, TOKEN)
    assert info["user"]["id"] == 5551 and info["start_param"] == "ref_abc"
    assert verify_init_data(raw, "999:other-token") is None                     # чужой бот
    assert verify_init_data(raw.replace("alice_tg", "mallory"), TOKEN) is None  # подменили пользователя
    assert verify_init_data(raw + "&x=1", TOKEN) is None                        # добавили поле
    old = sign_init_data(ALICE, TOKEN, auth_date=int(time.time()) - 2 * 86400)
    assert verify_init_data(old, TOKEN) is None                                 # устарела
    assert verify_init_data("", TOKEN) is None and verify_init_data("hash=zz", TOKEN) is None
    assert verify_init_data(sign_init_data(ALICE, TOKEN), "") is None           # токен бота не задан


def test_init_data_matches_telegram_algorithm():
    """Новое поле signature (Bot API 8.0) участвует в подписи наравне с остальными, порядок — по алфавиту."""
    fields = {"auth_date": str(int(time.time())), "query_id": "AAH", "signature": "sig",
              "user": json.dumps(ALICE, separators=(",", ":"))}
    import hashlib
    import hmac
    from urllib.parse import urlencode
    dcs = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    want = hmac.new(key, dcs.encode(), hashlib.sha256).hexdigest()
    assert init_data_hash(fields, TOKEN) == want
    assert verify_init_data(urlencode({**fields, "hash": want}), TOKEN)["user"]["username"] == "alice_tg"


# ---------------------------------------------------------------------- весь путь в окне
def _app(tmp_path):
    app = App(tmp_path, demo=True)
    app.cfg.save({"telegram": {"bot_token": TOKEN, "bot_username": "DPBFastchange_bot"},
                  "dashboard": {"token": "admin-token-12345"}})
    return app


def run(tmp_path, scenario):
    app = _app(tmp_path)

    async def go():
        await app.start()
        c = TestClient(TestServer(make_app(app)))
        await c.start_server()
        try:
            await scenario(app, c)
        finally:
            await c.close()
            await app.shop.stop()
    asyncio.run(go())


def H(user, **extra):
    return {"X-Telegram-Init-Data": sign_init_data(user, TOKEN, **extra)}


async def J(resp, ok=True):
    d = await resp.json()
    assert d["ok"] is ok, d
    return d["data"] if ok else d["error"]


def test_purchase_inside_miniapp(tmp_path):
    async def scenario(app, c):
        # без подписи — 401 (и токен панели не нужен: у окна свой вход)
        r = await c.get("/api/app/boot")
        assert r.status == 401
        r = await c.get("/api/app/boot", headers={"X-Telegram-Init-Data": "user=%7B%7D&hash=00"})
        assert r.status == 401
        boot = await J(await c.get("/api/app/boot", headers=H(ALICE)))
        assert boot["shop"]["bot"] == "DPBFastchange_bot" and boot["me"]["username"] == "alice_tg"
        assert set(boot["catalog"]) >= {"stars", "gift"}
        assert "premium" not in boot["catalog"]                      # демо: RTBA закрыл Premium — плитки нет
        assert app.db.user(5551)["username"] == "alice_tg"           # клиент записан в CRM без /start

        # расчёт: способы оплаты, кошелёк TON и звёзды помечены «в окне»
        q = await J(await c.post("/api/app/quote", json={"product": "stars", "amount": 250}, headers=H(ALICE)))
        methods = {o["method"] for o in q["options"]}
        assert "wallet" in methods and "stars" not in methods        # звёзды за звёзды не продаём
        assert all(o["inside"] for o in q["options"] if o["method"] == "wallet")
        assert (await J(await c.post("/api/app/quote", json={"product": "stars", "amount": 5}, headers=H(ALICE)),
                        ok=False)).startswith("Можно от")

        # заказ: «Себе» берёт @username из подписанных данных Telegram
        o = await J(await c.post("/api/app/order", json={"product": "stars", "amount": 250, "recipient": "me",
                                                         "method": "wallet", "asset": "USDT"}, headers=H(ALICE)))
        assert o["status"] == "awaiting_payment" and o["recipient"] == "alice_tg"
        pay = o["pay"]
        assert pay["method"] == "wallet" and pay["comment"] == f"DPB-{o['id']}" and pay["exact"]
        assert pay["tonconnect"]["units"] == round(pay["amount"] * 1e6) and pay["url"].startswith("https://")
        assert ["created_in_miniapp"] == [e["kind"] for e in o["timeline"] if e["kind"] == "created_in_miniapp"]

        # чужой заказ не видно
        assert (await c.get(f"/api/app/order/{o['id']}", headers=H(BOB))).status == 404
        # «оплата» в демо → статус меняется без чата
        st = await J(await c.post(f"/api/app/order/{o['id']}/demo_pay", json={}, headers=H(ALICE)))
        assert st["status"] == "delivered" and st["stage"] == 3 and st["final"]
        # чат получил только уведомления (с кнопкой «Открыть заказ», если адрес окна известен)
        texts = [m["text"] for m in app.bot.outbox if m["chat"] == 5551]
        assert any("Оплата заказа" in t for t in texts) and any("выполнен" in t for t in texts)

        # отзыв из окна
        rv = await J(await c.post(f"/api/app/order/{o['id']}/review", json={"rating": 5, "text": "быстро"},
                                  headers=H(ALICE)))
        assert rv["order"]["review"]["rating"] == 5
        lst = await J(await c.get("/api/app/orders", headers=H(ALICE)))
        assert lst[0]["id"] == o["id"] and lst[0]["status_title"] == "выполнен"

        # подарок и Premium — получатель обязателен и проверяется
        err = await J(await c.post("/api/app/order", json={"product": "gift", "item": "bear", "recipient": "!",
                                                           "method": "wallet"}, headers=H(ALICE)), ok=False)
        assert "username" in err
        g = await J(await c.post("/api/app/order", json={"product": "gift", "item": "bear", "recipient": "@bob_tg",
                                                         "method": "crypto", "asset": "USDT"}, headers=H(ALICE)))
        assert g["recipient"] == "bob_tg" and g["pay"]["method"] == "crypto"

        # звёздами: счёт открывается в окне (в демо ссылку не даёт Telegram — оплачиваем демо-кнопкой)
        err = await J(await c.post("/api/app/order", json={"product": "premium", "item": "3", "recipient": "@bob_tg",
                                                           "method": "stars"}, headers=H(ALICE)), ok=False)
        assert "недоступен" in err
        pm = await J(await c.post("/api/app/order", json={"product": "gift", "item": "cake", "recipient": "@bob_tg",
                                                          "method": "stars"}, headers=H(ALICE)))
        assert pm["pay"]["method"] == "stars" and pm["pay"]["stars"] > 0
        assert (await J(await c.post(f"/api/app/order/{pm['id']}/demo_pay", json={}, headers=H(ALICE))))[
            "status"] in ("delivered", "delivering", "manual")

        # кабинет: баланс, уровень, рефералка, история
        me = await J(await c.get("/api/app/me", headers=H(ALICE)))
        assert me["referral"]["app_link"].startswith("https://t.me/DPBFastchange_bot?startapp=ref_")
        assert me["level"]["tiers"] and "ledger" in me
        assert (await J(await c.get("/api/app/fees", headers=H(ALICE))))
        # поддержка — админам, без HTML-инъекций
        sup = await J(await c.post("/api/app/support", json={"text": "<b>где заказ?</b>", "order": o["id"]},
                                   headers=H(ALICE)))
        assert "Ответим" in sup["message"]
        alert = app.db.one("SELECT text FROM alerts WHERE code='support' ORDER BY id DESC LIMIT 1")["text"]
        assert "&lt;b&gt;" in alert and o["id"] in alert
    run(tmp_path, scenario)


def test_referral_via_startapp_and_sell(tmp_path):
    async def scenario(app, c):
        await J(await c.get("/api/app/boot", headers=H(ALICE)))
        code = app.db.user(5551)["ref_code"]
        await J(await c.get("/api/app/boot", headers=H(BOB, start_param=f"ref_{code}")))
        assert app.db.user(5552)["referred_by"] == 5551
        # сам себя пригласить нельзя
        await J(await c.get("/api/app/boot", headers=H({"id": 5553, "first_name": "C"}, start_param="ref_nope")))
        assert app.db.user(5553)["referred_by"] is None

        sc = await J(await c.get("/api/app/sell", headers=H(BOB)))
        assert "stars" in sc
        q = await J(await c.post("/api/app/sell/quote", json={"amount": 1000}, headers=H(BOB)))
        assert q["net"] > 0
        s = await J(await c.post("/api/app/sell", json={"product": "stars", "amount": 1000}, headers=H(BOB)))
        assert s["kind"] == "sell" and s["pay"]["method"] == "stars"
        if sc.get("gifts"):
            g = await J(await c.post("/api/app/sell", json={"product": "gift", "gift": sc["gifts"][0]["id"],
                                                            "payout": "usdt"}, headers=H(BOB)))
            assert g["pay"]["method"] == "give_gift"
    run(tmp_path, scenario)


def test_fix_recipient_and_service_consent(tmp_path):
    async def scenario(app, c):
        await J(await c.get("/api/app/boot", headers=H(ALICE)))
        o = await J(await c.post("/api/app/order", json={"product": "stars", "amount": 100, "recipient": "@ghost_user",
                                                         "method": "wallet", "asset": "TON"}, headers=H(ALICE)))
        assert o["pay"]["tonconnect"]["nano"] > 0
        app.db.update_order(o["id"], status="need_recipient", fail_reason="not_found")
        v = await J(await c.get(f"/api/app/order/{o['id']}", headers=H(ALICE)))
        assert v["fix"] == "username"
        v = await J(await c.post(f"/api/app/order/{o['id']}/recipient", json={"recipient": "@real_user"},
                                 headers=H(ALICE)))
        assert app.db.order(o["id"])["recipient"] == "real_user"

        cat = (await J(await c.get("/api/app/boot", headers=H(ALICE))))["catalog"]
        svc = next((i for i in cat.get("service", {}).get("items", []) if i["kind"] == "code"), None)
        if svc is None:
            pytest.skip("в демо нет сервиса с кодом")
        body = {"product": "service", "item": f"{svc['id']}:{svc['variants'][0]['id']}", "method": "wallet"}
        err = await J(await c.post("/api/app/order", json=body, headers=H(ALICE)), ok=False)
        assert "подтвердите" in err                      # без «Понятно» не продаём
        body["consent"] = {"accepted": True, "hash": svc["notice_hash"]}
        so = await J(await c.post("/api/app/order", json=body, headers=H(ALICE)))
        ev = app.db.one("SELECT data FROM order_events WHERE order_id=? AND kind='terms_accepted'", (so["id"],))
        assert json.loads(ev["data"])["shown"] is True
    run(tmp_path, scenario)


def test_public_server_only_page_and_api(tmp_path):
    """Сервер туннеля отдаёт витрину, ton.js и API окна, а панель владельца через него не видна."""
    app = _app(tmp_path)

    async def go():
        await app.start()
        c = TestClient(TestServer(static_app(app.miniapp._api_routes())))
        await c.start_server()
        try:
            assert (await c.get("/")).status == 200 and (await c.get("/ton.js")).status == 200
            assert (await c.get("/settings")).status == 404 and (await c.get("/api/status")).status == 404
            r = await c.options("/api/app/boot")
            assert r.status == 204 and r.headers["Access-Control-Allow-Origin"] == "*"
            m = await (await c.get("/api/app/tonconnect-manifest.json")).json()
            assert m["iconUrl"].endswith("/api/app/icon.png") and m["name"]
            assert (await c.get("/api/app/icon.png")).status == 200
            assert (await c.get("/api/app/boot", headers=H(ALICE))).status == 200
            jw = await J(await c.get("/api/app/jetton_wallet?owner=0:" + "ab" * 32, headers=H(ALICE)))
            assert jw["address"].startswith("0:")
            assert (await c.get("/api/app/jetton_wallet?owner=bad", headers=H(ALICE))).status == 400
        finally:
            await c.close()
            await app.shop.stop()
    asyncio.run(go())


def test_menu_url_points_page_to_api(tmp_path):
    app = _app(tmp_path)
    app.cfg.save({"miniapp": {"url": "https://freak-ii.github.io/dpb-fastchange-app/"}})
    ma = MiniApp(app.shop, app.bot)

    async def go():
        await ma._apply("https://abc-def.trycloudflare.com", "tunnel")
        assert ma.url.startswith("https://freak-ii.github.io/dpb-fastchange-app/?")
        assert "api=https%3A%2F%2Fabc-def.trycloudflare.com" in ma.url and ma.status()["inside"]
        app.cfg.save({"miniapp": {"url": ""}})
        await ma._apply("https://xyz.trycloudflare.com", "tunnel")
        assert ma.url.startswith("https://xyz.trycloudflare.com/?") and "api=" not in ma.url   # та же страница
        app.cfg.save({"miniapp": {"api_url": "https://shop.example.com"}})
        ma2 = MiniApp(app.shop, app.bot)
        app.shop.demo = False
        try:
            await ma2.start()
        finally:
            app.shop.demo = True
        assert ma2.url.startswith("https://shop.example.com/app/?") and ma2.mode == "api"
        # кнопка «Открыть магазин» в меню чата ведёт в окно
        app.shop.miniapp = ma2
        await app.bot.menu(777)
        btn = app.bot.outbox[-1]["buttons"]["inline_keyboard"][0][0]
        assert btn["web_app"]["url"].startswith("https://shop.example.com/app/")
    asyncio.run(go())
    assert page_query(app.cfg, "b", api="https://x.y/") .startswith("bot=b&api=https%3A%2F%2Fx.y")


def test_panel_serves_page_and_scripts(tmp_path):
    async def scenario(app, c):
        r = await c.get("/app", allow_redirects=False)
        assert r.status == 302 and r.headers["Location"] == "/app/"
        page = await (await c.get("/app/")).text()
        assert "api(\"boot\")" in page and "openInvoice" in page and "X-Telegram-Init-Data" in page
        assert (await c.get("/app/ton.js")).status == 200
    run(tmp_path, scenario)


# ---------------------------------------------------------------------- ячейки TON (ton.js)
TON_JS = Path(__file__).resolve().parents[1] / "shopbot" / "web" / "miniapp" / "ton.js"
# эталон проверен pytoniq-core: перевод TON и TEP-74 transfer USDT с комментарием
WANT_TON_PAYLOAD = "te6ccgEBAQEAFwAAKgAAAABEUEItQjI2MTIwMTlBQkNERQ=="


@pytest.mark.skipif(shutil.which("node") is None, reason="нет node")
def test_ton_js_payloads():
    shop = "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"
    js = f"""
    const t = require({json.dumps(str(TON_JS))});
    const a = t.tonMessage({json.dumps(shop)}, 1500000000, "DPB-B2612019ABCDE");
    const u = t.usdtMessage({{to: {json.dumps(shop)}, from: "0:" + "ab".repeat(32), jettonWallet: "0:" + "cd".repeat(32),
                              units: 12340000, comment: "DPB-B2612019ABCDE", queryId: 7}});
    console.log(JSON.stringify({{a, u, fr: t.friendly(t.parseAddress("0:" + "ab".repeat(32)), false)}}));
    """
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
    assert out["a"] == {"address": shop, "amount": "1500000000", "payload": WANT_TON_PAYLOAD}
    assert out["u"]["address"] == "EQDNzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3NzTKG" and out["u"]["amount"] == "50000000"
    assert out["fr"] == "UQCrq6urq6urq6urq6urq6urq6urq6urq6urq6urq6urq5jh"
    try:
        from pytoniq_core import Cell
    except ImportError:
        return
    s = Cell.one_from_boc(out["u"]["payload"]).begin_parse()
    assert s.load_uint(32) == 0x0F8A7EA5 and s.load_uint(64) == 7 and s.load_coins() == 12340000
    assert s.load_address().to_str() == shop
