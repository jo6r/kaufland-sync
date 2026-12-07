#!/usr/bin/env python3
"""
Skript pro zalozeni novych Kaufland nabidek ze souboru data/shoptet_new_offer.csv.

- Nacte EAN a cenu ze sloupce "Cena marketplace (Kč)" ze souboru data/shoptet_new_offer.csv
- Pro CZ storefront pouzije primo cenu v CZK
- Pro PL storefront cenu navysi o 10 % a prevede z CZK do PLN
- Pro ostatni storefronty cenu navysi o 10 % a prevede z CZK do EUR
- Pro kazdy storefront vytvori nabidku pres POST /v2/units
"""

from __future__ import annotations

import csv
import logging
import sys
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import List, Optional, Set, Tuple

from dotenv import load_dotenv
import requests

# Pridame cestu pro import sdileneho Kaufland API klienta
sys.path.append(str(Path(__file__).resolve().parent.parent / "jirimodels-offer-stock-updater"))

try:
    from kaufland_api_client import KauflandAPIClient
except ImportError:
    print("Chyba: Nepodarilo se importovat KauflandAPIClient.")
    sys.exit(1)

load_dotenv(Path(__file__).resolve().parent / ".env")

logger = logging.getLogger(__name__)

TARGET_STOREFRONTS = ["cz", "de", "sk", "pl", "es", "fr", "nl", "at", "it"]

MARKUP_MULTIPLIER_OTHER_COUNTRY = Decimal("1.10")
CZK_PER_EUR = Decimal("24.20")
CZK_PER_PLN = Decimal("5.62")

DEFAULT_AMOUNT = 0
HANDLING_TIME_DAYS = 1
REQUEST_DELAY_SECONDS = 0.5


def normalize_ean(raw: Optional[str]) -> str:
    if not raw:
        return ""

    ean = raw.strip().replace("\xa0", "").replace(" ", "")
    if ean.endswith(".0"):
        ean = ean[:-2]
    return ean


def parse_czk_price(raw_price: Optional[str]) -> Optional[Decimal]:
    if not raw_price:
        return None

    normalized = (
        raw_price.strip()
        .replace("\xa0", "")
        .replace(" ", "")
        .replace("Kč", "")
        .replace("kč", "")
        .replace("CZK", "")
        .replace("czk", "")
        .replace(",", ".")
    )
    if not normalized:
        return None

    try:
        value = Decimal(normalized)
    except InvalidOperation:
        return None

    return value if value > 0 else None


