import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

MAX_PRICE = float(os.getenv("MAX_PRICE", "500"))
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

PRODUCTS = {
    "Bear Bee Voucher": "https://beee.pro/shop/bee-swarm-simulator/bear-bee-voucher",
    "X2 Bee Gather Voucher": "https://beee.pro/shop/bee-swarm-simulator/x2-bee-gather-voucher",
    "Cub Buddy Voucher": "https://beee.pro/shop/bee-swarm-simulator/cub-buddy-voucher",
}
STATE_FILE = Path("seen.json")
USER_AGENT = "Mozilla/5.0 (compatible; BeeSwarmPriceMonitor/1.0)"

MONEY_RE = re.compile(r"(?<!\d)(\d[\d\s\u00a0]*(?:[.,]\d{1,2})?)\s*₽")
MIN_ORDER_RE = re.compile(r"Покупка\s+от\s*([\d\s\u00a0]+(?:[.,]\d{1,2})?)\s*₽", re.I)
USER_LINK_RE = re.compile(r"/shop/user/")


def clean_text(value):
    return re.sub(r"\s+", " ", value.replace("\xa0", " ")).strip()


def parse_money(value):
    value = value.replace("\xa0", "").replace(" ", "").replace(",", ".")
    try:
        return float(value)
    except ValueError:
        return None


def telegram_send(message):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    response = requests.post(
        url,
        data={"chat_id": CHAT_ID, "text": message, "disable_web_page_preview": True},
        timeout=20,
    )
    response.raise_for_status()
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data}")


def fetch_page(url):
    response = requests.get(
        url,
        headers={"User-Agent": USER_AGENT, "Accept-Language": "ru,en;q=0.8"},
        timeout=30,
    )
    response.raise_for_status()
    return response.text


def scrape_product(product_name, url):
    html = fetch_page(url)
    soup = BeautifulSoup(html, "html.parser")
    found = {}

    # Ищем текстовые элементы с ценой и поднимаемся до ближайшей карточки,
    # в которой есть ссылка на профиль продавца.
    for text_node in soup.find_all(string=re.compile(r"₽")):
        raw_price_text = clean_text(str(text_node))
        money_match = MONEY_RE.search(raw_price_text)
        if not money_match:
            continue

        unit_price = parse_money(money_match.group(1))
        if unit_price is None:
            continue

        card = None
        seller_link = None
        for parent in text_node.parent.parents:
            if parent.name in ("body", "html"):
                break
            links = parent.find_all("a", href=USER_LINK_RE)
            card_text = clean_text(parent.get_text(" ", strip=True))
            if links and len(card_text) < 1800:
                card = parent
                seller_link = links[0]
                break

        if card is None or seller_link is None:
            continue

        card_text = clean_text(card.get_text(" ", strip=True))
        seller = clean_text(seller_link.get_text(" ", strip=True)) or "Продавец"
        seller_url = urljoin(url, seller_link.get("href", ""))

        min_match = MIN_ORDER_RE.search(card_text)
        min_order = parse_money(min_match.group(1)) if min_match else unit_price
        # Если продавец требует минимальный заказ дороже лимита, не тревожим.
        effective_price = max(unit_price, min_order or unit_price)
        if effective_price > MAX_PRICE:
            continue

        fingerprint_source = f"{product_name}|{seller}|{unit_price}|{min_order}"
        offer_id = hashlib.sha256(fingerprint_source.encode("utf-8")).hexdigest()[:20]

        found[offer_id] = {
            "id": offer_id,
            "product": product_name,
            "seller": seller,
            "seller_url": seller_url,
            "price": unit_price,
            "min_order": min_order,
            "url": url,
        }

    return list(found.values())


def load_seen():
    if not STATE_FILE.exists():
        return None
    try:
        return set(json.loads(STATE_FILE.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError):
        return set()


def save_seen(seen):
    STATE_FILE.write_text(
        json.dumps(sorted(seen), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def main():
    previous = load_seen()
    current_offers = []
    errors = []

    for product_name, url in PRODUCTS.items():
        try:
            offers = scrape_product(product_name, url)
            current_offers.extend(offers)
            print(f"{product_name}: найдено подходящих предложений: {len(offers)}")
        except Exception as exc:
            errors.append(f"{product_name}: {exc}")
            print(f"Ошибка при проверке {product_name}: {exc}", file=sys.stderr)

    # Не перезаписываем историю, если ни одна страница не загрузилась.
    if not current_offers and errors:
        raise RuntimeError("Не удалось проверить ни одну страницу: " + "; ".join(errors))
    if not current_offers:
        raise RuntimeError("Страницы загрузились, но объявления не распознаны. Возможно, Beee.PRO изменил разметку; историю не обновляю.")

    current_ids = {offer["id"] for offer in current_offers}

    # При первом запуске запоминаем уже существующие объявления, чтобы не
    # присылать старые предложения как новые.
    if previous is None:
        save_seen(current_ids)
        telegram_send(
            "🐝 Bee Swarm Monitor запущен!\n"
            f"Лимит: {MAX_PRICE:.0f} ₽\n"
            "Отслеживаются Bear Bee, X2 Bee Gather и Cub Buddy Voucher.\n"
            "Существующие объявления запомнены. Буду сообщать о новых."
        )
        print("Первый запуск: текущие предложения добавлены в историю.")
        return

    new_offers = [offer for offer in current_offers if offer["id"] not in previous]

    for offer in sorted(new_offers, key=lambda x: x["price"]):
        min_line = ""
        if offer["min_order"] and offer["min_order"] > offer["price"]:
            min_line = f"\nМинимальный заказ: {offer['min_order']:.2f} ₽"
        message = (
            "🐝 НОВОЕ ПРЕДЛОЖЕНИЕ BEE SWARM!\n\n"
            f"🎟 {offer['product']}\n"
            f"💰 Цена: {offer['price']:.2f} ₽"
            f"{min_line}\n"
            f"👤 Продавец: {offer['seller']}\n"
            f"🔗 Товар: {offer['url']}\n"
            f"🔎 Профиль продавца: {offer['seller_url']}\n\n"
            "Проверь условия и продавца перед покупкой."
        )
        telegram_send(message)
        time.sleep(1)

    save_seen(previous | current_ids)

    if errors:
        telegram_send("⚠️ Часть страниц Beee.PRO не удалось проверить:\n" + "\n".join(errors))

    print(f"Новых предложений: {len(new_offers)}")


if __name__ == "__main__":
    telegram_send("🔄 Bee Swarm Monitor: проверка началась.") if os.getenv("SEND_EACH_RUN_STATUS") == "1" else None
    main()
