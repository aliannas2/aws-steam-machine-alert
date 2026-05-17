import os
import json
import time
import random
import hashlib
import re
from urllib.parse import urlparse
import urllib.request
import urllib.error
import boto3


DEFAULT_TARGET_URLS = [
    "https://store.steampowered.com/hardware/steammachine",
    "https://store.steampowered.com/sale/steammachine?curator_clanid=45479024",
]

# Strong indicators that Steam Machine/Controller is purchasable or reservable.
# Keep this list strict to avoid false positives from generic marketing text.
DEFAULT_POSITIVE_KEYWORDS = [
    # Direct purchase buttons
    "btn_addtocart",
    "add_to_cart",
    "add to cart",
    "add to bag",
    "buy now",
    "available for purchase",
    "purchase now",
    # Checkout flow signals
    "proceed to checkout",
    "complete checkout",
    "begin checkout",
    "continue to checkout",
    # Stock/availability status
    "in stock",
    "in stock now",
    "available for order",
    "ready to ship",
    "ships now",
    # Reservation/Preorder
    "reserve now",
    "reservation",
    "reservation_widget",
    "reservation_options",
    "reservation_package",
    "preorder",
    "pre-order",
    "pre-purchase",
    "preorder now",
    # Explicit order actions
    "order now",
    "place order",
]

# Signals that explicitly indicate item is NOT purchasable/reservable.
DEFAULT_NEGATIVE_KEYWORDS = [
    "not available for purchase in your region",
    "this item is not available for purchase",
    "not available in your region",
    "out of stock",
    "sold out",
    "localized_out_of_stock_override",
    "coming soon",  # Future availability, not current
]


def _parse_target_urls():
    raw = os.environ.get("TARGET_URLS", "").strip()
    if not raw:
        return DEFAULT_TARGET_URLS

    try:
        data = json.loads(raw)
        if isinstance(data, list):
            urls = [u.strip() for u in data if isinstance(u, str) and u.strip()]
            if urls:
                return urls
    except json.JSONDecodeError:
        pass

    # Fallback: comma-separated values.
    urls = [u.strip() for u in raw.split(",") if u.strip()]
    return urls if urls else DEFAULT_TARGET_URLS


def _parse_keywords(env_name, defaults):
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return defaults

    # Prefer JSON array to avoid escaping issues.
    if raw.startswith("["):
        try:
            data = json.loads(raw)
            parsed = [k.strip().lower() for k in data if isinstance(k, str) and k.strip()]
            return parsed if parsed else defaults
        except json.JSONDecodeError:
            return defaults

    parsed = [k.strip().lower() for k in raw.split(",") if k.strip()]
    return parsed if parsed else defaults


