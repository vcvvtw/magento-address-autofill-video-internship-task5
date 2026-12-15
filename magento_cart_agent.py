"""Browser-Use + Playwright CDP agent for Magento add-to-cart and checkout capture."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import socket
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from browser_use import Agent, Browser, ChatAnthropic, ChatBrowserUse, ChatGoogle, ChatOpenAI, Tools
from dotenv import load_dotenv
from playwright.async_api import Page, async_playwright

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("magento_cart_agent")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)

STEALTH_INIT_JS = """
(() => {
  Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
  Object.defineProperty(navigator, 'languages', { get: () => ['de-DE', 'de', 'en-US', 'en'] });
  Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
  if (!window.chrome) {
    window.chrome = { runtime: {} };
  }
  const origQuery = window.navigator.permissions && window.navigator.permissions.query;
  if (origQuery) {
    window.navigator.permissions.query = (params) => (
      params && params.name === 'notifications'
        ? Promise.resolve({ state: Notification.permission })
        : origQuery(params)
    );
  }
})();
"""

CART_EVAL_JS = """
(() => {
  try {
    const raw = window.localStorage.getItem('mage-cache-storage');
    if (raw == null) return { found: false };
    const data = JSON.parse(raw);
    return { found: true, cart: (data && data.cart) ? data.cart : null };
  } catch (err) {
    return { found: false, error: String(err) };
  }
})()
"""

PAGE_SIGNALS_JS = """
(() => {
  const html = document.documentElement ? document.documentElement.innerHTML : '';
  const lower = html.toLowerCase();
  const title = document.title || '';
  const keys = [];
  try {
    for (let i = 0; i < window.localStorage.length; i++) {
      keys.push(window.localStorage.key(i) || '');
    }
  } catch (e) {}

  let navStatus = null;
  try {
    const navEntries = performance.getEntriesByType('navigation');
    if (navEntries && navEntries.length && typeof navEntries[0].responseStatus === 'number') {
      navStatus = navEntries[0].responseStatus;
    }
  } catch (e) {}

  const cloudflareMarkers = [];
  if (/just a moment|attention required|one more step|nur einen moment|einen moment bitte|sicherheitsprüfung|security check/i.test(title)) {
    cloudflareMarkers.push('title:' + title.trim());
  }
  if (document.querySelector('#challenge-form, #challenge-running, .cf-turnstile, [name="cf-turnstile-response"], .cf-error-details')) {
    cloudflareMarkers.push('challenge_dom');
  }
  if (
    lower.includes('cdn-cgi/challenge-platform') ||
    lower.includes('cf_chl_opt') ||
    lower.includes('sorry, you have been blocked') ||
    lower.includes('cloudflare ray id')
  ) {
    cloudflareMarkers.push('challenge_script');
  }
  if ((navStatus === 403 || navStatus === 503) && (lower.includes('cloudflare') || lower.includes('cf-ray'))) {
    cloudflareMarkers.push('http_' + navStatus + '_cloudflare');
  }

  let platform = null;
  if (
    keys.includes('mage-cache-storage') ||
    lower.includes('magento_ui') ||
    lower.includes('requirejs-config') ||
    lower.includes('mage/cookies') ||
    lower.includes('data-mage-init') ||
    lower.includes('text/x-magento-init') ||
    typeof window.hyva !== 'undefined' ||
    (lower.includes('/static/version') && lower.includes('/frontend/'))
  ) {
    platform = 'magento';
  } else if (
    typeof window.Shopify !== 'undefined' ||
    keys.some((k) => k.startsWith('shopify:')) ||
    lower.includes('cdn.shopify.com') ||
    lower.includes('powered by shopify') ||
    lower.includes('/cart.js')
  ) {
    platform = 'shopify';
  } else if (
    lower.includes('/wp-content/') &&
    (lower.includes('woocommerce') || lower.includes('/wp-json/'))
  ) {
    platform = 'woocommerce';
  } else if (
    typeof window.shopware !== 'undefined' ||
    typeof window.Shopware !== 'undefined' ||
    lower.includes('window.shopware') ||
    lower.includes('sw-cms-') ||
    lower.includes('shopware-storefront') ||
    Boolean(document.querySelector('meta[name="generator"][content*="Shopware" i]'))
  ) {
    platform = 'shopware';
  } else if (
    lower.includes('jtl-') ||
    lower.includes('jtl-shop')
  ) {
    platform = 'jtl';
  }

  const isCartOnlyPath = new RegExp('/checkout/cart(?:/|$)', 'i').test(window.location.pathname);
  const hasDeliveryForm = Boolean(
    document.querySelector(
      '#checkout-step-shipping, #co-shipping-form, #shipping-new-address-form, ' +
      '.checkout-shipping-address, form[data-role="email-with-possible-login"], ' +
      '#hyva-checkout-main, input[name="street[0]"], input[name="street.0"], ' +
      'input[name="shipping_address[street]"], input[autocomplete="shipping street-address"]'
    ) ||
    (!isCartOnlyPath && document.querySelector('input[name*="street" i]') && document.querySelector('input[name*="postcode" i], input[name*="zip" i], input[name*="city" i]'))
  );

  return {
    url: window.location.href,
    title: title,
    nav_status: navStatus,
    platform: platform,
    cloudflare_markers: cloudflareMarkers,
    has_delivery_form: hasDeliveryForm,
  };
})()
"""

SCROLL_DELIVERY_FORM_JS = """
(() => {
  const selectors = [
    '#checkout-step-shipping',
    '#hyva-checkout-main',
    '#shipping',
    'form[data-role="email-with-possible-login"]',
    '#co-shipping-form',
    '.checkout-shipping-address',
    '#shipping-new-address-form',
    '#customer-email',
    'input[name="street[0]"]',
    'input[name="street.0"]',
    'input[name*="street" i]',
    'input[name="postcode"]'
  ];
  let bestTop = null;
  for (const sel of selectors) {
    for (const el of document.querySelectorAll(sel)) {
      const rect = el.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0) {
        const absTop = rect.top + window.scrollY;
        if (bestTop === null || absTop < bestTop) {
          bestTop = absTop;
        }
      }
    }
  }
  if (bestTop !== null) {
    window.scrollTo({ top: Math.max(0, bestTop - 100), behavior: 'instant' });
    return true;
  }
  return false;
})()
"""

_ACTIVE_CDP_URL: str | None = None
_CURRENT_TARGET_URL: str | None = None
_PREVIOUS_TARGET_URLS: tuple[str, ...] = ()


def ensure_httpx2_brotli_compat() -> None:
    """Fix httpx2 BrotliDecoder when Brotli < 1.2 rejects output_buffer_limit."""
    try:
        import brotli
        import httpx2._decoders as decoders
    except ImportError:
        return
    decompressor = brotli.Decompressor()
    if hasattr(decompressor, "decompress") or not hasattr(decompressor, "process"):
        return
    try:
        decompressor.process(b"", output_buffer_limit=1)
        return
    except TypeError:
        pass

    def _compat_decode(self: Any, data: bytes):
        if not data:
            return
        self.seen_data = True
        try:
            chunk = self._decompress(data)
            if chunk:
                yield chunk
        except brotli.error as exc:
            raise decoders.DecodingError(str(exc)) from exc

    decoders.BrotliDecoder.decode = _compat_decode


def set_runtime_context(
    cdp_url: str | None,
    target_url: str | None,
    previous_urls: list[str] | tuple[str, ...] | None = None,
) -> None:
    """Update module-level CDP endpoint and target URL used by custom tools."""
    global _ACTIVE_CDP_URL, _CURRENT_TARGET_URL, _PREVIOUS_TARGET_URLS
    _ACTIVE_CDP_URL = cdp_url
    _CURRENT_TARGET_URL = target_url
    _PREVIOUS_TARGET_URLS = tuple(previous_urls or ())


def normalize_url(url: str) -> str:
    cleaned = url.strip()
    if not cleaned:
        return ""
    if cleaned.startswith("//"):
        return f"https:{cleaned}"
    return cleaned if "://" in cleaned else "https://" + cleaned.lstrip("/")


def load_urls(path: str | Path) -> list[str]:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"URLs file not found: {p}")
    urls: list[str] = []
    for raw_line in p.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        urls.append(normalize_url(line))
    return urls


def _strip_www(host: str | None) -> str:
    if not host:
        return ""
    lowered = host.strip().lower().rstrip(".")
    return lowered[4:] if lowered.startswith("www.") else lowered


def hosts_match(page_url: str, target_url: str | None) -> bool:
    """Compare hosts across subdomains and optional www. prefix."""
    if not page_url or not target_url:
        return False
    p_parsed = urlparse(page_url)
    t_parsed = urlparse(target_url)
    if p_parsed.scheme not in ("http", "https"):
        return False
    page_host = _strip_www(p_parsed.hostname)
    target_host = _strip_www(t_parsed.hostname)
    if not page_host or not target_host:
        return False
    return (
        page_host == target_host
        or page_host.endswith("." + target_host)
        or target_host.endswith("." + page_host)
    )


def parse_proxy(proxy_url: str | None) -> dict[str, str] | None:
    if not proxy_url or not proxy_url.strip():
        return None
    raw = proxy_url.strip()
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urlparse(raw)
    if not parsed.hostname:
        raise ValueError(f"Invalid proxy URL: {proxy_url!r}")
    host_part = parsed.netloc.rsplit("@", 1)[-1]
    proxy: dict[str, str] = {"server": f"{parsed.scheme}://{host_part}"}
    if parsed.username is not None:
        proxy["username"] = parsed.username
    if parsed.password is not None:
        proxy["password"] = parsed.password
    return proxy


def load_cookies(cookies_path: str | Path | None) -> list[dict[str, Any]]:
    if not cookies_path:
        return []
    raw_data = json.loads(Path(cookies_path).read_text(encoding="utf-8"))
    if isinstance(raw_data, dict):
        items = raw_data.get("cookies") or []
    elif isinstance(raw_data, list):
        items = raw_data
    else:
        raise ValueError("Cookies JSON must be a list or an object with a 'cookies' array")

    normalized: list[dict[str, Any]] = []
    valid_same_site = {"Strict", "Lax", "None"}
    allowed_fields = ("name", "value", "url", "domain", "path", "expires", "httpOnly", "secure", "sameSite")
    for cookie in items:
        if not isinstance(cookie, dict) or not cookie.get("name"):
            continue
        entry: dict[str, Any] = {}
        for key in allowed_fields:
            if key in cookie and cookie[key] is not None:
                entry[key] = cookie[key]
        if "expires" not in entry and cookie.get("expirationDate") is not None:
            try:
                exp = float(cookie["expirationDate"])
                if exp > 0:
                    entry["expires"] = exp
            except (TypeError, ValueError):
                pass
        ss = entry.get("sameSite")
        if isinstance(ss, str):
            ss_low = ss.strip().lower()
            if ss_low == "no_restriction":
                entry["sameSite"] = "None"
            else:
                cap = ss_low.capitalize()
                if cap in valid_same_site:
                    entry["sameSite"] = cap
                else:
                    entry.pop("sameSite", None)
        normalized.append(entry)
    return normalized


def _parse_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _parse_subtotal(cart: dict[str, Any]) -> Any:
    val = cart.get("subtotalAmount")
    if val is not None:
        try:
            return round(float(val), 2)
        except (TypeError, ValueError):
            pass
    raw_sub = cart.get("subtotal")
    if isinstance(raw_sub, (int, float)):
        return round(float(raw_sub), 2)
    return raw_sub


def normalize_magento_cart(raw_eval: Any, page_url: str | None = None) -> dict[str, Any]:
    if not isinstance(raw_eval, dict) or not raw_eval.get("found"):
        res: dict[str, Any] = {
            "in_cart": False,
            "summary_count": 0,
            "items_count": 0,
            "subtotal": None,
            "skus": [],
            "found": False,
        }
        if page_url:
            res["page_url"] = page_url
        return res

    cart = raw_eval.get("cart")
    if not isinstance(cart, dict):
        cart = {}
    items = cart.get("items")
    if not isinstance(items, list):
        items = []
    summary_count = _parse_int(cart.get("summary_count"), 0)
    items_count = len(items)
    skus: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        sku = item.get("product_sku") or item.get("sku")
        if sku is not None and str(sku).strip():
            skus.append(str(sku).strip())

    in_cart = summary_count > 0 or items_count > 0
    result: dict[str, Any] = {
        "in_cart": in_cart,
        "summary_count": summary_count,
        "items_count": items_count,
        "subtotal": _parse_subtotal(cart),
        "skus": skus,
        "found": True,
    }
    if page_url:
        result["page_url"] = page_url
    return result


def _select_target_pages(
    pages: list[Page],
    target_url: str | None,
    previous_urls: list[str] | tuple[str, ...] | None = None,
) -> tuple[list[Page], bool]:
    """Return pages matching target_url, or non-stale HTTP pages after cross-domain redirect."""
    scoped = [p for p in pages if hosts_match(p.url, target_url)]
    if scoped:
        return scoped, False
    prev = [u for u in (previous_urls or ()) if u and not hosts_match(u, target_url)]
    fallback = [
        p
        for p in pages
        if urlparse(p.url).scheme in ("http", "https")
        and not any(hosts_match(p.url, u) for u in prev)
    ]
    return fallback, bool(fallback)


async def _read_cart_from_pages(
    pages: list[Page],
    target_url: str | None,
    previous_urls: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    scoped, _ = _select_target_pages(pages, target_url, previous_urls=previous_urls)
    best = normalize_magento_cart({"found": False})
    for page in scoped:
        try:
            raw_eval = await page.evaluate(CART_EVAL_JS)
        except Exception:
            continue
        candidate = normalize_magento_cart(raw_eval, page_url=page.url)
        if candidate["in_cart"]:
            return candidate
        if candidate["found"] and not best["found"]:
            best = candidate
    return best


async def read_magento_cart_over_cdp(
    cdp_url: str,
    target_url: str | None,
    previous_urls: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Connect over CDP and read Magento cart state scoped to target_url's host."""
    async with async_playwright() as p:
        cdp_browser = await p.chromium.connect_over_cdp(cdp_url)
        try:
            pages = [page for ctx in cdp_browser.contexts for page in ctx.pages]
            return await _read_cart_from_pages(pages, target_url, previous_urls=previous_urls)
        finally:
            await cdp_browser.close()