def _to_minor_units(amount: Decimal) -> int:
    return int((amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def calculate_target_listing_price(czk_price: Decimal, storefront: str) -> int:
    storefront_key = storefront.lower()

    if storefront_key == "cz":
        return _to_minor_units(czk_price)

    marked_up_czk = czk_price * MARKUP_MULTIPLIER_OTHER_COUNTRY
    if storefront_key == "pl":
        return _to_minor_units(marked_up_czk / CZK_PER_PLN)

    return _to_minor_units(marked_up_czk / CZK_PER_EUR)


def load_offers(csv_path: Path) -> List[Tuple[str, Optional[Decimal]]]:
    if not csv_path.exists():
        raise FileNotFoundError(f"Vstupni CSV soubor nebyl nalezen: {csv_path}")

    with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as file_handle:
        reader = csv.DictReader(file_handle)
        if not reader.fieldnames:
            raise ValueError(f"CSV soubor nema hlavicku: {csv_path}")

        normalized_headers = {header.strip().lower(): header for header in reader.fieldnames if header}
        ean_key = normalized_headers.get("ean")
        price_key = normalized_headers.get("cena marketplace (kč)") or normalized_headers.get("cena marketplace (kc)")

        if not ean_key or not price_key:
            raise ValueError(
                f"CSV soubor {csv_path} musi obsahovat sloupce 'EAN' a 'Cena marketplace (Kč)'"
            )

        offers: List[Tuple[str, Optional[Decimal]]] = []
        seen: Set[str] = set()
        for row_num, row in enumerate(reader, start=2):
            ean = normalize_ean(row.get(ean_key))
            if not ean:
                logger.warning("Radek %s nema vyplneny EAN - preskakuji.", row_num)
                continue
            if ean in seen:
                continue

            seen.add(ean)
            czk_price = parse_czk_price(row.get(price_key))
            offers.append((ean, czk_price))

    return offers


def resolve_product_id_by_ean(client: KauflandAPIClient, ean: str) -> Optional[int]:
    try:
        response = client.get(
            endpoint=f"/products/ean/{ean}",
            params={"storefront": "cz", "embedded": "units"},
        )
        response.raise_for_status()
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 401:
            logger.error("Chyba 401 Unauthorized pri lookupu EAN %s - prerusuji provadeni.", ean)
            raise
        logger.warning("Nepodarilo se najit produkt pro EAN %s: %s", ean, exc)
        return None
    except Exception as exc:
        logger.warning("Neocekavana chyba pri lookupu EAN %s: %s", ean, exc)
        return None

    try:
        data = response.json().get("data")
    except ValueError:
        logger.warning("EAN %s vratil nevalidni JSON odpoved.", ean)
        return None

    product = data[0] if isinstance(data, list) and data else (data if isinstance(data, dict) else None)
    if not isinstance(product, dict):
        logger.warning("Produkt pro EAN %s nebyl v odpovedi nalezen.", ean)
        return None

    product_id_raw = product.get("id_product") or product.get("id")
    try:
        return int(product_id_raw) if product_id_raw is not None else None
    except (TypeError, ValueError):
        logger.warning("EAN %s ma nevalidni id produktu: %r", ean, product_id_raw)
        return None


def create_offer(
    client: KauflandAPIClient,
    id_product: int,
    ean: str,
    storefront: str,
    listing_price: int,
) -> Tuple[bool, str]:
    payload = {
        "id_product": id_product,
        "condition": "NEW",
        "listing_price": listing_price,
        "amount": DEFAULT_AMOUNT,
        "handling_time": HANDLING_TIME_DAYS,
        "id_offer": ean,
    }

    try:
        response = client.post(
            endpoint="/units",
            data=payload,
            params={"storefront": storefront},
        )
        response.raise_for_status()
        logger.info(
            "[%s] Nabidka zalozena pro EAN %s (id_product=%s, listing_price=%s)",
            storefront,
            ean,
            id_product,
            listing_price,
        )
        return True, ""
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 401:
            logger.error("Chyba 401 Unauthorized pri vytvareni nabidky - prerusuji provadeni.")
            raise

        error_body = exc.response.text if exc.response is not None else str(exc)
        logger.error(
            "[%s] API chyba pri vytvareni nabidky pro EAN %s (id_product=%s): %s; payload=%s",
            storefront,
            ean,
            id_product,
            error_body,
            payload,
        )
        return False, error_body
    except Exception as exc:
        error_msg = str(exc)
        logger.error(
            "[%s] Neocekavana chyba pri vytvareni nabidky pro EAN %s (id_product=%s): %s",
            storefront,
            ean,
            id_product,
            error_msg,
        )
        return False, error_msg


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    script_dir = Path(__file__).resolve().parent
    input_path = script_dir / "data" / "shoptet_new_offer.csv"
    output_path = script_dir / "data" / "shoptet_new_offer_output.csv"

    logger.info("Nacitam nabidky z %s", input_path)
    offers = load_offers(input_path)
    logger.info("Nacteno %s unikatnich EANu pro zalozeni nabidek", len(offers))

    client = KauflandAPIClient()

    missing_price_count = 0
    missing_product_count = 0
    created_count = 0
    failed_count = 0

    with open(output_path, mode="w", encoding="utf-8", newline="") as out_f:
        fieldnames = ["ean", "id_offer", "id_product", "storefront", "listing_price", "status", "api_message"]
        writer = csv.DictWriter(out_f, fieldnames=fieldnames)
        writer.writeheader()

        for index, (ean, czk_price) in enumerate(offers, start=1):
            logger.info("Zpracovavam EAN %s/%s: %s", index, len(offers), ean)

            if czk_price is None:
                logger.warning("EAN %s nema validni cenu ve sloupci 'Cena marketplace (Kč)' - preskakuji.", ean)
                missing_price_count += 1
                writer.writerow({
                    "ean": ean,
                    "id_offer": ean,
                    "id_product": "",
                    "storefront": "",
                    "listing_price": "",
                    "status": "MISSING_PRICE",
                    "api_message": "",
                })
                out_f.flush()
                continue

            id_product = resolve_product_id_by_ean(client, ean)
            if id_product is None:
                missing_product_count += 1
                writer.writerow({
                    "ean": ean,
                    "id_offer": ean,
                    "id_product": "",
                    "storefront": "",
                    "listing_price": "",
                    "status": "PRODUCT_NOT_FOUND",
                    "api_message": "",
                })
                out_f.flush()
                continue

            for storefront in TARGET_STOREFRONTS:
                listing_price = calculate_target_listing_price(czk_price, storefront)
                is_created, api_message = create_offer(
                    client=client,
                    id_product=id_product,
                    ean=ean,
                    storefront=storefront,
                    listing_price=listing_price,
                )
                if is_created:
                    created_count += 1
                    status = "CREATED"
                else:
                    failed_count += 1
                    status = "FAILED"

                writer.writerow({
                    "ean": ean,
                    "id_offer": ean,
                    "id_product": id_product,
                    "storefront": storefront,
                    "listing_price": listing_price,
                    "status": status,
                    "api_message": api_message,
                })
                out_f.flush()

                time.sleep(REQUEST_DELAY_SECONDS)

    logger.info(
        "Hotovo. Vytvoreno: %s, selhalo: %s, chybi cena: %s, nenalezen produkt: %s",
        created_count,
        failed_count,
        missing_price_count,
        missing_product_count,
    )
    logger.info("Vystup ulozen do %s", output_path)


if __name__ == "__main__":
    main()
