#!/usr/bin/env python3
"""
CodecScoutBot - V1

Core logic:
- Fetch listings from eBay (auctions + Buy It Now)
- Filter by device rules (iPhone 12+, etc.)
- Estimate resale price from recent sold items
- Apply profit threshold
- Send Telegram alerts

NOTE:
- You MUST fill in EBAY_APP_ID (and auth if you use Browse API),
  and TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID.
"""

import os
import time
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Dict, Any, Optional

import requests

# ========== CONFIG ==========

# eBay API basics (Finding API for active, Shopping/Buy/Browse API for sold – this is a placeholder)
EBAY_APP_ID = os.environ.get("EBAY_APP_ID", "PUT_YOUR_APP_ID_HERE")

# For real implementation with Browse API, you'll likely need OAuth.
EBAY_API_ENDPOINT_ACTIVE = "https://svcs.ebay.com/services/search/FindingService/v1"
EBAY_API_ENDPOINT_COMPLETED = "https://svcs.ebay.com/services/search/FindingService/v1"

# Telegram bot
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "PUT_YOUR_TELEGRAM_BOT_TOKEN_HERE")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "PUT_YOUR_CHAT_ID_HERE")

# General search settings
EBAY_GLOBAL_ID = "EBAY-GB"
MAX_RESULTS = 50  # per run

# Business rules
MIN_PROFIT_GBP = 50.0
MIN_BATTERY_PERCENT = 80
TIME_WINDOW_MINUTES = 90  # auctions ending within this window

# Logging setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

# ========== DATA MODELS ==========

@dataclass
class Listing:
    item_id: str
    title: str
    price: float
    currency: str
    url: str
    listing_type: str  # "Auction" or "FixedPrice"
    end_time: Optional[datetime]
    device_family: str  # "iphone", "samsung", "pixel", "ipad", "macbook", etc.
    model_info: str     # parsed model/name
    battery_percent: Optional[int]
    is_locked: bool
    is_spares_repairs: bool
    raw: Dict[str, Any]


@dataclass
class PricingEstimate:
    median_resale: float
    low_resale: float
    high_resale: float
    expected_fees: float
    estimated_profit: float


# ========== TELEGRAM ==========

def send_telegram_message(text: str) -> None:
    if "PUT_YOUR_TELEGRAM_BOT_TOKEN_HERE" in TELEGRAM_BOT_TOKEN:
        logging.warning("Telegram not configured – skipping send.")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    resp = requests.post(url, data={"chat_id": TELEGRAM_CHAT_ID, "text": text})
    if resp.status_code != 200:
        logging.error("Failed to send Telegram message: %s", resp.text)


# ========== EBAY HELPERS ==========