tools = Tools()


@tools.action(
    "Verify the Magento shopping cart. Reads the 'mage-cache-storage' key from the "
    "page's localStorage and reports whether an item is actually in the cart. Call this "
    "after clicking 'Add to Cart' to confirm the item landed in the cart. Returns JSON "
    "with 'in_cart', 'summary_count', 'items_count', 'subtotal' and 'skus'."
)
async def verify_magento_cart() -> str:
    if not _ACTIVE_CDP_URL:
        return json.dumps(
            {
                "in_cart": False,
                "summary_count": 0,
                "items_count": 0,
                "subtotal": None,
                "skus": [],
                "found": False,
                "error": "CDP endpoint is not initialized",
            }
        )
    try:
        data = await read_magento_cart_over_cdp(
            _ACTIVE_CDP_URL,
            _CURRENT_TARGET_URL,
            previous_urls=_PREVIOUS_TARGET_URLS,
        )
        return json.dumps(data, ensure_ascii=False)
    except Exception as exc:
        return json.dumps(
            {
                "in_cart": False,
                "summary_count": 0,
                "items_count": 0,
                "subtotal": None,
                "skus": [],
                "found": False,
                "error": f"{type(exc).__name__}: {exc}",
            },
            ensure_ascii=False,
        )


def build_task_prompt(url: str) -> str:
    return (
        f"Visit {url} and add one in-stock product to the shopping cart, verify the Magento cart, "
        "and navigate to the checkout delivery address form without submitting personal data.\n\n"
        "Follow these steps strictly in order:\n"
        f"1. Detect & inspect: Always start by navigating directly to {url!r} (e.g. goto_url({url!r})) "
        "and inspecting what loads. "
        "Check whether Cloudflare protection is blocking the page (page title 'Just a moment...' or "
        "'Attention Required', a CAPTCHA / Turnstile widget, #challenge-form / #challenge-running, __cf_bm "
        "challenge cookie, or HTTP 403 from Cloudflare). Do NOT confuse a normal HTTP 200 shop behind Cloudflare CDN "
        "(such as Shopify) with a Cloudflare block. If Cloudflare genuinely blocks access with a challenge or 403, "
        "immediately finish with success=false and report 'blocked by Cloudflare: <marker>' — do not retry endlessly "
        "and never attempt to bypass or solve a CAPTCHA.\n"
        "Also determine the shop platform (Magento vs Shopify, WooCommerce, Shopware, JTL, etc.) from DOM/JS globals "
        "and the kind of page you landed on (homepage, category grid, product page, search, CMS, cart, or error page). "
        "If the shop is clearly NOT Magento, call verify_magento_cart once to confirm mage-cache-storage is absent, "
        "then report the detected platform as a platform mismatch and finish with success=false (do not waste steps on non-Magento checkout).\n"
        "2. Overlays: Dismiss any cookie banners, consent managers (Usercentrics, CookieFirst, eRecht24, Cookiebot; "
        "note Usercentrics often uses a shadow root), newsletter popups, age/region gates, or chat widgets. Prefer "
        "'Accept all' / 'Alle akzeptieren' / 'Alles akzeptieren'. Re-check after each navigation because banners may "
        "reappear. If a hard CAPTCHA or mandatory login wall blocks progress, report it as a blocker and finish.\n"
        "3. Add to cart: On a Magento shop, if on a homepage or category listing, open a simple in-stock product page first. On the "
        "product page, select any required options (size, color, pack, etc.) and click 'Add to Cart' / "
        "'In den Warenkorb'. Wait ~2 seconds for async cart updates before re-clicking so you do not add duplicate quantities.\n"
        "4. Verify: Call verify_magento_cart as a tool / function call, NOT as Python code. "
        "If the shop is Magento, only proceed to checkout after verify_magento_cart returns in_cart=true "
        "(if still false, check required options/error messages on the page, fix once, and re-verify). "
        "If the platform is NOT Magento (e.g. Shopify, WooCommerce, Shopware, JTL), verify_magento_cart will "
        "legitimately return in_cart=false because mage-cache-storage does not exist: report the detected "
        "platform honestly (platform mismatch) and finish with success=false instead of fabricating a Magento cart.\n"
        "5. Checkout: Once verify_magento_cart confirms in_cart=true, open the shopping cart and click "
        "'Proceed to Checkout' / 'Zur Kasse' / 'Checkout' / 'Kasse'. If a login or guest-checkout choice appears, "
        "choose Guest Checkout ('Als Gast bestellen' / 'Continue as guest' / 'Ohne Registrierung'). Reach the step showing the delivery / "
        "shipping address form (email, name, street, ZIP/postcode, city, country, phone). Do NOT fill out or submit "
        "the form. Scroll the delivery address form cleanly into view, leave the browser on that checkout page, and "
        "finish with success=true.\n\n"
        "In your final response, summarize concisely as JSON: "
        '{"platform": "...", "cloudflare": false, "cloudflare_marker": null, '
        '"page_type": "...", "checkout_reached": true/false, "notes": "..."}.'
    )