def _fetch_html(url, timeout=8, max_retries=2):
    """Fetch URL with realistic headers, exponential backoff, and deduplication."""

    # Realistic browser headers to avoid detection - minimal set
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Connection": "keep-alive",
        "Referer": "https://store.steampowered.com/",
    }

    for attempt in range(max_retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            response = urllib.request.urlopen(req, timeout=timeout)

            # Check for rate-limit headers
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                print(f"Rate-limit detected (Retry-After: {retry_after}s). Respecting limit.")
                # Don't cache on rate limit, let next invocation retry
                raise urllib.error.HTTPError(url, 429, "Rate Limited", {}, None)

            html = response.read().decode("utf-8", errors="ignore")
            return html

        except urllib.error.HTTPError as e:
            if e.code == 429:  # Rate limited
                backoff = (2 ** attempt) + random.uniform(0, 1)
                print(f"Rate limited. Backoff attempt {attempt + 1}/{max_retries} ({backoff:.1f}s)")
                if attempt < max_retries - 1:
                    time.sleep(min(backoff, 5))  # Cap at 5 seconds
                    continue
                raise
            elif e.code in (403, 401):
                print(f"Access denied ({e.code}). Steam may have blocked this request.")
                raise
            else:
                print(f"HTTP error {e.code}")
                raise
        except urllib.error.URLError as e:
            backoff = (2 ** attempt) + random.uniform(0, 0.5)
            print(f"Network error: {e.reason}. Retry {attempt + 1}/{max_retries}")
            if attempt < max_retries - 1:
                time.sleep(min(backoff, 3))
                continue
            raise


def _product_aliases_for_url(url):
    if not url:
        return []

    parsed = urlparse(url)
    segments = [seg for seg in parsed.path.lower().split("/") if seg]
    aliases = set()

    # Use the terminal path segment as the primary product identifier.
    if segments:
        slug = segments[-1]
        aliases.add(slug)
        aliases.add(slug.replace("-", " "))

    # Add common Steam hardware aliases.
    known_aliases = {
        "steammachine": ["steam machine", "steammachine"],
        "steamcontroller": ["steam controller", "steamcontroller"],
        "steamdeck": ["steam deck", "steamdeck"],
        "steamframe": ["steam frame", "steamframe"],
    }
    for key, values in known_aliases.items():
        if any(key in seg for seg in segments):
            aliases.update(values)

    return [a for a in aliases if a]


def _evaluate_availability(html, positive_keywords, negative_keywords, url=None):
    text = html.lower()
    # Steam pages may include escaped non-breaking spaces in embedded JSON.
    text = text.replace("\\u00a0", " ").replace("\u00a0", " ")
    text = " ".join(text.split())
    product_aliases = _product_aliases_for_url(url)

    def _has_product_context(candidate_text, start_idx, end_idx, window_size=350):
        if not product_aliases:
            return True
        start = max(0, start_idx - window_size)
        end = min(len(candidate_text), end_idx + window_size)
        window = candidate_text[start:end]
        return any(alias in window for alias in product_aliases)

    # Treat "buy now" as contextual to avoid false positives from lower-page tile links.
    def _has_contextual_buy_now(candidate_text):
        if "buy now" not in candidate_text:
            return False

        window_size = 300
        for match in re.finditer(r"buy now", candidate_text):
            start = max(0, match.start() - window_size)
            end = min(len(candidate_text), match.end() + window_size)
            window = candidate_text[start:end]

            has_price = bool(re.search(r"(?:\$\s*\d{1,4}|\busd\b|\bprice\b)", window))
            has_purchase_context = bool(
                re.search(
                    (
                        r"(reserve now|reservation|reservation_widget|reservation_options|"
                        r"reservation_package|reservationbuynow|purchase section|"
                        r"btn_addtocart|add[_ ]to[_ ]cart|docbuybtn|bbcode_price_final|"
                        r"bbcode_price_box|whilesupplylastaddtocartbuynow)"
                    ),
                    window,
                )
            )

            has_product_context = _has_product_context(
                candidate_text,
                match.start(),
                match.end(),
            )

            if (has_price or has_purchase_context) and has_product_context:
                return True

        return False

    context_sensitive_keywords = {
        "btn_addtocart",
        "add_to_cart",
        "add to cart",
        "purchase now",
        "order now",
        "place order",
    }

    positive_hits = []
    for keyword in positive_keywords:
        if keyword == "buy now":
            continue

        if keyword not in text:
            continue

        if keyword in context_sensitive_keywords:
            has_contextual_occurrence = False
            for match in re.finditer(re.escape(keyword), text):
                if _has_product_context(text, match.start(), match.end()):
                    has_contextual_occurrence = True
                    break
            if has_contextual_occurrence:
                positive_hits.append(keyword)
            continue

        positive_hits.append(keyword)

    if "buy now" in positive_keywords and _has_contextual_buy_now(text):
        positive_hits.append("buy now")

    negative_hits = [k for k in negative_keywords if k in text]

    # Require at least one strict positive and no negative blockers.
    available = bool(positive_hits) and not bool(negative_hits)
    return available, positive_hits, negative_hits


def _notification_allowed(table_name, monitor_id, cooldown_minutes):
    if not table_name:
        return True

    ddb = boto3.client("dynamodb")
    now = int(time.time())
    cooldown_seconds = max(cooldown_minutes, 0) * 60

    try:
        resp = ddb.get_item(
            TableName=table_name,
            Key={"monitor_id": {"S": monitor_id}},
            ConsistentRead=True,
        )
        item = resp.get("Item")
        if item and "last_notified_epoch" in item:
            last = int(item["last_notified_epoch"]["N"])
            if cooldown_seconds > 0 and (now - last) < cooldown_seconds:
                return False

        ddb.put_item(
            TableName=table_name,
            Item={
                "monitor_id": {"S": monitor_id},
                "last_notified_epoch": {"N": str(now)},
                "updated_at": {"S": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))},
            },
        )
        return True
    except Exception as e:
        print(f"DynamoDB state check failed, allowing alert for safety: {e}")
        return True


