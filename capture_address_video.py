"""Record QWFV Magento checkout address-entry videos for companies missing a video."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import psycopg2
from psycopg2.extras import RealDictCursor
from playwright.async_api import BrowserContext, Page, async_playwright

from address_entry import find_address_controls, locate_first_visible, run_address_entry
import enrich_companies
from impressum import COMPANIES_TABLE_SQL, CompanyStatus, load_dotenv, normalize_url
import magento_cart_agent as task4
from video_client import UploadVideo

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("capture_address_video")

VIDEOS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS videos (
    id SERIAL PRIMARY KEY,
    company_name TEXT NOT NULL UNIQUE,
    file_path TEXT NOT NULL,
    video_url TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

_ADDRESS_COLUMNS = ("postcode", "city", "street", "house_no")

_DISMISS_OVERLAY_JS = """
() => {
  const wanted = [
    'alle akzeptieren',
    'alles akzeptieren',
    'alle zulassen',
    'cookies akzeptieren',
    'cookies zulassen',
    'accept all',
    'accept all cookies',
    'agree & close',
    'einverstanden',
    'zustimmen',
  ];
  const tryClickInRoot = (root) => {
    const els = Array.from(root.querySelectorAll('button, a[role="button"], [type="button"], [data-testid*="accept"]'));
    for (const el of els) {
      const rect = el.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) continue;
      const txt = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim().toLowerCase();
      if (wanted.some((w) => txt === w || txt.includes(w))) {
        el.click();
        return txt;
      }
      if (el.shadowRoot) {
        const hit = tryClickInRoot(el.shadowRoot);
        if (hit) return hit;
      }
    }
    for (const host of root.querySelectorAll('*')) {
      if (host.shadowRoot) {
        const hit = tryClickInRoot(host.shadowRoot);
        if (hit) return hit;
      }
    }
    return null;
  };
  return tryClickInRoot(document);
}
"""

_FIND_PRODUCT_LINKS_JS = """
() => {
  const skip = /cart|checkout|login|account|wishlist|compare|impressum|datenschutz|contact|kontakt|agb|blog|faq|newsletter|mailto:|tel:|#/i;
  const baseHost = window.location.hostname.split('.').slice(-2).join('.').toLowerCase();
  const sameSite = (href) => {
    try {
      const u = new URL(href);
      if (u.protocol !== 'http:' && u.protocol !== 'https:') return false;
      const h = u.hostname.toLowerCase();
      return h === baseHost || h.endsWith('.' + baseHost);
    } catch (e) { return false; }
  };
  const seen = new Set();
  const out = [];
  const selectors = [
    'a.product-item-link[href]',
    '.product-item a[href]',
    '.product-items a[href]',
    '.products-grid a[href]',
    'main a[href$=".html"]',
    'a[href$=".html"]',
  ];
  for (const sel of selectors) {
    for (const a of document.querySelectorAll(sel)) {
      const href = a.href || '';
      if (!sameSite(href) || skip.test(href) || seen.has(href)) continue;
      const rect = a.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) continue;
      seen.add(href);
      out.push(href);
      if (out.length >= 12) return out;
    }
  }
  return out;
}
"""

_PICK_REQUIRED_OPTIONS_JS = """
() => {
  for (const sel of document.querySelectorAll('.product-options-wrapper select, #product-options-wrapper select, form select.super-attribute-select')) {
    if (!sel.value) {
      const validOpt = Array.from(sel.options).find((o) => o.value && !o.disabled);
      if (validOpt) {
        sel.value = validOpt.value;
        sel.dispatchEvent(new Event('change', { bubbles: true }));
      }
    }
  }
  for (const attr of document.querySelectorAll('.swatch-attribute')) {
    if (attr.querySelector('.swatch-option.selected')) continue;
    const firstOpt = attr.querySelector('.swatch-option:not(.disabled)');
    if (firstOpt) firstOpt.click();
  }
}
"""

_ADD_TO_CART_SELECTORS: tuple[str, ...] = (
    "#product-addtocart-button",
    'form[data-role="tocart-form"] button[type="submit"]',
    "button.action.primary.tocart",
    "button.tocart",
    'button[title*="Warenkorb" i]',
    'button[title*="Add to Cart" i]',
)

_CART_TO_CHECKOUT_SELECTORS: tuple[str, ...] = (
    'button[data-role="proceed-to-checkout"]',
    "button.checkout",
    'a[href*="/checkout"]',
    'button:has-text("Zur Kasse")',
    'a:has-text("Zur Kasse")',
    'button:has-text("Proceed to Checkout")',
    'a:has-text("Proceed to Checkout")',
)

_GUEST_CHECKOUT_BUTTON_SELECTORS: tuple[str, ...] = (
    'button:has-text("Als Gast")',
    'a:has-text("Als Gast")',
    'button:has-text("Ohne Registrierung")',
    'a:has-text("Ohne Registrierung")',
    'button:has-text("Continue as guest")',
    'a:has-text("Continue as guest")',
    'button:has-text("Checkout as Guest")',
    'a:has-text("Checkout as Guest")',
)

_FIND_CATEGORY_LINKS_JS = """
() => {
  const skip = /cart|checkout|login|account|wishlist|compare|impressum|datenschutz|contact|kontakt|agb|blog|faq|newsletter|mailto:|tel:|#/i;
  const baseHost = window.location.hostname.split('.').slice(-2).join('.').toLowerCase();
  const sameSite = (href) => {
    try {
      const u = new URL(href);
      if (u.protocol !== 'http:' && u.protocol !== 'https:') return false;
      const h = u.hostname.toLowerCase();
      return (h === baseHost || h.endsWith('.' + baseHost)) && u.pathname !== '/';
    } catch (e) { return false; }
  };
  const seen = new Set();
  const out = [];
  const selectors = ['nav a[href]', '.navigation a[href]', '.category-item a[href]', '.categories a[href]'];
  for (const sel of selectors) {
    for (const a of document.querySelectorAll(sel)) {
      const href = a.href || '';
      if (!sameSite(href) || skip.test(href) || seen.has(href)) continue;
      const rect = a.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) continue;
      seen.add(href);
      out.push(href);
      if (out.length >= 4) return out;
    }
  }
  return out;
}
"""

_SCROLL_ADDRESS_FORM_JS = """
() => {
  const street = document.querySelector(
    'form.form-shipping-address input[name="street[0]"], #checkout-step-shipping input[name="street[0]"], #shipping-street-0, form.form-address-edit input[name="street[]"]'
  );
  if (street) {
    const rect = street.getBoundingClientRect();
    window.scrollBy({ top: rect.top - 140, behavior: 'instant' });
    return true;
  }
  const form = document.querySelector(
    'form.form-shipping-address, #checkout-step-shipping, #co-shipping-form, form.form-address-edit'
  );
  if (form) {
    form.scrollIntoView({ block: 'center', behavior: 'instant' });
    return true;
  }
  return false;
}
"""

_INSTALL_CLICK_RIPPLE_JS = """
() => {
  if (window.__qwfvRippleInstalled) return true;
  const styleId = '__qwfv_ripple_style';
  const layerId = '__qwfv_ripple_layer';

  let style = document.getElementById(styleId);
  if (!style) {
    style = document.createElement('style');
    style.id = styleId;
    style.textContent = `
      @keyframes __qwfv_ripple_anim {
        0% { transform: translate(-50%, -50%) scale(0.2); opacity: 1; border-width: 4px; }
        50% { opacity: 0.85; border-width: 3px; }
        100% { transform: translate(-50%, -50%) scale(1.6); opacity: 0; border-width: 1px; }
      }
      .__qwfv_click_ripple {
        position: absolute;
        width: 64px;
        height: 64px;
        border-radius: 50%;
        border: 3px solid #FF9800;
        background: radial-gradient(circle, rgba(255, 235, 59, 0.6) 0%, rgba(255, 152, 0, 0.25) 60%, rgba(255, 152, 0, 0) 100%);
        box-shadow: 0 0 14px rgba(255, 152, 0, 0.8), inset 0 0 10px rgba(255, 235, 59, 0.6);
        pointer-events: none;
        animation: __qwfv_ripple_anim 480ms cubic-bezier(0.1, 0.8, 0.3, 1) forwards;
      }
    `;
    (document.head || document.documentElement).appendChild(style);
  }

  let layer = document.getElementById(layerId);
  if (!layer) {
    layer = document.createElement('div');
    layer.id = layerId;
    layer.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483647;overflow:hidden;';
    document.documentElement.appendChild(layer);
  }

  let lastTs = 0;
  let lastX = -1;
  let lastY = -1;

  const onMouseDown = (ev) => {
    const x = ev.clientX;
    const y = ev.clientY;
    if (typeof x !== 'number' || typeof y !== 'number' || (x === 0 && y === 0)) return;
    const now = Date.now();
    if (now - lastTs < 180 && Math.hypot(x - lastX, y - lastY) < 15) return;
    lastTs = now;
    lastX = x;
    lastY = y;

    const el = document.createElement('div');
    el.className = '__qwfv_click_ripple';
    el.style.left = x + 'px';
    el.style.top = y + 'px';
    layer.appendChild(el);
    setTimeout(() => { try { el.remove(); } catch (e) {} }, 500);
  };

  document.addEventListener('mousedown', onMouseDown, { capture: true, passive: true });
  window.__qwfvRippleHandler = onMouseDown;
  window.__qwfvRippleInstalled = true;
  return true;
}
"""

_REMOVE_CLICK_RIPPLE_JS = """
() => {
  if (window.__qwfvRippleHandler) {
    document.removeEventListener('mousedown', window.__qwfvRippleHandler, { capture: true });
    delete window.__qwfvRippleHandler;
  }
  window.__qwfvRippleInstalled = false;
  const layer = document.getElementById('__qwfv_ripple_layer');
  if (layer) layer.remove();
  const style = document.getElementById('__qwfv_ripple_style');
  if (style) style.remove();
}
"""


def _clean_text(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def get_db_config() -> dict[str, Any]:
    return {
        "host": os.environ.get("DB_HOST", "127.0.0.1"),
        "port": _env_int("DB_PORT", 5432),
        "dbname": os.environ.get("DB_NAME", "videos"),
        "user": os.environ.get("DB_USER", "video_user"),
        "password": os.environ.get("DB_PASSWORD", "video_pass"),
        "connect_timeout": _env_int("DB_CONNECT_TIMEOUT", 10),
    }


def ensure_tables(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(VIDEOS_TABLE_SQL)
        cur.execute(COMPANIES_TABLE_SQL)
    conn.commit()


def select_companies_without_video(
    conn,
    *,
    company: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Select companies that do not yet have a row with non-empty video_url in videos."""
    if limit is not None and limit <= 0:
        return []

    clauses = ["(v.company_name IS NULL OR NULLIF(BTRIM(v.video_url), '') IS NULL)"]
    params: list[Any] = []
    if company:
        clauses.append("c.company_name = %s")
        params.append(company)

    sql = (
        "SELECT c.* "
        "FROM companies c "
        "LEFT JOIN videos v ON v.company_name = c.company_name "
        "WHERE " + " AND ".join(clauses) + " "
        "ORDER BY c.id ASC"
    )
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)
    sql += ";"

    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, tuple(params))
        return [dict(row) for row in cur.fetchall()]