def score_checkout_candidate(page_url: str, target_url: str, has_delivery_form: bool = False) -> int:
    if not hosts_match(page_url, target_url):
        return -1
    lower = page_url.lower()
    score = 0
    if any(tok in lower for tok in ("checkout", "onepage", "kasse", "cassa")):
        score += 10
        if "/checkout/cart" not in lower and not lower.rstrip("/").endswith("/cart"):
            score += 5
    if has_delivery_form:
        score += 15
    return score


def make_screenshot_filename(index: int, url: str) -> str:
    host = urlparse(url).hostname or "site"
    safe_host = re.sub(r"[^a-zA-Z0-9._-]+", "_", host.strip(". ")).strip(". ") or "site"
    return f"{index:02d}_{safe_host}.png"


def parse_agent_summary(final_text: str | None) -> dict[str, Any]:
    if not final_text:
        return {}
    cleaned = final_text.strip()
    try:
        data = json.loads(cleaned)
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(cleaned):
        if ch != "{":
            continue
        try:
            data, _ = decoder.raw_decode(cleaned[idx:])
            if isinstance(data, dict):
                return data
        except ValueError:
            continue
    return {}


def _is_port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    """Check whether a local TCP port is occupied or cannot be bound."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, port))
            return False
        except OSError:
            return True


def _find_free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def resolve_cdp_port(requested_port: int, *, force_free: bool = False) -> int:
    """Return requested_port if available, or an ephemeral free localhost port."""
    if requested_port <= 0 or force_free:
        return _find_free_port()
    if _is_port_in_use(requested_port):
        fallback = _find_free_port()
        log.warning("CDP port %d is already in use; using free port %d instead", requested_port, fallback)
        return fallback
    return requested_port


def is_cdp_alive(cdp_url: str | None, timeout_s: float = 1.5) -> bool:
    if not cdp_url:
        return False
    try:
        with urllib.request.urlopen(f"{cdp_url.rstrip('/')}/json/version", timeout=timeout_s) as resp:
            return resp.status == 200
    except Exception:
        return False


async def _wait_for_cdp(port: int, timeout_s: float = 30.0) -> str:
    cdp_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + timeout_s
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{cdp_url}/json/version", timeout=1.5) as resp:
                if resp.status == 200:
                    return cdp_url
        except Exception as exc:
            last_err = exc
        await asyncio.sleep(0.25)
    raise RuntimeError(f"Chromium CDP endpoint at {cdp_url} did not become ready: {last_err}")


async def inspect_site_over_cdp(
    cdp_url: str,
    target_url: str,
    screenshot_path: Path | None = None,
    previous_urls: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Independently inspect tabs, cart, Cloudflare/platform markers, and capture checkout screenshot."""
    async with async_playwright() as p:
        cdp_browser = await p.chromium.connect_over_cdp(cdp_url)
        try:
            pages = [page for ctx in cdp_browser.contexts for page in ctx.pages]
            scoped_pages, redirected = _select_target_pages(pages, target_url, previous_urls=previous_urls)
            eval_target = scoped_pages[0].url if (redirected and scoped_pages) else target_url

            cart = await _read_cart_from_pages(scoped_pages, eval_target)

            cookie_urls = list(dict.fromkeys([target_url, *[pg.url for pg in scoped_pages if pg.url.startswith("http")]]))
            cookies: list[dict[str, Any]] = []
            for ctx in cdp_browser.contexts:
                try:
                    cookies.extend(await ctx.cookies(cookie_urls))
                except Exception:
                    pass

            detected_platform: str | None = None
            cloudflare_markers: list[str] = []
            best_checkout_page: Page | None = None
            best_checkout_score = -1

            for page in scoped_pages:
                try:
                    sig = await page.evaluate(PAGE_SIGNALS_JS)
                except Exception:
                    continue
                if isinstance(sig, dict):
                    if not detected_platform and sig.get("platform"):
                        detected_platform = str(sig["platform"]).lower()
                    for marker in sig.get("cloudflare_markers") or []:
                        if marker not in cloudflare_markers:
                            cloudflare_markers.append(marker)
                    cand_score = score_checkout_candidate(
                        sig.get("url") or page.url,
                        page.url if redirected else target_url,
                        has_delivery_form=bool(sig.get("has_delivery_form")),
                    )
                    if cand_score > best_checkout_score:
                        best_checkout_score = cand_score
                        best_checkout_page = page

            cf_cookie_names = [
                c.get("name")
                for c in cookies
                if c.get("name") in ("__cf_bm", "cf_clearance")
            ]
            if cf_cookie_names and cloudflare_markers:
                for cname in cf_cookie_names:
                    m = f"cookie:{cname}"
                    if m not in cloudflare_markers:
                        cloudflare_markers.append(m)

            if cart["in_cart"] and not detected_platform:
                detected_platform = "magento"

            saved_screenshot: str | None = None
            checkout_reached = False
            if cart["in_cart"] and best_checkout_page is not None:
                url_lower = best_checkout_page.url.lower()
                is_checkout_url = any(k in url_lower for k in ("checkout", "onepage", "kasse", "cassa"))
                has_form = best_checkout_score >= 15
                if is_checkout_url or has_form:
                    checkout_reached = ("/checkout/cart" not in url_lower) or has_form
                    if screenshot_path is not None:
                        screenshot_path.parent.mkdir(parents=True, exist_ok=True)
                        try:
                            await best_checkout_page.bring_to_front()
                            await best_checkout_page.evaluate(SCROLL_DELIVERY_FORM_JS)
                            await asyncio.sleep(0.4)
                        except Exception:
                            pass
                        try:
                            await best_checkout_page.screenshot(
                                path=str(screenshot_path),
                                timeout=15000,
                                animations="disabled",
                            )
                            saved_screenshot = str(screenshot_path)
                        except Exception as exc:
                            log.warning("Checkout screenshot capture failed for %s: %s", target_url, exc)

            return {
                "cart": cart,
                "platform": detected_platform,
                "cloudflare_markers": cloudflare_markers,
                "checkout_reached": checkout_reached,
                "screenshot": saved_screenshot,
            }
        finally:
            await cdp_browser.close()


