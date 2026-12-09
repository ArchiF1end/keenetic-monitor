#!/usr/bin/env python3
"""
Монитор цен Keenetic/Netcraze Hopper для GitHub Actions.
Headless-режим, секреты из env, сводка в Telegram на каждом запуске.
"""

import json
import os
import asyncio
import logging
import hashlib
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import Optional

from playwright.async_api import async_playwright, Page

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("monitor")

MSK = timezone(timedelta(hours=3))


@dataclass
class PriceOffer:
    store: str
    product_name: str
    price: float
    url: str = ""
    checked_at: str = field(default_factory=lambda: datetime.now(MSK).isoformat())

    @property
    def key(self) -> str:
        return hashlib.md5(f"{self.store}|{self.product_name}|{self.url}".encode()).hexdigest()


class TelegramNotifier:
    def __init__(self, bot_token: str, chat_id: str):
        self.send_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        self.chat_id = chat_id

    async def send(self, message: str) -> bool:
        try:
            import aiohttp
            async with aiohttp.ClientSession() as s:
                async with s.post(self.send_url, json={
                    "chat_id": self.chat_id, "text": message, "parse_mode": "HTML"
                }, timeout=10) as r:
                    if r.status == 200:
                        log.info("✓ Telegram отправлено")
                        return True
                    log.error(f"✗ Telegram {r.status}: {await r.text()}")
                    return False
        except Exception as e:
            log.error(f"✗ Telegram ошибка: {e}")
            return False


def is_hopper(name: str) -> bool:
    low = name.lower()
    return "hopper" in low and ("3811" in low or "3812" in low)