def _extract_postal_dict(raw_json: Any) -> dict[str, str | None]:
    if isinstance(raw_json, str):
        try:
            raw_json = json.loads(raw_json)
        except ValueError:
            return {}
    if not isinstance(raw_json, dict):
        return {}
    addr = raw_json.get("postal_address")
    if not isinstance(addr, dict):
        return {}
    return {
        col: _clean_text(addr.get(col))
        for col in (*_ADDRESS_COLUMNS, "country")
    }


def _fetch_company_by_id(conn, company_id: int) -> dict[str, Any]:
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT * FROM companies WHERE id = %s;", (company_id,))
        row = cur.fetchone()
    if row is None:
        raise RuntimeError(f"Company row id={company_id} disappeared")
    return dict(row)


def _persist_missing_address_columns(
    conn,
    company_id: int,
    updates: dict[str, str],
    *,
    status: CompanyStatus | None = None,
) -> None:
    if not updates and status is None:
        return
    assignments = []
    params: list[Any] = []
    for col in ("postcode", "city", "street", "house_no", "country"):
        if col in updates and updates[col]:
            assignments.append(f"{col} = COALESCE(NULLIF(BTRIM({col}), ''), %s)")
            params.append(updates[col])
    if status is not None:
        assignments.append("status = %s")
        params.append(int(status))
    assignments.append("updated_at = NOW()")
    params.append(company_id)

    sql = f"UPDATE companies SET {', '.join(assignments)} WHERE id = %s;"
    try:
        with conn.cursor() as cur:
            cur.execute(sql, tuple(params))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def update_company_status(conn, company_id: int, status: CompanyStatus) -> None:
    _persist_missing_address_columns(conn, company_id, {}, status=status)