def _detect_llm_provider(choice: str) -> str:
    if choice != "auto":
        return choice
    if os.environ.get("DEEPSEEK_API_KEY", "").strip():
        return "deepseek"
    if os.environ.get("BROWSER_USE_API_KEY", "").strip():
        return "browser-use"
    if os.environ.get("OPENAI_API_KEY", "").strip():
        return "openai"
    if os.environ.get("ANTHROPIC_API_KEY", "").strip():
        return "anthropic"
    if os.environ.get("GOOGLE_API_KEY", "").strip() or os.environ.get("GEMINI_API_KEY", "").strip():
        return "google"
    raise ValueError(
        "No LLM API key found. Set DEEPSEEK_API_KEY (or another provider key) in environment or .env."
    )


def build_llm(choice: str, model_override: str | None, api_key: str | None) -> tuple[Any, str]:
    provider = _detect_llm_provider(choice)

    if api_key:
        env_map = {
            "deepseek": "DEEPSEEK_API_KEY",
            "openai": "OPENAI_API_KEY",
            "anthropic": "ANTHROPIC_API_KEY",
            "google": "GOOGLE_API_KEY",
            "browser-use": "BROWSER_USE_API_KEY",
        }
        os.environ[env_map[provider]] = api_key.strip()

    if provider == "deepseek":
        if not os.environ.get("DEEPSEEK_API_KEY", "").strip():
            raise ValueError("DEEPSEEK_API_KEY is required when using DeepSeek")
        model_name = model_override or "deepseek:deepseek-flash"
        if ":" not in model_name:
            model_name = f"deepseek:{model_name}"
        return model_name, provider

    if provider == "openai":
        return ChatOpenAI(model_override or "gpt-4o", api_key=api_key), provider
    if provider == "anthropic":
        return ChatAnthropic(model_override or "claude-sonnet-4-5", api_key=api_key), provider
    if provider == "google":
        return ChatGoogle(model_override or "gemini-2.5-flash", api_key=api_key), provider
    return ChatBrowserUse(model_override or "bu-4.0", api_key=api_key), provider