# ---------------------------------------------------------------------------
# Парсеры (headless-совместимые)
# ---------------------------------------------------------------------------
async def parse_dns(page: Page, query: str) -> list[PriceOffer]:
    offers = []
    try:
        await page.goto(f"https://www.dns-shop.ru/search/?q={query}&category=17a8aa1c16404e77",
                        wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(4000)
        content = await page.content()
        if "403" in content and "Forbidden" in content:
            log.warning("DNS: 403 (антибот по IP)"); return offers
        items = await page.evaluate("""() => {
            const out = [];
            document.querySelectorAll('a[href*="/product/"]').forEach(a => {
                const name = a.textContent.trim();
                if (name.length < 10) return;
                let el = a, price = null;
                for (let i = 0; i < 8 && el; i++) {
                    const t = el.innerText || "";
                    const m = t.match(/([\\d\\s]+)\\s*[₽р]/);
                    if (m) {
                        const v = parseFloat(m[1].replace(/\\s/g, ""));
                        if (v > 1000 && v < 60000) { price = v; break; }
                    }
                    el = el.parentElement;
                }
                if (price) out.push({ name, price, url: a.getAttribute("href") || "" });
            });
            return out;
        }""")
        for it in items:
            if is_hopper(it["name"]):
                url = it["url"] if it["url"].startswith("http") else "https://www.dns-shop.ru" + it["url"]
                offers.append(PriceOffer(store="DNS", product_name=it["name"], price=it["price"], url=url))
        log.info("DNS: %d карточек по '%s'", len(offers), query)
    except Exception as e:
        log.error("DNS ошибка: %s", e)
    return offers


async def parse_citilink(page: Page, query: str) -> list[PriceOffer]:
    offers = []
    try:
        await page.goto(f"https://www.citilink.ru/search/?text={query}",
                        wait_until="domcontentloaded", timeout=45000)
        try:
            await page.wait_for_selector('span[data-meta-price]', timeout=15000)
        except Exception:
            log.warning("Ситилинк: не дождался span[data-meta-price] (возможно антибот по IP)"); return offers
        await page.wait_for_timeout(3000)
        items = await page.evaluate("""() => {
            const out = [], seen = new Set();
            document.querySelectorAll('[data-meta-product-id]').forEach(card => {
                const productId = card.getAttribute('data-meta-product-id');
                if (!productId || seen.has(productId)) return;
                seen.add(productId);
                const priceSpan = card.querySelector('span[data-meta-price]');
                if (!priceSpan) return;
                const price = parseFloat(priceSpan.getAttribute('data-meta-price'));
                if (!price || price < 1000 || price > 60000) return;
                const link = card.querySelector('a[href*="/product/"]');
                if (!link) return;
                const href = link.getAttribute('href') || '';
                const name = link.getAttribute('title') || link.textContent.trim();
                if (name.length < 5) return;
                out.push({ name, price, url: href });
            });
            return out;
        }""")
        for it in items:
            if is_hopper(it["name"]):
                url = it["url"] if it["url"].startswith("http") else "https://www.citilink.ru" + it["url"]
                offers.append(PriceOffer(store="Ситилинк", product_name=it["name"], price=it["price"], url=url))
        log.info("Ситилинк: %d карточек по '%s'", len(offers), query)
    except Exception as e:
        log.error("Ситилинк ошибка: %s", e)
    return offers


async def parse_wildberries(page: Page, query: str) -> list[PriceOffer]:
    offers = []
    try:
        await page.goto(f"https://www.wildberries.ru/catalog/0/search.aspx?search={query}",
                        wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(4000)
        items = await page.evaluate("""() => {
            const out = [], seen = new Set();
            document.querySelectorAll('img[src*="basket-"], img[src*="wbbasket"], img[src*="geobasket"]').forEach(img => {
                const src = img.getAttribute('src') || '';
                const idMatch = src.match(/\\/part(\\d+)\\//);
                if (!idMatch) return;
                const id = idMatch[1];
                if (seen.has(id)) return;
                seen.add(id);
                let card = img.parentElement;
                for (let i = 0; i < 8 && card; i++) {
                    if (card.innerText && card.innerText.length > 50) break;
                    card = card.parentElement;
                }
                if (!card) return;
                const text = card.innerText || '';
                const priceMatch = text.match(/([\\d][\\d\\s]*)\\s*[₽р]/);
                if (!priceMatch) return;
                const price = parseFloat(priceMatch[1].replace(/\\s/g, ''));
                if (price < 1000 || price > 60000) return;
                let name = '';
                const link = card.querySelector('a');
                if (link) name = link.textContent.trim();
                if (name.length < 5) {
                    const afterPrice = text.substring(text.indexOf(priceMatch[0]) + priceMatch[0].length);
                    const nameMatch = afterPrice.match(/\\n\\s*([^\\n]{10,})/);
                    if (nameMatch) name = nameMatch[1].trim();
                }
                out.push({ name, price, url: `https://www.wildberries.ru/catalog/${id}/detail.aspx` });
            });
            return out;
        }""")
        for it in items:
            if is_hopper(it["name"]):
                offers.append(PriceOffer(store="Wildberries", product_name=it["name"], price=it["price"], url=it["url"]))
        log.info("WB: %d карточек по '%s'", len(offers), query)
    except Exception as e:
        log.error("WB ошибка: %s", e)
    return offers


async def parse_ozon(page: Page, query: str) -> list[PriceOffer]:
    offers = []
    try:
        await page.goto(f"https://www.ozon.ru/search/?text={query}&from_global=true",
                        wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(3000)
        content = await page.content()
        if "нет соединения" in content or "fab_chlg" in content:
            log.warning("Ozon: антибот (fab_chlg)"); return offers
        items = await page.evaluate("""() => {
            const out = [];
            document.querySelectorAll('a[href*="/product/"]').forEach(a => {
                const name = a.textContent.trim();
                if (name.length < 10) return;
                let el = a, price = null;
                for (let i = 0; i < 8 && el; i++) {
                    const t = el.innerText || "";
                    const m = t.match(/([\\d\\s]+)\\s*[₽р]/);
                    if (m) {
                        const v = parseFloat(m[1].replace(/\\s/g, ""));
                        if (v > 1000 && v < 60000) { price = v; break; }
                    }
                    el = el.parentElement;
                }
                if (price) out.push({ name, price, url: a.getAttribute("href") || "" });
            });
            return out;
        }""")
        for it in items:
            if is_hopper(it["name"]):
                url = it["url"] if it["url"].startswith("http") else "https://www.ozon.ru" + it["url"]
                offers.append(PriceOffer(store="Ozon", product_name=it["name"], price=it["price"], url=url))
        log.info("Ozon: %d карточек по '%s'", len(offers), query)
    except Exception as e:
        log.error("Ozon ошибка: %s", e)
    return offers


async def parse_yandex_market(page: Page, query: str) -> list[PriceOffer]:
    offers = []
    try:
        await page.goto(f"https://market.yandex.ru/search?text={query}",
                        wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(3000)
        items = await page.evaluate("""() => {
            const html = document.documentElement.innerHTML;
            const idx = html.indexOf('@marketfront/SearchSchemaOrg');
            if (idx === -1) return [];
            const itemsIdx = html.indexOf('"items":[', idx);
            if (itemsIdx === -1) return [];
            const arrayStart = itemsIdx + '"items":'.length;
            let depth = 0, inString = false, escape = false, end = arrayStart;
            for (let i = arrayStart; i < html.length; i++) {
                const ch = html[i];
                if (escape) { escape = false; continue; }
                if (ch === '\\\\') { escape = true; continue; }
                if (ch === '"') { inString = !inString; continue; }
                if (inString) continue;
                if (ch === '[') depth++;
                else if (ch === ']') { depth--; if (depth === 0) { end = i + 1; break; } }
            }
            try {
                const items = JSON.parse(html.substring(arrayStart, end));
                return items.map(item => ({ name: item.name || '', price: item.price || 0, url: item.url || '' }));
            } catch (e) { return []; }
        }""")
        for it in items:
            if is_hopper(it["name"]) and 1000 < it["price"] < 60000:
                offers.append(PriceOffer(store="Яндекс Маркет", product_name=it["name"], price=it["price"],
                                         url=it["url"] if it["url"].startswith("http") else "https://market.yandex.ru" + it["url"]))
        log.info("Яндекс Маркет: %d карточек по '%s'", len(offers), query)
    except Exception as e:
        log.error("Яндекс Маркет ошибка: %s", e)
    return offers


PARSERS = {
    "DNS": parse_dns,
    "Ситилинк": parse_citilink,
    "Wildberries": parse_wildberries,
    "Ozon": parse_ozon,
    "Яндекс Маркет": parse_yandex_market,
}


async def run_monitor():
    search_queries = [
        "Keenetic Hopper NC-3811",
        "Keenetic Hopper KN-3811",
        "Netcraze Hopper NC-3811",
    ]
    threshold = int(os.environ.get("PRICE_THRESHOLD", "12500"))
    enabled = os.environ.get("ENABLED_STORES", "DNS,Ситилинк,Wildberries,Ozon,Яндекс Маркет").split(",")
    output_file = os.environ.get("OUTPUT_FILE", "last_result.json")

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")

    if not bot_token or not chat_id:
        log.error("✗ TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID не заданы в Secrets")
        return

    notifier = TelegramNotifier(bot_token, chat_id)

    log.info("=== Начало мониторинга (GitHub Actions) ===")
    log.info(f"Порог: {threshold} ₽, Магазины: {enabled}")

    start = time.time()
    all_offers: list[PriceOffer] = []
    seen: set[str] = set()
    store_counts: dict[str, int] = {s: 0 for s in enabled}

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--disable-setuid-sandbox"],
        )
        context = await browser.new_context(
            viewport={"width": 1920, "height": 1080},
            locale="ru-RU",
            timezone_id="Europe/Moscow",
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        )
        await context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
            Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
            Object.defineProperty(navigator, 'languages', {get: () => ['ru-RU', 'ru', 'en-US', 'en']});
            window.chrome = {runtime: {}};
        """)

        pages = {name: await context.new_page() for name in enabled if name in PARSERS}

        async def process(name: str) -> list[PriceOffer]:
            parser = PARSERS[name]
            store_offers = []
            for query in search_queries:
                try:
                    store_offers.extend(await parser(pages[name], query))
                except Exception as e:
                    log.error("%s ошибка на '%s': %s", name, query, e)
                await asyncio.sleep(0.5)
            store_counts[name] = len(store_offers)
            log.info("✓ %s — %d офферов", name, len(store_offers))
            return store_offers

        results = await asyncio.gather(*[process(n) for n in pages], return_exceptions=True)

        for r in results:
            if isinstance(r, list):
                for o in r:
                    if o.key not in seen:
                        seen.add(o.key)
                        all_offers.append(o)
            elif isinstance(r, Exception):
                log.error("Исключение: %s", r)

        for pg in pages.values():
            await pg.close()
        await context.close()
        await browser.close()

    elapsed = time.time() - start
    below = [o for o in all_offers if o.price <= threshold]
    log.info(f"=== Завершено за {elapsed:.1f} сек. Всего {len(all_offers)}, ниже порога {len(below)} ===")

    # Артефакт-отчёт
    result = {
        "timestamp": datetime.now(MSK).isoformat(),
        "elapsed_sec": round(elapsed, 1),
        "total_offers": len(all_offers),
        "threshold": threshold,
        "store_counts": store_counts,
        "offers_below_threshold": [
            {"store": o.store, "name": o.product_name, "price": o.price, "url": o.url}
            for o in sorted(below, key=lambda x: x.price)
        ],
    }
    Path(output_file).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    # Сводка в Telegram — ВСЕГДА, чтобы видеть что бот жив
    lines = [f"📊 <b>Мониторинг Keenetic Hopper</b>",
             f"🕐 {datetime.now(MSK).strftime('%d.%m %H:%M МСК')} | ⏱ {elapsed:.0f} сек",
             f"💰 Порог: {threshold} ₽ | Всего офферов: {len(all_offers)}", ""]
    for s, c in store_counts.items():
        mark = "✅" if c > 0 else "⛔"
        lines.append(f"{mark} {s}: {c}")
    lines.append("")
    if below:
        lines.append(f"🔥 <b>Ниже порога ({len(below)}):</b>")
        for o in sorted(below, key=lambda x: x.price)[:8]:
            lines.append(f"• {o.store} — {o.price:.0f} ₽ — <a href='{o.url}'>открыть</a>")
    else:
        lines.append("ℹ️ Выгодных предложений сейчас нет.")
    await notifier.send("\n".join(lines))


if __name__ == "__main__":
    asyncio.run(run_monitor())