def ensure_company_address(conn, row: dict[str, Any]) -> tuple[dict[str, str | None], str, bool]:
    """Ensure postcode/city/street/house_no exist, running Task 3 Impressum extraction if needed."""
    existing = {col: _clean_text(row.get(col)) for col in _ADDRESS_COLUMNS}
    existing_country = _clean_text(row.get("country"))

    if all(existing.values()):
        return {**existing, "country": existing_country}, "DB", True

    company_id = int(row["id"])
    company_name = row["company_name"]

    merged = dict(existing)
    merged_country = existing_country
    raw_addr = _extract_postal_dict(row.get("raw_json"))
    updates_to_write: dict[str, str] = {}
    for col in _ADDRESS_COLUMNS:
        if not merged[col] and raw_addr.get(col):
            merged[col] = raw_addr[col]
            updates_to_write[col] = raw_addr[col]  # type: ignore[assignment]
    if not merged_country and raw_addr.get("country"):
        merged_country = raw_addr["country"]
        updates_to_write["country"] = raw_addr["country"]  # type: ignore[assignment]

    if not all(merged.values()):
        log.info("[%s] Address incomplete in DB; running Task 3 Impressum fallback", company_name)
        enrich_companies.enrich_company(conn, row)
        refreshed = _fetch_company_by_id(conn, company_id)
        for col in _ADDRESS_COLUMNS:
            db_val = _clean_text(refreshed.get(col))
            if not merged[col] and db_val:
                merged[col] = db_val
        raw_after = _extract_postal_dict(refreshed.get("raw_json"))
        for col in _ADDRESS_COLUMNS:
            if not merged[col] and raw_after.get(col):
                merged[col] = raw_after[col]
                updates_to_write[col] = raw_after[col]  # type: ignore[assignment]
        if not merged_country:
            cand_country = _clean_text(refreshed.get("country")) or raw_after.get("country")
            if cand_country:
                merged_country = cand_country
                updates_to_write["country"] = cand_country

    complete = all(merged.values())
    next_status = CompanyStatus.OK if complete else CompanyStatus.ADDRESS_INCOMPLETE
    _persist_missing_address_columns(conn, company_id, updates_to_write, status=next_status)

    if not complete:
        log.warning("[%s] Postal address remains incomplete after Impressum fallback -> status=3", company_name)
    return {**merged, "country": merged_country}, "Impressum", complete