_UNKNOWN_PLATFORM_VALUES = frozenset(
    {"", "none", "null", "n/a", "na", "unknown", "undetected", "error", "timeout", "unavailable", "failed", "cloudflare"}
)
_KNOWN_PLATFORMS = (
    "shopify",
    "woocommerce",
    "shopware",
    "prestashop",
    "jtl",
    "oxid",
    "opencart",
    "bigcommerce",
    "spryker",
    "typo3",
    "wix",
    "squarespace",
)


def normalize_platform(raw: Any) -> str | None:
    if not raw:
        return None
    lower = " ".join(str(raw).strip().lower().split())
    if lower in _UNKNOWN_PLATFORM_VALUES:
        return None
    if "magento" in lower or "adobe commerce" in lower:
        return "magento"
    for candidate in _KNOWN_PLATFORMS:
        if re.search(rf"\b{re.escape(candidate)}\b", lower) or f"{candidate}-" in lower:
            return candidate
    if any(tok in lower for tok in ("error", "crash", "unknown", "failed", "refused", "gone")):
        return None
    return lower[:40] if len(lower) <= 40 else None


def _is_browser_connection_error(agent_error: str | None, final_result: str | None = None) -> bool:
    combined = f"{agent_error or ''}\n{final_result or ''}".lower()
    markers = (
        "the browser is gone",
        "browserconnectionlost",
        "winerror 1225",
        "cdp ws handshake failed",
        "connection refused",
        "econnrefused",
        "browser has been closed",
        "target page, context or browser has been closed",
    )
    return any(m in combined for m in markers)