def lambda_handler(event, context):
    event = event or {}
    sns_arn = os.environ.get("SNS_TOPIC_ARN")
    state_table = os.environ.get("ALERT_STATE_TABLE", "").strip()
    cooldown_minutes = int(os.environ.get("ALERT_SUPPRESSION_MINUTES", "30"))
    monitor_id = str(event.get("monitor_id") or os.environ.get("MONITOR_ID", "steam-machine-availability"))

    event_urls = event.get("target_urls")
    event_positive = event.get("positive_keywords")
    event_negative = event.get("negative_keywords")

    urls = (
        [u.strip() for u in event_urls if isinstance(u, str) and u.strip()]
        if isinstance(event_urls, list)
        else _parse_target_urls()
    )
    positive_keywords = (
        [k.strip().lower() for k in event_positive if isinstance(k, str) and k.strip()]
        if isinstance(event_positive, list)
        else _parse_keywords("POSITIVE_KEYWORDS", DEFAULT_POSITIVE_KEYWORDS)
    )
    negative_keywords = (
        [k.strip().lower() for k in event_negative if isinstance(k, str) and k.strip()]
        if isinstance(event_negative, list)
        else _parse_keywords("NEGATIVE_KEYWORDS", DEFAULT_NEGATIVE_KEYWORDS)
    )

    results = []
    errors = []

    for url in urls:
        try:
            html = _fetch_html(url)
            available, positive_hits, negative_hits = _evaluate_availability(
                html,
                positive_keywords,
                negative_keywords,
                url=url,
            )
            results.append(
                {
                    "url": url,
                    "available": available,
                    "positive_hits": positive_hits,
                    "negative_hits": negative_hits,
                }
            )
        except urllib.error.URLError as e:
            errors.append({"url": url, "error": str(e)})
        except Exception as e:
            errors.append({"url": url, "error": str(e)})

    available_pages = [r for r in results if r["available"]]

    if available_pages:
        allowed = _notification_allowed(
            table_name=state_table,
            monitor_id=monitor_id,
            cooldown_minutes=cooldown_minutes,
        )

        if allowed:
            sns = boto3.client("sns")
            lines = []
            for page in available_pages:
                lines.append(f"- {page['url']}")
                lines.append(f"  matched: {', '.join(page['positive_hits'][:6])}")

            message = (
                "Steam Machine may be available now.\n\n"
                "Matched pages:\n"
                + "\n".join(lines)
                + "\n\n"
                "Action: Open links immediately and complete checkout."
            )

            sns.publish(
                TopicArn=sns_arn,
                Message=message,
                Subject="STEAM MACHINE ALERT",
            )
            print("Alert triggered and sent.")
            return {
                "status": "alert_sent",
                "matched_count": len(available_pages),
                "results": results,
                "errors": errors,
            }

        print("Availability detected but in suppression window; alert skipped.")
        return {
            "status": "suppressed",
            "matched_count": len(available_pages),
            "results": results,
            "errors": errors,
        }

    if results:
        print("Checked all pages. No availability signal yet.")
        return {"status": "out_of_stock", "results": results, "errors": errors}

    print("All checks failed.")
    return {"status": "error", "results": results, "errors": errors}