def build_video_filename(company_id: int | None, company_name: str) -> str:
    slug = re.sub(r"[^\w.-]+", "_", company_name.strip(), flags=re.UNICODE).strip("._ ") or "company"
    prefix = f"{int(company_id):03d}_" if company_id is not None else ""
    return f"{prefix}{slug[:80]}.webm"


async def verify_qwfv_extension_loaded(context: BrowserContext, page: Page | None = None) -> str:
    """Confirm QWFV extension loaded (MV3 service worker or injected extension CSS stylesheet)."""
    for sw in context.service_workers:
        if str(sw.url).startswith("chrome-extension://"):
            ext_id = str(sw.url).split("/")[2]
            log.info("QWFV extension service worker detected: chrome-extension://%s", ext_id)
            return ext_id

    if page is not None:
        for _ in range(15):
            try:
                hrefs = await page.evaluate(
                    """() => Array.from(document.querySelectorAll('link[href^="chrome-extension://"]')).map((el) => el.href)"""
                )
            except Exception:
                hrefs = []
            for href in hrefs or []:
                low = str(href).lower()
                if "qautocomplete.css" in low or "qdialog.css" in low:
                    ext_id = str(href).split("/")[2]
                    log.info("QWFV extension verified via injected stylesheet: chrome-extension://%s", ext_id)
                    return ext_id
            await page.wait_for_timeout(200)

    raise RuntimeError(
        "QWFV extension did not load in persistent Chromium context (verify --extension-dir and headless=False)"
    )


async def _dismiss_overlays(page: Page) -> None:
    try:
        clicked = await page.evaluate(_DISMISS_OVERLAY_JS)
        if clicked:
            log.debug("Dismissed overlay via button %r", clicked)
            await page.wait_for_timeout(500)
    except Exception:
        pass


async def _read_page_signals(page: Page) -> dict[str, Any]:
    try:
        sig = await page.evaluate(task4.PAGE_SIGNALS_JS)
        return sig if isinstance(sig, dict) else {}
    except Exception:
        return {}


async def _read_cart_state(page: Page) -> dict[str, Any]:
    try:
        raw = await page.evaluate(task4.CART_EVAL_JS)
        return task4.normalize_magento_cart(raw, page_url=page.url)
    except Exception:
        return task4.normalize_magento_cart({"found": False})


async def _address_controls_visible(page: Page) -> bool:
    ctrls = await find_address_controls(page)
    return all(ctrls.get(k) is not None for k in ("country", "postcode", "city", "street"))


async def _clear_stale_checkout_cache(page: Page) -> None:
    try:
        await page.evaluate(
            """() => {
                const raw = window.localStorage.getItem('mage-cache-storage');
                if (!raw) return;
                const data = JSON.parse(raw);
                if (data && data['checkout-data']) {
                    delete data['checkout-data'];
                    window.localStorage.setItem('mage-cache-storage', JSON.stringify(data));
                }
            }"""
        )
    except Exception:
        pass


async def _advance_to_shipping_form(page: Page, *, allow_cart_links: bool) -> bool:
    for _ in range(20):
        await _dismiss_overlays(page)
        if await _address_controls_visible(page):
            await page.wait_for_timeout(1000)
            return True

        guest_btn = await locate_first_visible(page, _GUEST_CHECKOUT_BUTTON_SELECTORS)
        if guest_btn is not None:
            try:
                await guest_btn.click()
            except Exception:
                pass
        elif allow_cart_links and "/checkout" not in page.url.lower():
            cart_btn = await locate_first_visible(page, _CART_TO_CHECKOUT_SELECTORS)
            if cart_btn is not None:
                try:
                    await cart_btn.click()
                except Exception:
                    pass
        await page.wait_for_timeout(500)
    return False


async def _safe_goto(
    page: Page,
    url: str,
    *,
    commit_timeout: int = 25000,
    dcl_timeout: int = 15000,
) -> None:
    """Navigate with commit + best-effort domcontentloaded so slow head scripts do not abort loaded pages."""
    await page.goto(url, wait_until="commit", timeout=commit_timeout)
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=dcl_timeout)
    except Exception:
        await page.wait_for_timeout(1500)