def _parse_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return False


def classify_url_outcome(
    *,
    agent_status: str,
    agent_success: bool | None,
    agent_error: str | None,
    final_result: str | None,
    inspection: dict[str, Any],
) -> tuple[str, str | None, bool, str | None]:
    """Return (status, platform, cloudflare_blocked, cloudflare_marker) from ground truth + agent output."""
    summary = parse_agent_summary(final_result)
    text_lower = (final_result or "").lower()

    inspected_platform = normalize_platform(inspection.get("platform"))
    summary_platform = normalize_platform(summary.get("platform"))
    platform = inspected_platform or summary_platform

    cf_markers = list(inspection.get("cloudflare_markers") or [])
    if "cloudflare" in summary:
        agent_cf = _parse_bool_flag(summary.get("cloudflare"))
    else:
        agent_cf = bool(
            re.search(
                r"\b(?:blocked\s+by\s+cloudflare|cloudflare\s+(?:challenge|block|captcha|403|503|turnstile)|"
                r"just\s+a\s+moment|attention\s+required|nur\s+einen\s+moment|einen\s+moment\s+bitte|"
                r"sicherheitsüberprüfung)\b",
                text_lower,
            )
        )
    agent_cf_marker = summary.get("cloudflare_marker")
    if agent_cf and not cf_markers:
        cf_markers.append(str(agent_cf_marker or "reported_by_agent"))

    cart_ok = bool((inspection.get("cart") or {}).get("in_cart"))
    if cart_ok:
        if inspection.get("screenshot") and inspection.get("checkout_reached"):
            return "ok", platform or "magento", False, None
        return "ok_no_checkout", platform or "magento", False, None

    if cf_markers:
        return "blocked_cloudflare", platform, True, "; ".join(cf_markers)

    blocker_text = re.sub(r"\b(?:no|without|kein|ohne)\s+captcha\b", " ", text_lower)
    if agent_success is False and re.search(
        r"\b(?:captcha\s+(?:block|wall|challenge|present)|login\s+wall|sign\s+in\s+required|access\s+denied)\b",
        blocker_text,
    ):
        return "blocked", platform, False, None

    if inspected_platform is None and _is_browser_connection_error(agent_error, final_result):
        return "failed", platform, False, None

    if platform and platform != "magento":
        return "platform_mismatch", platform, False, None

    if agent_status in ("error", "timeout", "max_steps") or agent_error:
        return "failed", platform, False, None

    return "failed", platform, False, None