def ebay_find_active_apple_phones() -> List[Dict[str, Any]]:
    """
    V1: Example Finding API call for Apple iPhones.
    Later: expand with Samsung, Pixel, iPads, MacBooks, etc.
    """
    headers = {"X-EBAY-SOA-SECURITY-APPNAME": EBAY_APP_ID}
    params = {
        "OPERATION-NAME": "findItemsAdvanced",
        "SERVICE-VERSION": "1.0.0",
        "SECURITY-APPNAME": EBAY_APP_ID,
        "GLOBAL-ID": EBAY_GLOBAL_ID,
        "RESPONSE-DATA-FORMAT": "JSON",
        "REST-PAYLOAD": "true",
        "categoryId": "9355",  # Mobile Phones
        "keywords": "Apple iPhone",
        "paginationInput.entriesPerPage": str(MAX_RESULTS),
        "itemFilter(0).name": "LocatedIn",
        "itemFilter(0).value(0)": "GB",
        "itemFilter(1).name": "Condition",
        "itemFilter(1).value(0)": "3000",  # Used
    }

    resp = requests.get(EBAY_API_ENDPOINT_ACTIVE, headers=headers, params=params, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    try:
        items = data["findItemsAdvancedResponse"][0]["searchResult"][0].get("item", [])
    except (KeyError, IndexError):
        items = []
    return items


def ebay_find_completed_sales(model_query: str) -> List[Dict[str, Any]]:
    """
    Fetch recently sold items for given model string.
    This uses the same endpoint but with 'Completed' and 'SoldItemsOnly'.
    """
    headers = {"X-EBAY-SOA-SECURITY-APPNAME": EBAY_APP_ID}
    params = {
        "OPERATION-NAME": "findCompletedItems",
        "SERVICE-VERSION": "1.0.0",
        "SECURITY-APPNAME": EBAY_APP_ID,
        "GLOBAL-ID": EBAY_GLOBAL_ID,
        "RESPONSE-DATA-FORMAT": "JSON",
        "REST-PAYLOAD": "true",
        "categoryId": "9355",  # Mobile Phones
        "keywords": model_query,
        "itemFilter(0).name": "SoldItemsOnly",
        "itemFilter(0).value(0)": "true",
        "paginationInput.entriesPerPage": "50",
    }

    resp = requests.get(EBAY_API_ENDPOINT_COMPLETED, headers=headers, params=params, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    try:
        items = data["findCompletedItemsResponse"][0]["searchResult"][0].get("item", [])
    except (KeyError, IndexError):
        items = []
    return items


# ========== PARSING / FILTERING ==========

def parse_listing(raw_item: Dict[str, Any]) -> Optional[Listing]:
    """
    Convert raw eBay JSON into our Listing object and apply basic filters.
    V1: focus on iPhones; Android / Macs can be added via extra parsing functions.
    """
    item_id = raw_item.get("itemId", [""])[0]
    title = raw_item.get("title", [""])[0]
    view_url = raw_item.get("viewItemURL", [""])[0]

    selling_status = raw_item.get("sellingStatus", [{}])[0]
    current_price = float(
        selling_status.get("currentPrice", [{"__value__": "0"}])[0]["__value__"]
    )
    currency = selling_status.get("currentPrice", [{"@currencyId": "GBP"}])[0].get("@currencyId", "GBP")

    listing_info = raw_item.get("listingInfo", [{}])[0]
    listing_type = listing_info.get("listingType", [""])[0]

    # End time
    end_time_raw = listing_info.get("endTime", [""])[0]
    end_time = None
    if end_time_raw:
        try:
            end_time = datetime.fromisoformat(end_time_raw.replace("Z", "+00:00"))
        except ValueError:
            pass

    # Very basic device detection: focus on iPhone 12+ for now
    title_lower = title.lower()

    if "iphone" not in title_lower or "apple" not in title_lower:
        return None

    # Extract iPhone generation
    device_family = "iphone"
    model_info = extract_iphone_model(title_lower)
    if not model_info:
        # Unknown / too vague
        return None

    # Battery %, locks, spares/repairs
    battery_percent = extract_battery_percent(title_lower)
    is_locked = detect_locked(title_lower)
    is_spares_repairs = detect_spares_repairs(title_lower)

    return Listing(
        item_id=item_id,
        title=title,
        price=current_price,
        currency=currency,
        url=view_url,
        listing_type=listing_type,
        end_time=end_time,
        device_family=device_family,
        model_info=model_info,
        battery_percent=battery_percent,
        is_locked=is_locked,
        is_spares_repairs=is_spares_repairs,
        raw=raw_item,
    )


def extract_iphone_model(text: str) -> Optional[str]:
    """
    Find iPhone XX, ensuring XX >= 12.
    """
    import re

    match = re.search(r"iphone\s+(\d+)", text)
    if not match:
        return None
    gen = int(match.group(1))
    if gen < 12:
        return None
    return f"iPhone {gen}"


def extract_battery_percent(text: str) -> Optional[int]:
    """
    Attempt to find 'battery health 87%' style mentions.
    """
    import re

    match = re.search(r"battery health[^0-9]{0,10}(\d{2})%", text)
    if match:
        return int(match.group(1))
    # simpler fallback: any 'XX%' mention
    match2 = re.search(r"(\d{2})\s*%", text)
    if match2:
        val = int(match2.group(1))
        if 50 <= val <= 100:
            return val
    return None


def detect_locked(text: str) -> bool:
    bad_phrases = [
        "icloud locked",
        "activation locked",
        "activation lock",
        "sim locked",
        "network locked",
        "locked to ee",
        "locked to o2",
        "locked to vodafone",
        "locked to three",
        "blacklisted",
        "blocked imei",
        "barred",
    ]
    return any(p in text for p in bad_phrases)


def detect_spares_repairs(text: str) -> bool:
    bad_phrases = [
        "spares or repairs",
        "spares/repairs",
        "for parts",
        "no power",
        "won't turn on",
        "wont turn on",
        "cracked screen",
        "smashed screen",
        "broken screen",
    ]
    return any(p in text for p in bad_phrases)


def within_time_window(end_time: Optional[datetime]) -> bool:
    if not end_time:
        return False
    now = datetime.now(timezone.utc)
    delta = end_time - now
    return timedelta(minutes=0) <= delta <= timedelta(minutes=TIME_WINDOW_MINUTES)


# ========== PRICING LOGIC ==========

def estimate_resale(listing: Listing) -> Optional[PricingEstimate]:
    """
    Use completed listings for the same model to estimate resale and profit.
    """
    sold_items = ebay_find_completed_sales(listing.model_info)
    if not sold_items:
        return None

    prices = []
    for item in sold_items:
        selling_status = item.get("sellingStatus", [{}])[0]
        price_val = float(
            selling_status.get("currentPrice", [{"__value__": "0"}])[0]["__value__"]
        )
        prices.append(price_val)

    if not prices:
        return None

    prices_sorted = sorted(prices)
    n = len(prices_sorted)
    median = prices_sorted[n // 2]
    low = prices_sorted[max(0, n // 4)]
    high = prices_sorted[min(n - 1, int(n * 0.75))]

    # Approximate fees (eBay + payment + buffer)
    fee_rate = 0.14  # 14% as safe default
    fees = median * fee_rate

    estimated_profit = median - fees - listing.price

    return PricingEstimate(
        median_resale=median,
        low_resale=low,
        high_resale=high,
        expected_fees=fees,
        estimated_profit=estimated_profit,
    )


# ========== MAIN BOT LOGIC ==========

def main() -> None:
    logging.info("Codec bot run started.")

    raw_items = ebay_find_active_apple_phones()
    logging.info("Fetched %d raw items from eBay.", len(raw_items))

    candidates: List[Listing] = []
    for raw in raw_items:
        listing = parse_listing(raw)
        if not listing:
            continue

        # Filter by listing type and time window
        lt = listing.listing_type.lower()
        is_auction = "auction" in lt
        is_fixed = "fixed" in lt or "store_inventory" in lt

        if is_auction:
            if not within_time_window(listing.end_time):
                continue
        elif is_fixed:
            # Buy It Now – we allow any time; cheap ones will rise to top on profit filter
            pass
        else:
            continue

        # Condition rules
        if listing.is_spares_repairs or listing.is_locked:
            continue

        if listing.battery_percent is not None and listing.battery_percent < MIN_BATTERY_PERCENT:
            continue

        candidates.append(listing)

    logging.info("After basic filters, %d candidates remain.", len(candidates))

    for listing in candidates:
        pricing = estimate_resale(listing)
        if not pricing:
            continue

        if pricing.estimated_profit < MIN_PROFIT_GBP:
            continue

        # Build Telegram message
        now = datetime.now(timezone.utc)
        time_left_str = ""
        if listing.end_time:
            delta = listing.end_time - now
            mins = int(delta.total_seconds() // 60)
            time_left_str = f"{mins} mins left" if mins >= 0 else "ending soon"

        msg_lines = [
            "📱 *Codec Deal Found* (prototype)".replace("*", ""),  # keep plain; Telegram markdown optional
            f"Device: {listing.model_info}",
            f"Title: {listing.title}",
            f"Type: {listing.listing_type}",
            f"Current price: £{listing.price:.2f} {listing.currency}",
            f"Estimated resale (median): £{pricing.median_resale:.2f}",
            f"Profit after fees (approx): £{pricing.estimated_profit:.2f}",
        ]

        if time_left_str:
            msg_lines.append(f"Time: {time_left_str}")

        if listing.battery_percent is not None:
            msg_lines.append(f"Battery health (claimed): {listing.battery_percent}%")
        else:
            msg_lines.append("Battery health: ⚠ not stated – message seller to confirm.")

        msg_lines.append(f"Link: {listing.url}")

        msg = "\n".join(msg_lines)
        logging.info("Sending Telegram alert for %s", listing.item_id)
        send_telegram_message(msg)

    logging.info("Codec bot run complete.")


if __name__ == "__main__":
    main()