async def _try_add_from_product_urls(page: Page, product_urls: list[str]) -> dict[str, Any]:
    cart = task4.normalize_magento_cart({"found": False})
    for prod_url in product_urls:
        if prod_url != page.url:
            try:
                await _safe_goto(page, prod_url, commit_timeout=25000, dcl_timeout=15000)
                await page.wait_for_timeout(2000)
            except Exception:
                continue
            await _dismiss_overlays(page)

        try:
            if await page.locator(".swatch-opt, [data-role='swatch-options']").count() > 0:
                await page.locator(".swatch-attribute .swatch-option").first.wait_for(state="visible", timeout=3500)
        except Exception:
            pass
        try:
            await page.evaluate(_PICK_REQUIRED_OPTIONS_JS)
            await page.wait_for_timeout(450)
        except Exception:
            pass

        add_btn = await locate_first_visible(page, _ADD_TO_CART_SELECTORS)
        if add_btn is None:
            continue
        try:
            if not await add_btn.is_enabled():
                continue
            await add_btn.scroll_into_view_if_needed()
            await add_btn.click()
        except Exception:
            continue

        for _ in range(12):
            await page.wait_for_timeout(500)
            cart = await _read_cart_state(page)
            if cart["in_cart"]:
                return cart
    return cart


async def deterministic_reach_checkout(
    page: Page,
    target_url: str,
    *,
    extension_id: str | None = None,
) -> tuple[str, str | None, str | None, str | None]:
    """
    Attempt fast deterministic Playwright cart -> checkout navigation on Magento.
    Returns (outcome, ext_id, platform, blocker_marker) where outcome is one of:
    'ready', 'blocked_cloudflare', 'platform_mismatch', 'incomplete'.
    """
    await _safe_goto(page, target_url, commit_timeout=30000, dcl_timeout=15000)
    await page.wait_for_timeout(1500)

    signals = await _read_page_signals(page)
    cf_markers = list(signals.get("cloudflare_markers") or [])
    if cf_markers:
        return "blocked_cloudflare", extension_id, task4.normalize_platform(signals.get("platform")), "; ".join(cf_markers)

    platform = task4.normalize_platform(signals.get("platform"))
    if platform and platform != "magento":
        return "platform_mismatch", extension_id, platform, None

    if not extension_id:
        extension_id = await verify_qwfv_extension_loaded(page.context, page)

    await _dismiss_overlays(page)

    if await _address_controls_visible(page):
        return "ready", extension_id, "magento", None

    # Check if already in cart from persistent profile, or add an in-stock product
    cart = await _read_cart_state(page)
    if not cart["in_cart"]:
        product_urls: list[str] = []
        if await locate_first_visible(page, _ADD_TO_CART_SELECTORS) is None:
            try:
                found = await page.evaluate(_FIND_PRODUCT_LINKS_JS)
                if isinstance(found, list):
                    product_urls = [str(u) for u in found[:6]]
            except Exception:
                product_urls = []
        else:
            product_urls = [page.url]

        cart = await _try_add_from_product_urls(page, product_urls)
        if not cart["in_cart"]:
            try:
                cat_urls = await page.evaluate(_FIND_CATEGORY_LINKS_JS)
            except Exception:
                cat_urls = []
            for cat_url in (cat_urls or [])[:2]:
                try:
                    await _safe_goto(page, str(cat_url), commit_timeout=25000, dcl_timeout=15000)
                    await page.wait_for_timeout(1500)
                    await _dismiss_overlays(page)
                    cat_products = await page.evaluate(_FIND_PRODUCT_LINKS_JS)
                except Exception:
                    continue
                if isinstance(cat_products, list) and cat_products:
                    cart = await _try_add_from_product_urls(page, [str(u) for u in cat_products[:3]])
                    if cart["in_cart"]:
                        break

    if not cart["in_cart"]:
        return "incomplete", extension_id, platform, None

    await _clear_stale_checkout_cache(page)

    parsed = urlparse(page.url or target_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    checkout_url = urljoin(origin + "/", "checkout/")
    try:
        await _safe_goto(page, checkout_url, commit_timeout=30000, dcl_timeout=15000)
    except Exception:
        pass

    if await _advance_to_shipping_form(page, allow_cart_links=True):
        return "ready", extension_id, "magento", None

    return "incomplete", extension_id, "magento", None


async def agent_reach_checkout(
    context: BrowserContext,
    cdp_url: str,
    target_url: str,
    *,
    max_steps: int = 35,
    timeout: float = 300.0,
) -> tuple[str, Page | None, str | None, str | None]:
    """Fall back to Task 4 Browser-Use agent over CDP inside the same persistent browser."""
    task4.ensure_httpx2_brotli_compat()
    llm, _ = task4.build_llm("auto", None, None)
    bu_browser = task4.Browser(cdp_url=cdp_url, keep_alive=True)
    task4.set_runtime_context(cdp_url, target_url)
    agent = task4.Agent(
        task=task4.build_task_prompt(target_url),
        llm=llm,
        browser=bu_browser,
        tools=task4.tools,
        mode="ultrafast",
        judge=False,
    )
    agent_error: str | None = None
    agent_status = "error"
    agent_success: bool | None = None
    final_result: str | None = None
    best_url: str | None = None
    detected_platform: str | None = None
    cf_markers: list[str] = []
    best_cart = task4.normalize_magento_cart({"found": False})

    try:
        try:
            res = await agent.run(max_steps=max_steps, timeout=timeout)
            agent_status = res.status
            agent_success = res.success
            agent_error = res.error
            final_result = res.final_result()
        except Exception as exc:
            agent_error = f"{type(exc).__name__}: {exc}"

        scoped_pages = [p for p in context.pages if task4.hosts_match(p.url, target_url)]
        if not scoped_pages:
            scoped_pages = [p for p in context.pages if p.url.startswith("http")]

        best_page: Page | None = None
        best_score = -1
        for pg in scoped_pages:
            sig = await _read_page_signals(pg)
            if not detected_platform and sig.get("platform"):
                detected_platform = task4.normalize_platform(sig.get("platform"))
            for m in sig.get("cloudflare_markers") or []:
                if m not in cf_markers:
                    cf_markers.append(m)
            score = task4.score_checkout_candidate(
                pg.url,
                target_url,
                has_delivery_form=bool(sig.get("has_delivery_form")),
            )
            if score > best_score:
                best_score = score
                best_page = pg

        if best_page is not None:
            best_url = best_page.url
            best_cart = await _read_cart_state(best_page)
            await _clear_stale_checkout_cache(best_page)
    finally:
        task4.set_runtime_context(None, None)
        try:
            await bu_browser.stop()
        except Exception:
            pass

    if cf_markers:
        return "blocked_cloudflare", None, detected_platform, "; ".join(cf_markers)

    status, plat, cf_blocked, cf_marker = task4.classify_url_outcome(
        agent_status=agent_status,
        agent_success=agent_success,
        agent_error=agent_error,
        final_result=final_result,
        inspection={
            "cart": best_cart,
            "platform": detected_platform,
            "cloudflare_markers": cf_markers,
            "checkout_reached": bool(best_url),
            "screenshot": None,
        },
    )
    if cf_blocked:
        return "blocked_cloudflare", None, plat, cf_marker
    if status == "platform_mismatch":
        return "platform_mismatch", None, plat, None

    if best_url and best_url.startswith("http"):
        kept_page = await context.new_page()
        try:
            await _safe_goto(kept_page, best_url, commit_timeout=25000, dcl_timeout=15000)
            await kept_page.bring_to_front()
            if await _advance_to_shipping_form(kept_page, allow_cart_links=True):
                return "ready", kept_page, plat or "magento", None
        except Exception:
            try:
                await kept_page.close()
            except Exception:
                pass
    return "failed", None, plat, agent_error


async def _prepare_page_for_recording(page: Page) -> None:
    try:
        await page.bring_to_front()
        await _dismiss_overlays(page)
        await page.evaluate(_SCROLL_ADDRESS_FORM_JS)
        await page.wait_for_timeout(400)
    except Exception:
        pass


async def _record_checkout_address(
    page: Page,
    address: dict[str, Any],
    video_path: Path,
    *,
    width: int,
    height: int,
) -> dict[str, Any]:
    """Start Screencast only after address form is visible, run entry flow, then stop cleanly."""
    video_path.parent.mkdir(parents=True, exist_ok=True)
    await _prepare_page_for_recording(page)
    try:
        await page.evaluate(_INSTALL_CLICK_RIPPLE_JS)
    except Exception:
        pass
    await page.screencast.show_actions(cursor="pointer", duration=600)
    await page.screencast.start(path=str(video_path), size={"width": width, "height": height})
    try:
        outcome = await run_address_entry(page, address)
    finally:
        await page.screencast.stop()
        try:
            await page.evaluate(_REMOVE_CLICK_RIPPLE_JS)
        except Exception:
            pass
    if not video_path.is_file() or video_path.stat().st_size == 0:
        raise RuntimeError(f"Recorded video file was not written: {video_path}")
    return outcome


async def _reset_tabs_between_companies(context: BrowserContext) -> Page:
    pages = list(context.pages)
    if not pages:
        page = await context.new_page()
    else:
        page = pages[0]
        for extra in pages[1:]:
            try:
                await extra.close()
            except Exception:
                pass
    try:
        await page.goto("about:blank", wait_until="domcontentloaded", timeout=10000)
    except Exception:
        pass
    return page


async def process_company(
    conn,
    context: BrowserContext,
    row: dict[str, Any],
    args: argparse.Namespace,
    *,
    cdp_url: str | None,
    extension_id: str | None,
) -> tuple[dict[str, Any], str | None]:
    company_id = int(row["id"])
    company_name = str(row["company_name"])
    target_url = normalize_url(row.get("web"))

    result: dict[str, Any] = {
        "company_name": company_name,
        "status": "failed",
        "video_path": None,
        "video_url": None,
        "address_source": None,
        "country": None,
        "city_autofilled": False,
        "street_suggested": False,
        "error": None,
    }

    if not target_url:
        update_company_status(conn, company_id, CompanyStatus.NO_WEBSITE)
        result["status"] = "no_website"
        result["error"] = "Company web URL is empty"
        return result, extension_id

    address, address_source, complete = await asyncio.to_thread(ensure_company_address, conn, row)
    result["address_source"] = address_source
    if not complete:
        result["status"] = "address_incomplete"
        result["error"] = "Postal address could not be completed from DB or Impressum"
        return result, extension_id

    try:
        page = await _reset_tabs_between_companies(context)
        nav_method = "deterministic" if args.nav != "agent" else "agent"
        det_outcome = "incomplete"
        checkout_page: Page | None = None

        if args.nav in ("auto", "deterministic"):
            det_outcome, extension_id, platform, blocker_marker = await deterministic_reach_checkout(
                page,
                target_url,
                extension_id=extension_id,
            )
            if det_outcome == "ready":
                checkout_page = page
            if det_outcome in ("blocked_cloudflare", "platform_mismatch"):
                result["status"] = det_outcome
                result["error"] = blocker_marker or f"Detected platform={platform}"
                return result, extension_id

        if det_outcome != "ready" and args.nav in ("auto", "agent"):
            if not cdp_url:
                result["error"] = "CDP URL not initialized for agent fallback"
                return result, extension_id
            log.info("[%s] Deterministic checkout did not reach form; running Task 4 Browser-Use fallback", company_name)
            nav_method = "agent"
            ag_outcome, ag_page, ag_plat, ag_err = await agent_reach_checkout(
                context,
                cdp_url,
                target_url,
                max_steps=args.max_steps,
                timeout=args.timeout,
            )
            if not extension_id and ag_page is not None:
                extension_id = await verify_qwfv_extension_loaded(context, ag_page)
            if ag_outcome in ("blocked_cloudflare", "platform_mismatch"):
                result["status"] = ag_outcome
                result["error"] = ag_err or f"Detected platform={ag_plat}"
                return result, extension_id
            if ag_outcome != "ready" or ag_page is None:
                result["status"] = "failed"
                result["error"] = ag_err or "Failed to reach checkout address form"
                return result, extension_id
            checkout_page = ag_page
        elif det_outcome != "ready":
            result["status"] = "failed"
            result["error"] = "Deterministic navigation could not reach checkout address form"
            return result, extension_id

        assert checkout_page is not None
        if not extension_id:
            extension_id = await verify_qwfv_extension_loaded(context, checkout_page)

        video_path = Path(args.video_dir) / build_video_filename(company_id, company_name)
        entry_meta = await _record_checkout_address(
            checkout_page,
            address,
            video_path,
            width=args.width,
            height=args.height,
        )
        result.update(
            {
                "video_path": str(video_path),
                "country": entry_meta["country"],
                "city_autofilled": bool(entry_meta["city_autofilled"]),
                "street_suggested": bool(entry_meta["street_suggested"]),
                "nav_method": nav_method,
                "extension_id": extension_id,
            }
        )

        video_url: str | None = None
        if args.server and args.server.strip():
            video_url = await asyncio.to_thread(UploadVideo, args.server.strip(), str(video_path), company_name)

        await asyncio.to_thread(update_company_status, conn, company_id, CompanyStatus.OK)

        result.update(
            {
                "status": "ok",
                "video_url": video_url,
                "error": None,
            }
        )
    except Exception as exc:
        log.exception("Failed processing company %s", company_name)
        result["status"] = "failed"
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result, extension_id


def _validate_extension_dir(extension_dir: str | Path) -> Path:
    ext_path = Path(extension_dir).expanduser().resolve()
    manifest = ext_path / "manifest.json"
    if not ext_path.is_dir() or not manifest.is_file():
        raise FileNotFoundError(
            f"QWFV unpacked extension with manifest.json not found at {ext_path}. "
            "Download and extract qwfv-integration-chrome-extension-1.0.0.zip first."
        )
    return ext_path


async def run_batch(args: argparse.Namespace) -> list[dict[str, Any]]:
    ext_path = _validate_extension_dir(args.extension_dir)
    profile_path = Path(args.profile_dir).expanduser().resolve()
    if args.fresh_profile and profile_path.exists():
        shutil.rmtree(profile_path, ignore_errors=True)
    profile_path.mkdir(parents=True, exist_ok=True)

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    conn = psycopg2.connect(**get_db_config())
    results: list[dict[str, Any]] = []
    try:
        ensure_tables(conn)
        rows = select_companies_without_video(conn, company=args.company, limit=args.limit)
        if not rows:
            log.info("No pending companies without a video found.")
            output_path.write_text("[]", encoding="utf-8")
            return results

        log.info("Selected %d company row(s) without video.", len(rows))

        use_cdp = args.nav in ("auto", "agent")
        cdp_port = task4.resolve_cdp_port(args.cdp_port) if use_cdp else None
        launch_args = [
            f"--disable-extensions-except={ext_path}",
            f"--load-extension={ext_path}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            "--disable-quic",
        ]
        if cdp_port is not None:
            launch_args.extend(
                [
                    f"--remote-debugging-port={cdp_port}",
                    "--remote-allow-origins=*",
                ]
            )

        async with async_playwright() as p:
            context = await p.chromium.launch_persistent_context(
                str(profile_path),
                headless=False,
                args=launch_args,
                viewport={"width": args.width, "height": args.height},
                locale="de-DE",
                extra_http_headers={"Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7"},
            )
            cdp_url = f"http://127.0.0.1:{cdp_port}" if cdp_port is not None else None
            extension_id: str | None = None
            try:
                if cdp_port is not None:
                    await task4._wait_for_cdp(cdp_port, timeout_s=30.0)
                for sw in context.service_workers:
                    if str(sw.url).startswith("chrome-extension://"):
                        extension_id = str(sw.url).split("/")[2]
                        log.info("QWFV service worker active: chrome-extension://%s", extension_id)
                        break

                for idx, row in enumerate(rows, start=1):
                    cname = row["company_name"]
                    log.info("[%d/%d] Processing company: %s", idx, len(rows), cname)
                    try:
                        rec, extension_id = await process_company(
                            conn,
                            context,
                            row,
                            args,
                            cdp_url=cdp_url,
                            extension_id=extension_id,
                        )
                    except Exception as exc:
                        log.exception("Failed processing company %s", cname)
                        rec = {
                            "company_name": cname,
                            "status": "failed",
                            "video_path": None,
                            "video_url": None,
                            "address_source": None,
                            "country": None,
                            "city_autofilled": False,
                            "street_suggested": False,
                            "error": f"{type(exc).__name__}: {exc}",
                        }

                    results.append(rec)
                    output_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
                    log.info(
                        "[%d/%d] %s -> status=%s source=%s city_autofilled=%s street_suggested=%s video_url=%s",
                        idx,
                        len(rows),
                        cname,
                        rec["status"],
                        rec["address_source"],
                        rec["city_autofilled"],
                        rec["street_suggested"],
                        rec["video_url"],
                    )

                    if args.stop_on_first and rec["status"] == "ok":
                        log.info("Stopping early due to --stop-on-first.")
                        break
            finally:
                try:
                    await context.close()
                except Exception as exc:
                    log.debug("Persistent context close error: %s", exc)
    finally:
        conn.close()

    output_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    return results


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=".env")
    pre_args, _ = pre.parse_known_args(argv)

    env_path = Path(pre_args.env_file)
    if not env_path.is_file() and pre_args.env_file == ".env":
        fallback = Path(__file__).resolve().with_name(".env")
        if fallback.is_file():
            env_path = fallback
    if env_path.is_file():
        load_dotenv(str(env_path))

    parser = argparse.ArgumentParser(
        description="Record QWFV Magento checkout address entry videos and upload to server."
    )
    parser.add_argument("--env-file", default=pre_args.env_file, help="Path to .env file.")
    parser.add_argument("--company", default=None, help="Process only this company_name.")
    parser.add_argument("--limit", type=int, default=None, help="Process at most N companies.")
    parser.add_argument(
        "--extension-dir",
        default=os.environ.get("QWFV_EXTENSION_DIR", "./extensions/qwfv-integration-chrome-extension-1.0.0"),
        help="Path to extracted QWFV Chrome extension folder containing manifest.json.",
    )
    parser.add_argument(
        "--profile-dir",
        default=os.environ.get("QWFV_PROFILE_DIR", "./.chrome-profile"),
        help="Persistent Chromium user_data_dir (Chrome profile).",
    )
    parser.add_argument(
        "--fresh-profile",
        action="store_true",
        default=_env_bool("QWFV_FRESH_PROFILE", False),
        help="Delete profile directory before launch.",
    )
    parser.add_argument(
        "--server",
        default=os.environ.get("QWFV_SERVER_URL", "http://127.0.0.1:8000"),
        help="Web service base URL for POST /upload (pass empty string to skip upload).",
    )
    parser.add_argument(
        "--video-dir",
        default=os.environ.get("QWFV_VIDEO_DIR", "./video"),
        help="Directory for recorded .webm videos.",
    )
    parser.add_argument("--width", type=int, default=_env_int("QWFV_WIDTH", 1280), help="Screencast width.")
    parser.add_argument("--height", type=int, default=_env_int("QWFV_HEIGHT", 720), help="Screencast height.")
    parser.add_argument("--cdp-port", type=int, default=_env_int("QWFV_CDP_PORT", 9222), help="CDP port for agent fallback.")
    parser.add_argument(
        "--nav",
        choices=["auto", "deterministic", "agent"],
        default=os.environ.get("QWFV_NAV", "auto"),
        help="Cart-to-checkout strategy (default: auto).",
    )
    parser.add_argument("--max-steps", type=int, default=_env_int("QWFV_MAX_STEPS", 35), help="Max steps for agent fallback.")
    parser.add_argument("--timeout", type=float, default=300.0, help="Agent fallback timeout per URL in seconds.")
    parser.add_argument(
        "--stop-on-first",
        action="store_true",
        default=_env_bool("QWFV_STOP_ON_FIRST", False),
        help="Stop after first successfully uploaded video.",
    )
    parser.add_argument(
        "--output",
        default=os.environ.get("QWFV_OUTPUT", "results.json"),
        help="Output JSON summary path.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    asyncio.run(run_batch(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