def fetch_deepseek_balance(api_key: str | None = None) -> dict[str, Any]:
    """Query DeepSeek /user/balance without consuming LLM tokens."""
    key = (api_key or os.environ.get("DEEPSEEK_API_KEY", "")).strip()
    if not key:
        raise ValueError("DEEPSEEK_API_KEY is not set")
    req = urllib.request.Request(
        "https://api.deepseek.com/user/balance",
        headers={"Authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _extract_run_metrics(res: Any) -> dict[str, Any]:
    steps = res.steps if isinstance(getattr(res, "steps", None), int) else None
    raw_dur = getattr(res, "duration_s", None)
    duration_s = round(float(raw_dur), 1) if isinstance(raw_dur, (int, float)) else None
    raw_cost = getattr(res, "cost_usd", None)
    cost_usd = round(float(raw_cost), 6) if isinstance(raw_cost, (int, float)) else None
    raw_usage = getattr(res, "usage", None)
    usage: dict[str, int] = {}
    if isinstance(raw_usage, dict):
        for k in ("input", "output", "cache_read", "cache_write", "requests"):
            v = raw_usage.get(k)
            if isinstance(v, (int, float)):
                usage[k] = int(v)
    return {
        "steps": steps,
        "duration_s": duration_s,
        "usage": usage or None,
        "cost_usd": cost_usd,
    }


def _merge_run_metrics(prev: dict[str, Any], curr: dict[str, Any]) -> dict[str, Any]:
    if prev.get("steps") is None and prev.get("cost_usd") is None and not prev.get("usage"):
        return curr
    merged_usage: dict[str, int] = {}
    for src in (prev.get("usage") or {}, curr.get("usage") or {}):
        for k, v in src.items():
            if isinstance(v, (int, float)):
                merged_usage[k] = merged_usage.get(k, 0) + int(v)
    dur_total = (prev.get("duration_s") or 0.0) + (curr.get("duration_s") or 0.0)
    cost_total = (prev.get("cost_usd") or 0.0) + (curr.get("cost_usd") or 0.0)
    return {
        "steps": curr.get("steps") if curr.get("steps") is not None else prev.get("steps"),
        "duration_s": round(dur_total, 1) if dur_total else curr.get("duration_s"),
        "usage": merged_usage or None,
        "cost_usd": round(cost_total, 6) if (prev.get("cost_usd") is not None or curr.get("cost_usd") is not None) else None,
    }


async def _launch_browser_session(
    playwright: Any,
    args: argparse.Namespace,
    *,
    force_free_port: bool = False,
) -> dict[str, Any]:
    temp_profile_dir: str | None = None
    profile_dir = args.profile_dir
    if not profile_dir:
        temp_profile_dir = tempfile.mkdtemp(prefix="magento_cdp_profile_")
        profile_dir = temp_profile_dir

    port = resolve_cdp_port(args.cdp_port, force_free=force_free_port)
    launch_args = [
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        "--disable-blink-features=AutomationControlled",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
    ]
    launch_kwargs: dict[str, Any] = {
        "headless": args.headless,
        "user_agent": args.user_agent,
        "locale": "de-DE",
        "viewport": {"width": 1366, "height": 900},
        "extra_http_headers": {"Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7"},
        "args": launch_args,
    }
    if args.channel:
        launch_kwargs["channel"] = args.channel
    if args.executable_path:
        launch_kwargs["executable_path"] = args.executable_path
    proxy_cfg = parse_proxy(args.proxy)
    if proxy_cfg:
        launch_kwargs["proxy"] = proxy_cfg

    cookies = load_cookies(args.cookies)
    context = await playwright.chromium.launch_persistent_context(profile_dir, **launch_kwargs)
    try:
        if args.stealth_js:
            await context.add_init_script(STEALTH_INIT_JS)
        if cookies:
            await context.add_cookies(cookies)

        cdp_url = await _wait_for_cdp(port, timeout_s=30.0)
        bu_browser = Browser(cdp_url=cdp_url, keep_alive=True)
        return {
            "context": context,
            "bu_browser": bu_browser,
            "cdp_url": cdp_url,
            "port": port,
            "temp_profile_dir": temp_profile_dir,
        }
    except Exception:
        try:
            await context.close()
        except Exception:
            pass
        if temp_profile_dir:
            shutil.rmtree(temp_profile_dir, ignore_errors=True)
        raise


async def _close_browser_session(session: dict[str, Any] | None) -> None:
    if not session:
        return
    set_runtime_context(None, None)
    bu_browser = session.get("bu_browser")
    if bu_browser is not None:
        try:
            await bu_browser.stop()
        except Exception as exc:
            log.debug("Browser-Use stop error: %s", exc)
    context = session.get("context")
    if context is not None:
        try:
            await context.close()
        except Exception as exc:
            log.debug("Playwright context close error: %s", exc)
    temp_profile_dir = session.get("temp_profile_dir")
    if temp_profile_dir:
        shutil.rmtree(temp_profile_dir, ignore_errors=True)


async def run_batch(args: argparse.Namespace) -> list[dict[str, Any]]:
    ensure_httpx2_brotli_compat()
    urls = load_urls(args.urls)
    if not urls:
        raise ValueError(f"No URLs found in {args.urls}")

    llm, _provider = build_llm(args.llm, args.model, args.api_key)

    screenshot_dir = Path(args.screenshot_dir)
    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    processed_urls: list[str] = []

    async with async_playwright() as p:
        session = await _launch_browser_session(p, args)
        try:
            cdp_ok = True
            for idx, target_url in enumerate(urls, start=1):
                if idx > 1 and (not cdp_ok or not is_cdp_alive(session["cdp_url"])):
                    log.warning(
                        "[%d/%d] CDP endpoint %s is unreachable; relaunching browser",
                        idx,
                        len(urls),
                        session["cdp_url"],
                    )
                    await _close_browser_session(session)
                    session = await _launch_browser_session(p, args, force_free_port=True)
                    cdp_ok = True

                log.info("[%d/%d] Processing %s (CDP %s)", idx, len(urls), target_url, session["cdp_url"])

                agent_error: str | None = None
                agent_status = "error"
                agent_success: bool | None = None
                final_result: str | None = None
                metrics: dict[str, Any] = {"steps": None, "duration_s": None, "usage": None, "cost_usd": None}

                for attempt in range(1, 3):
                    set_runtime_context(session["cdp_url"], target_url, previous_urls=processed_urls)
                    agent = Agent(
                        task=build_task_prompt(target_url),
                        llm=llm,
                        browser=session["bu_browser"],
                        tools=tools,
                        mode="ultrafast",
                        judge=False,
                    )
                    attempt_error: str | None = None
                    attempt_status = "error"
                    attempt_success: bool | None = None
                    attempt_final: str | None = None
                    attempt_metrics: dict[str, Any] = {"steps": None, "duration_s": None, "usage": None, "cost_usd": None}
                    try:
                        res = await agent.run(max_steps=args.max_steps, timeout=args.timeout)
                        attempt_status = res.status
                        attempt_success = res.success
                        attempt_error = res.error
                        attempt_final = res.final_result()
                        attempt_metrics = _extract_run_metrics(res)
                    except Exception as exc:
                        attempt_error = f"{type(exc).__name__}: {exc}"
                        log.exception("Agent run failed for %s", target_url)

                    agent_error = attempt_error
                    agent_status = attempt_status
                    agent_success = attempt_success
                    final_result = attempt_final
                    metrics = _merge_run_metrics(metrics, attempt_metrics)

                    cdp_ok = is_cdp_alive(session["cdp_url"])
                    browser_lost = _is_browser_connection_error(attempt_error, attempt_final) or not cdp_ok
                    if attempt == 1 and browser_lost:
                        log.warning(
                            "[%d/%d] Browser connection dropped on %s; relaunching and retrying once",
                            idx,
                            len(urls),
                            target_url,
                        )
                        await _close_browser_session(session)
                        session = await _launch_browser_session(p, args, force_free_port=True)
                        cdp_ok = True
                        continue
                    break

                shot_path = screenshot_dir / make_screenshot_filename(idx, target_url)
                if cdp_ok:
                    try:
                        try:
                            inspection = await inspect_site_over_cdp(
                                session["cdp_url"],
                                target_url,
                                screenshot_path=shot_path,
                                previous_urls=processed_urls,
                            )
                        except TypeError:
                            inspection = await inspect_site_over_cdp(
                                session["cdp_url"],
                                target_url,
                                screenshot_path=shot_path,
                            )
                    except Exception as exc:
                        log.warning("Post-run CDP inspection failed for %s: %s", target_url, exc)
                        inspection = {
                            "cart": normalize_magento_cart({"found": False}),
                            "platform": None,
                            "cloudflare_markers": [],
                            "checkout_reached": False,
                            "screenshot": None,
                        }
                else:
                    log.warning("Skipping post-run inspection for %s because CDP is unavailable", target_url)
                    inspection = {
                        "cart": normalize_magento_cart({"found": False}),
                        "platform": None,
                        "cloudflare_markers": [],
                        "checkout_reached": False,
                        "screenshot": None,
                    }

                processed_urls.append(target_url)

                status, platform, cf_blocked, cf_marker = classify_url_outcome(
                    agent_status=agent_status,
                    agent_success=agent_success,
                    agent_error=agent_error,
                    final_result=final_result,
                    inspection=inspection,
                )

                record = {
                    "url": target_url,
                    "platform": platform,
                    "cloudflare": cf_blocked,
                    "cloudflare_marker": cf_marker,
                    "status": status,
                    "agent_status": agent_status,
                    "agent_success": agent_success,
                    "error": agent_error,
                    "final_result": final_result,
                    "cart": inspection["cart"],
                    "screenshot": inspection["screenshot"],
                    "steps": metrics["steps"],
                    "duration_s": metrics["duration_s"],
                    "usage": metrics["usage"],
                    "cost_usd": metrics["cost_usd"],
                }
                results.append(record)
                output_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")

                usage_info = metrics["usage"] or {}
                log.info(
                    "[%d/%d] %s -> status=%s platform=%s in_cart=%s steps=%s in_tok=%s out_tok=%s cost=$%s screenshot=%s",
                    idx,
                    len(urls),
                    target_url,
                    status,
                    platform,
                    inspection["cart"]["in_cart"],
                    metrics["steps"],
                    usage_info.get("input"),
                    usage_info.get("output"),
                    metrics["cost_usd"],
                    inspection["screenshot"],
                )

                if args.stop_on_success and inspection["cart"]["in_cart"]:
                    log.info("Stopping early due to --stop-on-success.")
                    break
        finally:
            await _close_browser_session(session)

    output_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    return results


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return float(raw.strip())


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=".env")
    pre_args, _ = pre.parse_known_args(argv)

    env_path = Path(pre_args.env_file)
    if not env_path.is_file() and pre_args.env_file == ".env":
        fallback_env = Path(__file__).resolve().with_name(".env")
        if fallback_env.is_file():
            env_path = fallback_env
    if env_path.is_file():
        load_dotenv(env_path, override=False)

    parser = argparse.ArgumentParser(
        description="Browser-Use + Playwright CDP agent to add a Magento product to cart and capture checkout."
    )
    parser.add_argument("--env-file", default=pre_args.env_file, help="Path to .env file loaded before defaults.")
    parser.add_argument("--urls", default=os.environ.get("MAGENTO_URLS", "urls.txt"), help="Text file with one URL per line.")
    parser.add_argument(
        "--llm",
        choices=["auto", "deepseek", "openai", "anthropic", "google", "browser-use"],
        default=os.environ.get("MAGENTO_LLM", "auto"),
        help="LLM provider (default: auto).",
    )
    parser.add_argument("--model", default=os.environ.get("MAGENTO_MODEL") or None, help="Model override (e.g. deepseek:deepseek-flash).")
    parser.add_argument("--api-key", default=None, help="Override provider API key.")
    parser.add_argument("--cdp-port", type=int, default=_env_int("MAGENTO_CDP_PORT", 9222), help="Chrome DevTools Protocol port.")
    parser.add_argument("--profile-dir", default=os.environ.get("MAGENTO_PROFILE_DIR") or None, help="Persistent Chromium user_data_dir.")
    parser.add_argument("--channel", default=os.environ.get("MAGENTO_CHANNEL") or None, help="Browser channel (e.g. chrome, msedge).")
    parser.add_argument("--executable-path", default=os.environ.get("MAGENTO_EXECUTABLE_PATH") or None, help="Path to Chromium-based executable.")
    parser.add_argument("--headless", action=argparse.BooleanOptionalAction, default=_env_bool("MAGENTO_HEADLESS", False), help="Run browser headless.")
    parser.add_argument("--proxy", default=os.environ.get("MAGENTO_PROXY") or None, help="Proxy URL (scheme://[user:pass@]host[:port]).")
    parser.add_argument("--user-agent", default=os.environ.get("MAGENTO_USER_AGENT", DEFAULT_USER_AGENT), help="Custom User-Agent header.")
    parser.add_argument("--cookies", default=os.environ.get("MAGENTO_COOKIES") or None, help="Path to JSON file with Playwright cookies.")
    parser.add_argument("--stealth-js", action=argparse.BooleanOptionalAction, default=_env_bool("MAGENTO_STEALTH_JS", True), help="Inject navigator stealth init script.")
    parser.add_argument("--max-steps", type=int, default=_env_int("MAGENTO_MAX_STEPS", 35), help="Maximum agent steps per URL.")
    parser.add_argument("--timeout", type=float, default=_env_float("MAGENTO_TIMEOUT", 300.0), help="Per-URL timeout in seconds.")
    parser.add_argument("--stop-on-success", action=argparse.BooleanOptionalAction, default=_env_bool("MAGENTO_STOP_ON_SUCCESS", False), help="Stop after first verified cart.")
    parser.add_argument("--screenshot-dir", default=os.environ.get("MAGENTO_SCREENSHOT_DIR", "checkout_screenshots"), help="Directory for checkout screenshots.")
    parser.add_argument("--output", default=os.environ.get("MAGENTO_OUTPUT", "results.json"), help="Output JSON results file.")
    parser.add_argument("--balance", action="store_true", help="Print DeepSeek API balance and exit without running sites.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.balance:
        try:
            data = fetch_deepseek_balance(args.api_key)
        except Exception as exc:
            log.error("Failed to fetch DeepSeek balance: %s", exc)
            return 1
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    asyncio.run(run_batch(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
