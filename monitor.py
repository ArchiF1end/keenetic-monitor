#!/usr/bin/env python3
"""
Монитор цен Keenetic/Netcraze Hopper для GitHub Actions.
Расширенные уведомления с детальной информацией.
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
    in_stock: bool = True
    checked_at: str = field(default_factory=lambda: datetime.now(MSK).isoformat())

    @property
    def key(self) -> str:
        return hashlib.md5(f"{self.store}|{self.product_name}|{self.url}".encode()).hexdigest()


class PriceHistory:
    def __init__(self, filepath: str):
        self.filepath = Path(filepath)
        self.data: dict[str, list[dict]] = self._load()

    def _load(self) -> dict:
        if self.filepath.exists():
            with open(self.filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        return {}

    def save(self):
        with open(self.filepath, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)

    def add(self, offer: PriceOffer):
        key = offer.key
        self.data.setdefault(key, []).append(asdict(offer))
        self.data[key] = self.data[key][-50:]

    def get_last_price(self, offer: PriceOffer) -> Optional[float]:
        rec = self.data.get(offer.key, [])
        return rec[-1]["price"] if rec else None

    def get_price_trend(self, offer: PriceOffer) -> str:
        """Возвращает тренд цены: ↑ рост, ↓ падение, → стабильно."""
        rec = self.data.get(offer.key, [])
        if len(rec) < 2:
            return "🆕"
        last = rec[-2].get("price", 0)
        current = offer.price
        if current < last:
            return "📉"
        elif current > last:
            return "📈"
        else:
            return "➡️"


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
# Парсеры
# ---------------------------------------------------------------------------

async def parse_dns(page: Page, query: str) -> list[PriceOffer]:
    offers = []
    try:
        await page.goto(f"https://www.dns-shop.ru/search/?q={query}&category=17a8aa1c16404e77",
                        wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(4000)
        content = await page.content()
        if "403" in content and "Forbidden" in content:
            log.warning("DNS: 403 (антибот)"); return offers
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
            log.warning("Ситилинк: не дождался span[data-meta-price]"); return offers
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
            document.querySelectorAll('img[src*="basket-"], img[src*="wbbasket"]').forEach(img => {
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
            log.warning("Ozon: антибот"); return offers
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
    history_file = os.environ.get("HISTORY_FILE", "price_history.json")

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")

    if not bot_token or not chat_id:
        log.error("✗ TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID не заданы")
        return

    notifier = TelegramNotifier(bot_token, chat_id)
    history = PriceHistory(history_file)

    log.info("=== Начало мониторинга ===")
    start = time.time()
    all_offers: list[PriceOffer] = []
    seen: set[str] = set()
    store_counts: dict[str, int] = {s: 0 for s in enabled}
    store_errors: dict[str, str] = {}

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        context = await browser.new_context(
            viewport={"width": 1920, "height": 1080},
            locale="ru-RU",
            timezone_id="Europe/Moscow",
        )
        await context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        """)

        pages = {name: await context.new_page() for name in enabled if name in PARSERS}

        async def process(name: str) -> list[PriceOffer]:
            parser = PARSERS[name]
            store_offers = []
            for query in search_queries:
                try:
                    store_offers.extend(await parser(pages[name], query))
                except Exception as e:
                    store_errors[name] = str(e)[:100]
                await asyncio.sleep(0.5)
            store_counts[name] = len(store_offers)
            return store_offers

        results = await asyncio.gather(*[process(n) for n in pages], return_exceptions=True)

        for r in results:
            if isinstance(r, list):
                for o in r:
                    if o.key not in seen:
                        seen.add(o.key)
                        all_offers.append(o)
                        history.add(o)
            elif isinstance(r, Exception):
                log.error("Исключение: %s", r)

        for pg in pages.values():
            await pg.close()
        await context.close()
        await browser.close()

    elapsed = time.time() - start
    below = [o for o in all_offers if o.price <= threshold]
    log.info(f"=== Завершено за {elapsed:.1f} сек. Всего {len(all_offers)}, ниже порога {len(below)} ===")

    # Артефакт
    result = {
        "timestamp": datetime.now(MSK).isoformat(),
        "elapsed_sec": round(elapsed, 1),
        "total_offers": len(all_offers),
        "threshold": threshold,
        "store_counts": store_counts,
        "store_errors": store_errors,
        "offers_below_threshold": [
            {"store": o.store, "name": o.product_name, "price": o.price, "url": o.url}
            for o in sorted(below, key=lambda x: x.price)
        ],
        "top_cheapest": [
            {"store": o.store, "name": o.product_name, "price": o.price, "url": o.url, "trend": history.get_price_trend(o)}
            for o in sorted(all_offers, key=lambda x: x.price)[:5]
        ],
    }
    Path(output_file).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    # Расширенная сводка в Telegram
    lines = [
        f"📊 <b>Мониторинг Keenetic Hopper</b>",
        f"🕐 {datetime.now(MSK).strftime('%d.%m %H:%M МСК')} | ⏱ {elapsed:.0f} сек",
        f"💰 Порог: {threshold} ₽",
        f"📦 Всего офферов: {len(all_offers)}",
        ""
    ]

    # Статус магазинов
    lines.append("<b>🏪 Магазины:</b>")
    for s, c in store_counts.items():
        if s in store_errors:
            emoji = "⛔"
            detail = f" <i>ошибка</i>"
        elif c == 0:
            emoji = "⚠️"
            detail = f" <i>0 карточек (антибот?)</i>"
        else:
            emoji = "✅"
            detail = f" {c} офферов"
        lines.append(f"{emoji} {s}:{detail}")

    lines.append("")

    # Топ-5 самых дешёвых
    if all_offers:
        lines.append("<b>🔥 Топ-5 самых дешёвых:</b>")
        for i, o in enumerate(sorted(all_offers, key=lambda x: x.price)[:5], 1):
            trend = history.get_price_trend(o)
            last = history.get_last_price(o)
            price_info = f"{o.price:.0f} ₽"
            if last and last != o.price:
                diff = o.price - last
                sign = "+" if diff > 0 else ""
                price_info += f" ({sign}{diff:.0f} ₽)"
            lines.append(f"{i}. {trend} {o.store} — {price_info}")
            lines.append(f"   <a href='{o.url}'>{o.product_name[:50]}</a>")
        lines.append("")

    # Ниже порога
    if below:
        lines.append(f"<b>💸 Ниже порога ({len(below)}):</b>")
        for o in sorted(below, key=lambda x: x.price)[:8]:
            lines.append(f"• {o.store} — {o.price:.0f} ₽ — <a href='{o.url}'>открыть</a>")
    else:
        lines.append("ℹ️ Выгодных предложений сейчас нет.")

    lines.append("")
    lines.append(f"<i>Детали: <a href='https://github.com/ArchiF1end/keenetic-monitor/actions'>GitHub Actions</a></i>")

    await notifier.send("\n".join(lines))


if __name__ == "__main__":
    asyncio.run(run_monitor())
