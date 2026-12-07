#!/usr/bin/env python3
"""
Kaufland Marketplace Repricing Analyst pro Shoptet feed (Mamito) napric storefronty.

Pracovni postup:
1. Nacte produkty s EANem ze souboru scripts/data/shoptet.csv.
2. Pro kazdy EAN zavola Kaufland API:
   a) GET /v2/products/ean/{ean}?storefront=cz pro ziskani id_product a nazvu.
   b) Pro kazdy cilovy storefront (cz, de, sk, pl, es, fr, nl, at, it) zavola
      GET /v2/buybox?id_product={id_product}&storefront={sf}&condition=new&limit=10
      pro ziskani konkurencnich nabidek (vcetne ceny zbozi a dopravy v mene daneho storefrontu).
3. Seradi nabidky od nejlevnejsi po nejdrazsi podle celkove ceny (cena zbozi + doprava).
4. Vyhleda v seznamu prodejce "Mamito".
5. Identifikuje:
   - Nejnizsi celkovou cenu na trhu (BuyBox).
   - Aktualni cenu prodejce "Mamito" (zbozi, doprava, celkem, poradi).
   - Prvni vyssi cenu bezprostredne za prodejcem "Mamito" (pokud existuje).
   - Pokud "Mamito" v seznamu chybi, upozorni na to a vypise TOP 3 nejlevnejsi nabidky.
   - Pokud je "Mamito" jiz nejlevnejsi, identifikuje, o kolik je levnejsi nez druhy v poradi
     a navrhne pripadne mirne zdrazeni (nebo ponechani ceny, pokud je Mamito jediny prodejce).
   - Pokud "Mamito" neni nejlevnejsi, navrhne upravu ceny tak, aby se dostalo tesne
     pod nejlevnejsi nabidku na trhu (BuyBox): o 1.00 CZK pro CZ, o 0.01 PLN/EUR pro ostatni.
6. Vysledky ulozi do scripts/data/shoptet_repricing_analysis.csv.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPTS_DIR = Path(__file__).resolve().parent
ENV_FILE = SCRIPTS_DIR / ".env"
INPUT_CSV = SCRIPTS_DIR / "data" / "shoptet.csv"
OUTPUT_CSV = SCRIPTS_DIR / "data" / "shoptet_repricing_analysis.csv"

OUR_SELLER_NAME = "Mamito"
TARGET_STOREFRONTS = ["cz", "de", "sk", "pl", "es", "fr", "nl", "at", "it"]
BUYBOX_LIMIT = 10

STOREFRONT_CURRENCY: Dict[str, str] = {
    "cz": "CZK",
    "pl": "PLN",
    "de": "EUR",
    "sk": "EUR",
    "es": "EUR",
    "fr": "EUR",
    "nl": "EUR",
    "at": "EUR",
    "it": "EUR",
}

STOREFRONT_UNDERCUT_STEP: Dict[str, Decimal] = {
    "cz": Decimal("1.00"),
    "pl": Decimal("0.01"),
    "de": Decimal("0.01"),
    "sk": Decimal("0.01"),
    "es": Decimal("0.01"),
    "fr": Decimal("0.01"),
    "nl": Decimal("0.01"),
    "at": Decimal("0.01"),
    "it": Decimal("0.01"),
}


def load_env_file(env_path: Path) -> None:
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


class KauflandRepricingClient:
    def __init__(self, client_key: str, secret_key: str, base_url: str) -> None:
        self.client_key = client_key
        self.secret_key = secret_key
        self.base_url = base_url.rstrip("/")

    def _build_uri(self, endpoint: str, params: Optional[Dict[str, Any]] = None) -> str:
        uri = f"{self.base_url}{endpoint}"
        if params:
            query_parts = [f"{k}={v}" for k, v in params.items() if v is not None]
            if query_parts:
                uri += "?" + "&".join(query_parts)
        return uri

    def _sign_request(self, method: str, uri: str, body: str, timestamp: int) -> str:
        string_to_sign = "\n".join([method.upper(), uri, body or "", str(timestamp)])
        return hmac.new(
            self.secret_key.encode("utf-8"),
            string_to_sign.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def get_json(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        retries: int = 3,
    ) -> Tuple[Optional[Dict[str, Any]], int, str]:
        uri = self._build_uri(endpoint, params)
        for attempt in range(retries):
            timestamp = int(time.time())
            signature = self._sign_request("GET", uri, "", timestamp)
            headers = {
                "Accept": "application/json",
                "Shop-Client-Key": self.client_key,
                "Shop-Timestamp": str(timestamp),
                "Shop-Signature": signature,
                "User-Agent": "mamitocz_repricing_analyst",
            }
            req = urllib.request.Request(uri, headers=headers, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    raw = resp.read().decode("utf-8")
                    data = json.loads(raw) if raw else {}
                    return data, resp.status, ""
            except urllib.error.HTTPError as exc:
                status = exc.code
                body = ""
                try:
                    body = exc.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                if status == 401:
                    raise RuntimeError(f"HTTP 401 Unauthorized pri volani {uri}: {body}")
                if status == 429 or status >= 500:
                    if attempt < retries - 1:
                        time.sleep(0.8 * (attempt + 1))
                        continue
                return None, status, body or f"HTTP {status}"
            except Exception as exc:
                if attempt < retries - 1:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                return None, 0, str(exc)
        return None, 0, "Max retries exceeded"


def normalize_ean(raw: Optional[str]) -> str:
    if not raw:
        return ""
    ean = str(raw).strip().strip('"').replace("\xa0", "").replace(" ", "")
    if ean.endswith(".0"):
        ean = ean[:-2]
    return ean


def minor_to_decimal(subunits: Any) -> Decimal:
    try:
        return (Decimal(int(subunits)) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (TypeError, ValueError):
        return Decimal("0.00")


def fmt_price(val: Optional[Decimal]) -> str:
    if val is None:
        return ""
    return f"{val:.2f}"


def make_empty_storefront_row(
    row_info: Dict[str, str],
    storefront: str,
    id_product: str = "",
    kaufland_title: str = "",
    status: str = "",
    recommendation: str = "",
) -> Dict[str, Any]:
    currency = STOREFRONT_CURRENCY.get(storefront, "EUR")
    return {
        "ean": row_info["ean"],
        "code": row_info.get("code", ""),
        "name": row_info.get("name", ""),
        "shoptet_price_czk": row_info.get("price", ""),
        "shoptet_stock": row_info.get("stock", ""),
        "shoptet_visibility": row_info.get("visibility", ""),
        "storefront": storefront,
        "currency": currency,
        "id_product": id_product,
        "kaufland_title": kaufland_title,
        "total_offers_count": 0,
        "mamito_present": "NE",
        "mamito_rank_by_total": "",
        "mamito_buybox_rank": "",
        "mamito_item_price": "",
        "mamito_shipping": "",
        "mamito_total_price": "",
        "buybox_seller": "",
        "buybox_item_price": "",
        "buybox_shipping": "",
        "buybox_total_price": "",
        "diff_to_buybox": "",
        "next_higher_seller": "",
        "next_higher_item_price": "",
        "next_higher_shipping": "",
        "next_higher_total_price": "",
        "diff_to_next_higher": "",
        "recommended_item_price": "",
        "recommended_total_price": "",
        "repricing_status": status,
        "recommendation": recommendation,
        "top_3_offers": "",
        "all_offers_sorted": "",
    }


def analyze_storefront_buybox(
    client: KauflandRepricingClient,
    row_info: Dict[str, str],
    storefront: str,
    id_product: int,
    kaufland_title: str,
    is_blocked: bool = False,
    blocked_reasons: Optional[List[str]] = None,
) -> Dict[str, Any]:
    currency = STOREFRONT_CURRENCY.get(storefront, "EUR")
    undercut_step = STOREFRONT_UNDERCUT_STEP.get(storefront, Decimal("0.01"))

    res = make_empty_storefront_row(
        row_info=row_info,
        storefront=storefront,
        id_product=str(id_product),
        kaufland_title=kaufland_title,
    )

    bb_payload, bb_status, bb_err = client.get_json(
        "/buybox",
        params={
            "id_product": id_product,
            "storefront": storefront,
            "condition": "new",
            "limit": BUYBOX_LIMIT,
        },
    )

    if bb_status != 200 and bb_status != 404:
        res["repricing_status"] = "API_ERROR"
        res["recommendation"] = f"Chyba API pri volani /buybox ({storefront}): {bb_err}"
        return res

    raw_units: List[Dict[str, Any]] = []
    if bb_status == 200 and bb_payload and isinstance(bb_payload.get("data"), dict):
        raw_units = bb_payload["data"].get("units") or []

    if not raw_units:
        res["repricing_status"] = "NO_ACTIVE_OFFERS"
        if is_blocked:
            reasons = ",".join(blocked_reasons or [])
            res["recommendation"] = f"Zadna aktivni nabidka na {storefront.upper()} (produkt blokovan: {reasons})."
        else:
            res["recommendation"] = f"Na Kaufland {storefront.upper()} momentalne neni zadna aktivni nabidka."
        return res

    parsed_offers: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_units, start=1):
        seller_name = str(item.get("seller") or "").strip()
        item_price = minor_to_decimal(item.get("price", 0))
        shipping_price = minor_to_decimal(item.get("shipping_rate", 0))
        total_price = item_price + shipping_price
        bb_rank = item.get("buybox_rank") or idx
        parsed_offers.append({
            "seller": seller_name,
            "item_price": item_price,
            "shipping_price": shipping_price,
            "total_price": total_price,
            "buybox_rank": bb_rank,
            "is_mamito": seller_name.lower() == OUR_SELLER_NAME.lower(),
        })

    sorted_offers = sorted(
        parsed_offers,
        key=lambda x: (x["total_price"], x["buybox_rank"], x["item_price"]),
    )

    res["total_offers_count"] = len(sorted_offers)

    top3_strs = [
        f"{i}. {o['seller']}: {o['total_price']:.2f} {currency} ({o['item_price']:.2f} + doprava {o['shipping_price']:.2f})"
        for i, o in enumerate(sorted_offers[:3], start=1)
    ]
    all_strs = [
        f"{i}. {o['seller']}: {o['total_price']:.2f} ({o['item_price']:.2f}+{o['shipping_price']:.2f})"
        for i, o in enumerate(sorted_offers, start=1)
    ]
    res["top_3_offers"] = " | ".join(top3_strs)
    res["all_offers_sorted"] = " | ".join(all_strs)

    cheapest = sorted_offers[0]
    res["buybox_seller"] = cheapest["seller"]
    res["buybox_item_price"] = fmt_price(cheapest["item_price"])
    res["buybox_shipping"] = fmt_price(cheapest["shipping_price"])
    res["buybox_total_price"] = fmt_price(cheapest["total_price"])

    mamito_idx: Optional[int] = None
    for idx, offer in enumerate(sorted_offers):
        if offer["is_mamito"]:
            mamito_idx = idx
            break

    if mamito_idx is None:
        res["mamito_present"] = "NE"
        res["repricing_status"] = "MAMITO_MISSING"
        res["recommendation"] = (
            f"UPOZORNENI [{storefront.upper()}]: Mamito v seznamu nabidek chybi (neni aktivni/skladem). "
            f"Nejnizsi celkova cena je {cheapest['total_price']:.2f} {currency} ({cheapest['seller']}). "
            f"TOP 3: {res['top_3_offers']}"
        )
        return res

    mamito = sorted_offers[mamito_idx]
    res["mamito_present"] = "ANO"
    res["mamito_rank_by_total"] = str(mamito_idx + 1)
    res["mamito_buybox_rank"] = str(mamito["buybox_rank"])
    res["mamito_item_price"] = fmt_price(mamito["item_price"])
    res["mamito_shipping"] = fmt_price(mamito["shipping_price"])
    res["mamito_total_price"] = fmt_price(mamito["total_price"])

    next_higher: Optional[Dict[str, Any]] = None
    for offer in sorted_offers[mamito_idx + 1:]:
        if not offer["is_mamito"]:
            next_higher = offer
            break

    if next_higher is not None:
        diff_next = next_higher["total_price"] - mamito["total_price"]
        res["next_higher_seller"] = next_higher["seller"]
        res["next_higher_item_price"] = fmt_price(next_higher["item_price"])
        res["next_higher_shipping"] = fmt_price(next_higher["shipping_price"])
        res["next_higher_total_price"] = fmt_price(next_higher["total_price"])
        res["diff_to_next_higher"] = fmt_price(diff_next)

    if mamito_idx == 0:
        res["diff_to_buybox"] = "0.00"
        if next_higher is None:
            res["repricing_status"] = "ONLY_SELLER"
            res["recommended_item_price"] = fmt_price(mamito["item_price"])
            res["recommended_total_price"] = fmt_price(mamito["total_price"])
            res["recommendation"] = (
                f"[{storefront.upper()}] Mamito je jediny aktivni prodejce. Cenu neni nutne snizovat, prostor pro navyseni marze."
            )
        else:
            gap = next_higher["total_price"] - mamito["total_price"]
            target_total = next_higher["total_price"] - undercut_step
            target_item = target_total - mamito["shipping_price"]
            if gap > undercut_step and target_item > mamito["item_price"]:
                inc = target_item - mamito["item_price"]
                res["repricing_status"] = "CHEAPEST_CAN_INCREASE"
                res["recommended_item_price"] = fmt_price(target_item)
                res["recommended_total_price"] = fmt_price(target_total)
                res["recommendation"] = (
                    f"[{storefront.upper()}] Mamito je #1 (o {gap:.2f} {currency} levnejsi nez 2. {next_higher['seller']} s {next_higher['total_price']:.2f} {currency}). "
                    f"Prostor pro zdrazeni o +{inc:.2f} {currency} na {target_item:.2f} {currency} (celkem {target_total:.2f} {currency}) bez ztraty #1 pozice."
                )
            else:
                res["repricing_status"] = "CHEAPEST_OPTIMAL"
                res["recommended_item_price"] = fmt_price(mamito["item_price"])
                res["recommended_total_price"] = fmt_price(mamito["total_price"])
                res["recommendation"] = (
                    f"[{storefront.upper()}] Mamito je #1 tesne pred 2. {next_higher['seller']} (rozdil {gap:.2f} {currency}). Cena je optimalni."
                )
    else:
        diff_to_bb = mamito["total_price"] - cheapest["total_price"]
        res["diff_to_buybox"] = fmt_price(diff_to_bb)
        target_total = cheapest["total_price"] - undercut_step
        target_item = target_total - mamito["shipping_price"]

        if target_item > Decimal("0.00"):
            dec = mamito["item_price"] - target_item
            res["repricing_status"] = "REDUCE_PRICE"
            res["recommended_item_price"] = fmt_price(target_item)
            res["recommended_total_price"] = fmt_price(target_total)
            res["recommendation"] = (
                f"[{storefront.upper()}] Mamito je #{mamito_idx + 1} (drazsi o {diff_to_bb:.2f} {currency} nez #1 {cheapest['seller']} s {cheapest['total_price']:.2f} {currency}). "
                f"Pro ziskani #1 snizit cenu zbozi o -{dec:.2f} {currency} na {target_item:.2f} {currency} (celkem {target_total:.2f} {currency})."
            )
        else:
            res["repricing_status"] = "CANNOT_UNDERCUT_SHIPPING"
            res["recommended_item_price"] = ""
            res["recommended_total_price"] = ""
            res["recommendation"] = (
                f"[{storefront.upper()}] Mamito je #{mamito_idx + 1}, ale samotna doprava Mamito ({mamito['shipping_price']:.2f} {currency}) "
                f"presahuje cilovou celkovou cenu {target_total:.2f} {currency} (#1 {cheapest['seller']} ma celkem {cheapest['total_price']:.2f} {currency})."
            )

    return res


def analyze_offers_for_ean_all_storefronts(
    client: KauflandRepricingClient,
    row_info: Dict[str, str],
    storefronts: List[str],
) -> List[Dict[str, Any]]:
    ean = row_info["ean"]

    # 1. Lookup produktu podle EAN na primarnim storefrontu (cz)
    prod_payload, status_code, err_msg = client.get_json(
        f"/products/ean/{ean}",
        params={"storefront": "cz"},
    )

    if status_code == 404 or not prod_payload or not prod_payload.get("data"):
        if status_code != 404 and status_code != 200:
            st = "API_ERROR"
            msg = f"Chyba API pri hledani EAN: {err_msg}"
        else:
            st = "PRODUCT_NOT_ON_KAUFLAND"
            msg = "Produkt s timto EAN v katalogu Kaufland neexistuje."
        return [
            make_empty_storefront_row(row_info, sf, status=st, recommendation=msg)
            for sf in storefronts
        ]

    prod_data = prod_payload["data"]
    if isinstance(prod_data, list):
        prod_data = prod_data[0] if prod_data else {}

    id_product = prod_data.get("id_product")
    kaufland_title = prod_data.get("title", "")
    is_blocked = bool(prod_data.get("is_blocked"))
    blocked_reasons = prod_data.get("blocked_reasons") or []

    if not id_product:
        return [
            make_empty_storefront_row(
                row_info,
                sf,
                kaufland_title=kaufland_title,
                status="PRODUCT_NOT_ON_KAUFLAND",
                recommendation="Produkt nema id_product.",
            )
            for sf in storefronts
        ]

    # 2. Pro kazdy storefront zavolat /buybox
    results: List[Dict[str, Any]] = []
    for sf in storefronts:
        sf_res = analyze_storefront_buybox(
            client=client,
            row_info=row_info,
            storefront=sf,
            id_product=int(id_product),
            kaufland_title=kaufland_title,
            is_blocked=is_blocked,
            blocked_reasons=blocked_reasons,
        )
        results.append(sf_res)

    return results


def load_rows_from_shoptet_csv(csv_path: Path) -> List[Dict[str, str]]:
    if not csv_path.exists():
        raise FileNotFoundError(f"Vstupni soubor neexistuje: {csv_path}")

    rows_to_process: List[Dict[str, str]] = []
    with open(csv_path, mode="r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f, delimiter=";")
        for row in reader:
            ean = normalize_ean(row.get("ean"))
            if not ean:
                continue
            rows_to_process.append({
                "ean": ean,
                "code": (row.get("code") or "").strip(),
                "name": (row.get("name") or "").strip(),
                "price": (row.get("price") or "").strip(),
                "stock": (row.get("stock") or "").strip(),
                "visibility": (row.get("productVisibility") or "").strip(),
            })
    return rows_to_process


def main() -> None:
    parser = argparse.ArgumentParser(description="Kaufland Marketplace Repricing Analyst (vsechny storefronty)")
    parser.add_argument("--input", type=Path, default=INPUT_CSV, help="Cesta ke vstupnimu CSV (default: scripts/data/shoptet.csv)")
    parser.add_argument("--output", type=Path, default=OUTPUT_CSV, help="Cesta k vystupnimu CSV")
    parser.add_argument("--ean", type=str, default=None, help="Volitelne analyzovat pouze jeden zadany EAN")
    parser.add_argument("--storefronts", type=str, default=",".join(TARGET_STOREFRONTS), help="Seznam storefrontu oddelenych carkou")
    parser.add_argument("--limit", type=int, default=None, help="Volitelny limit poctu zpracovanych radku")
    parser.add_argument("--workers", type=int, default=12, help="Pocet paralelnich workeru pro API dotazy")
    args = parser.parse_args()

    load_env_file(ENV_FILE)

    client_key = os.getenv("KAUFLAND_CLIENT_KEY")
    secret_key = os.getenv("KAUFLAND_SECRET_KEY")
    base_url = os.getenv("KAUFLAND_BASE_URL", "https://sellerapi.kaufland.com/v2")

    if not client_key or not secret_key:
        print("Chyba: KAUFLAND_CLIENT_KEY nebo KAUFLAND_SECRET_KEY chybi v .env", file=sys.stderr)
        sys.exit(1)

    storefronts = [sf.strip().lower() for sf in args.storefronts.split(",") if sf.strip()]

    client = KauflandRepricingClient(
        client_key=client_key,
        secret_key=secret_key,
        base_url=base_url,
    )

    if args.ean:
        rows = [{
            "ean": normalize_ean(args.ean),
            "code": "",
            "name": "",
            "price": "",
            "stock": "",
            "visibility": "",
        }]
    else:
        rows = load_rows_from_shoptet_csv(args.input)
        if args.limit is not None:
            rows = rows[:args.limit]

    total = len(rows)
    print(
        f"Startuji repricing analyzu pro {total} radku s EANem "
        f"na storefrontech {storefronts} (workers={args.workers})...",
        flush=True,
    )

    fieldnames = [
        "ean",
        "code",
        "name",
        "shoptet_price_czk",
        "shoptet_stock",
        "shoptet_visibility",
        "storefront",
        "currency",
        "id_product",
        "kaufland_title",
        "total_offers_count",
        "mamito_present",
        "mamito_rank_by_total",
        "mamito_buybox_rank",
        "mamito_item_price",
        "mamito_shipping",
        "mamito_total_price",
        "buybox_seller",
        "buybox_item_price",
        "buybox_shipping",
        "buybox_total_price",
        "diff_to_buybox",
        "next_higher_seller",
        "next_higher_item_price",
        "next_higher_shipping",
        "next_higher_total_price",
        "diff_to_next_higher",
        "recommended_item_price",
        "recommended_total_price",
        "repricing_status",
        "recommendation",
        "top_3_offers",
        "all_offers_sorted",
    ]

    unique_eans_map: Dict[str, Dict[str, str]] = {}
    for r in rows:
        if r["ean"] not in unique_eans_map:
            unique_eans_map[r["ean"]] = r

    unique_rows = list(unique_eans_map.values())
    print(f"Unikatnich EANu k dotazani v API: {len(unique_rows)}", flush=True)

    results_by_ean: Dict[str, List[Dict[str, Any]]] = {}
    start_time = time.time()

    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        future_to_ean = {
            executor.submit(analyze_offers_for_ean_all_storefronts, client, r, storefronts): r["ean"]
            for r in unique_rows
        }
        completed = 0
        for future in as_completed(future_to_ean):
            ean = future_to_ean[future]
            completed += 1
            try:
                res_list = future.result()
                results_by_ean[ean] = res_list
            except Exception as exc:
                print(f"Kriticka chyba u EAN {ean}: {exc}", file=sys.stderr, flush=True)
                if "401" in str(exc):
                    executor.shutdown(wait=False, cancel_futures=True)
                    raise
            if completed % 100 == 0 or completed == len(unique_rows):
                elapsed = time.time() - start_time
                rate = completed / elapsed if elapsed > 0 else 0
                print(f"[{completed}/{len(unique_rows)}] Zpracovano ({rate:.1f} EAN/s)...", flush=True)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    stats_by_sf: Dict[str, Dict[str, int]] = {sf: {} for sf in storefronts}
    total_written = 0

    with open(args.output, mode="w", encoding="utf-8", newline="") as out_f:
        writer = csv.DictWriter(out_f, fieldnames=fieldnames, delimiter=";")
        writer.writeheader()
        for r in rows:
            ean = r["ean"]
            sf_list = results_by_ean.get(ean, [])
            for base_res in sf_list:
                row_out = dict(base_res)
                row_out["code"] = r["code"]
                row_out["name"] = r["name"]
                row_out["shoptet_price_czk"] = r["price"]
                row_out["shoptet_stock"] = r["stock"]
                row_out["shoptet_visibility"] = r["visibility"]
                writer.writerow(row_out)
                total_written += 1

                sf = row_out.get("storefront", "")
                st = row_out.get("repricing_status", "UNKNOWN")
                if sf in stats_by_sf:
                    stats_by_sf[sf][st] = stats_by_sf[sf].get(st, 0) + 1

    print("\n" + "=" * 70)
    print("SOUHRN REPRICING ANALYZY PODLE STOREFRONTU")
    print("=" * 70)
    print(f"Celkem zapsanych radku (EAN x storefront): {total_written}")
    for sf in storefronts:
        sf_stats = stats_by_sf.get(sf, {})
        summary_parts = [f"{k}: {v}" for k, v in sorted(sf_stats.items(), key=lambda x: -x[1])]
        print(f"  [{sf.upper()}] " + ", ".join(summary_parts))
    print(f"\nVystupni CSV ulozeno do: {args.output}")


if __name__ == "__main__":
    main()
