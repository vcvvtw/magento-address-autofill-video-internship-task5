"""Deterministic Magento checkout address-entry scenario for QWFV extension recording."""

from __future__ import annotations

import logging
import random
import re
from typing import Any

from playwright.async_api import Locator, Page

log = logging.getLogger("address_entry")

# Inspected from QWFV content.bundle.js / css/qAutocomplete.css (v1.0.0)
QWFV_SUGGESTION_OPTION_SELECTORS: tuple[str, ...] = (
    ".q-autocomplete-suggestions .q-autocomplete-suggestion",
)

FALLBACK_SUGGESTION_OPTION_SELECTORS: tuple[str, ...] = (
    '[role="option"]',
    '[role="listbox"] li',
    ".ui-autocomplete .ui-menu-item",
    ".pac-container .pac-item",
    "ul.autocomplete-suggestions li",
)

DEFAULT_SUGGESTION_OPTION_SELECTORS: tuple[str, ...] = (
    QWFV_SUGGESTION_OPTION_SELECTORS + FALLBACK_SUGGESTION_OPTION_SELECTORS
)

COUNTRY_SELECTORS: tuple[str, ...] = (
    'form.form-shipping-address select[name="country_id"]',
    '#checkout-step-shipping select[name="country_id"]',
    '#shipping select[name="country_id"]',
    'form.form-address-edit select[name="country_id"]',
    'select[name="country_id"]',
    'select[name*="country" i]',
    'select[autocomplete="country"]',
    'select[autocomplete="country-name"]',
)

POSTCODE_SELECTORS: tuple[str, ...] = (
    'form.form-shipping-address input[name="postcode"]',
    '#checkout-step-shipping input[name="postcode"]',
    "#shipping-postcode",
    'form.form-address-edit input[name="postcode"]',
    'input[name="postcode"]',
    'input[name*="postcode" i]',
    'input[name*="zip" i]',
    'input[autocomplete="postal-code"]',
)

CITY_SELECTORS: tuple[str, ...] = (
    'form.form-shipping-address input[name="city"]',
    '#checkout-step-shipping input[name="city"]',
    "#shipping-city",
    'form.form-address-edit input[name="city"]',
    'input[name="city"]',
    'input[name*="city" i]',
    'input[name*="ort" i]',
    'input[autocomplete="address-level2"]',
)

STREET_SELECTORS: tuple[str, ...] = (
    'form.form-shipping-address input[name="street[0]"]',
    '#checkout-step-shipping input[name="street[0]"]',
    "#shipping-street-0",
    'form.form-address-edit input[name="street[]"]',
    'input[name="street[0]"]',
    'input[name="street.0"]',
    'input[name="street[]"]',
    'input[name*="street" i]',
    'input[autocomplete="shipping street-address"]',
    'input[autocomplete="address-line1"]',
)

SEPARATE_HOUSE_NO_SELECTORS: tuple[str, ...] = (
    'form.form-shipping-address input[name="house_no"]',
    'form.form-shipping-address input[name="housenumber"]',
    'form.form-shipping-address input[name="house_number"]',
    'form.form-shipping-address input[name="house-number"]',
    'form.form-shipping-address input[name*="hausnummer" i]',
    'input[name="house_no"]',
    'input[name="housenumber"]',
    'input[name="house_number"]',
    'input[name="house-number"]',
    'input[name="street_number"]',
    'input[name*="hausnummer" i]',
    'input[name*="house_no" i]',
    'input[name*="housenumber" i]',
    'input[placeholder="Nr."]',
    'input[placeholder="Nr"]',
    'input[placeholder*="Hausnummer" i]',
)

_VISIBLE_SUGGESTIONS_JS = """
(selectors) => {
  const results = [];
  for (const sel of selectors) {
    const nodes = Array.from(document.querySelectorAll(sel));
    nodes.forEach((el, idx) => {
      const style = window.getComputedStyle(el);
      const box = el.closest('.q-autocomplete-suggestions');
      const boxStyle = box ? window.getComputedStyle(box) : null;
      const rect = el.getBoundingClientRect();
      if (
        style.display === 'none' ||
        style.visibility === 'hidden' ||
        (boxStyle && (boxStyle.display === 'none' || boxStyle.visibility === 'hidden')) ||
        rect.width <= 0 ||
        rect.height <= 0
      ) {
        return;
      }
      results.push({
        selector: sel,
        index: idx,
        val: el.getAttribute('val'),
        text: (el.innerText || el.textContent || '').trim(),
      });
    });
  }
  return results;
}
"""

_SELECT_COUNTRY_JS = """
(el, target) => {
  const opts = Array.from(el.options || []);
  const want = (target || '').trim().toLowerCase();
  const candidates = [];
  if (want === 'deutschland' || want === 'germany' || want === 'de') {
    candidates.push(
      (o) => o.value.trim().toUpperCase() === 'DE',
      (o) => (o.textContent || '').trim().toLowerCase() === 'deutschland',
      (o) => (o.textContent || '').trim().toLowerCase() === 'germany',
      (o) => /deutschland|germany/i.test(o.textContent || '')
    );
  } else if (want) {
    candidates.push(
      (o) => o.value.trim().toLowerCase() === want,
      (o) => (o.textContent || '').trim().toLowerCase() === want,
      (o) => (o.textContent || '').trim().toLowerCase().includes(want)
    );
  }
  let chosen = null;
  for (const pred of candidates) {
    chosen = opts.find(pred);
    if (chosen) break;
  }
  if (!chosen) return null;
  return {
    value: chosen.value,
    label: (chosen.textContent || '').trim(),
  };
}
"""

_READ_SELECTED_OPTION_JS = """
(el) => {
  const opt = el.selectedOptions && el.selectedOptions[0];
  return {
    value: el.value || '',
    label: opt ? (opt.textContent || '').trim() : '',
  };
}
"""


def _normalize_basic(text: str | None) -> str:
    if not text:
        return ""
    cleaned = " ".join(str(text).strip().lower().split())
    if " (*" in cleaned:
        cleaned = cleaned[: cleaned.index(" (*")].strip()
    return cleaned


def normalize_german_street_text(text: str | None) -> str:
    """Normalize German street abbreviations (Str./Straße/Strasse, ß/ss) for fallback match."""
    base = _normalize_basic(text)
    if not base:
        return ""
    base = base.replace("ß", "ss")
    base = re.sub(r"str\.", "strasse", base)
    base = re.sub(r"str(?=\s|$|-)", "strasse", base)
    base = re.sub(r"\bpl\.?(?=\s|$)", "platz", base)
    base = re.sub(r"[^a-z0-9äöü]+", "", base)
    return base


def _normalize_city_text(text: str | None) -> str:
    base = _normalize_basic(text).replace("ß", "ss")
    return re.sub(r"[^a-z0-9äöü]+", "", base)


def _strip_city_postcode_decorations(text: str) -> list[str]:
    variants = [text]
    no_prefix = re.sub(r"^\d{4,5}\s+", "", text).strip()
    if no_prefix and no_prefix != text:
        variants.append(no_prefix)
    no_suffix = re.sub(r"\s*(?:\(\d{4,5}\)|\d{4,5})$", "", text).strip()
    if no_suffix and no_suffix != text:
        variants.append(no_suffix)
    return variants


def _match_option_tier(
    option_val: str | None,
    option_text: str | None,
    target: str,
    *,
    street_mode: bool = False,
) -> int:
    """Return match tier: 2 = exact trimmed match, 1 = normalized/postcode-stripped match, 0 = no match."""
    want_raw = _normalize_basic(target)
    if not want_raw:
        return 0

    candidates: list[str] = []
    for raw in (option_val, option_text):
        norm = _normalize_basic(raw)
        if not norm:
            continue
        candidates.append(norm)
        if "," in norm:
            candidates.append(norm.split(",", 1)[0].strip())

    for cand in candidates:
        if cand == want_raw:
            return 2

    if street_mode:
        want_norm = normalize_german_street_text(target)
        if any(normalize_german_street_text(cand) == want_norm for cand in candidates):
            return 1
        return 0

    want_city = _normalize_city_text(target)
    for cand in candidates:
        for variant in _strip_city_postcode_decorations(cand):
            if _normalize_city_text(variant) == want_city:
                return 1
    return 0


def option_matches_target(
    option_val: str | None,
    option_text: str | None,
    target: str,
    *,
    street_mode: bool = False,
) -> bool:
    """Match a suggestion option strictly by trimmed exact text/val first, then normalized form."""
    return _match_option_tier(option_val, option_text, target, street_mode=street_mode) > 0


async def locate_first_visible(page: Page, selectors: tuple[str, ...]) -> Locator | None:
    """Return the first currently visible locator matching selectors."""
    for sel in selectors:
        loc = page.locator(sel)
        try:
            count = await loc.count()
        except Exception:
            continue
        for idx in range(min(count, 6)):
            item = loc.nth(idx)
            try:
                if await item.is_visible():
                    return item
            except Exception:
                continue
    return None


async def find_address_controls(page: Page) -> dict[str, Locator | None]:
    """Locate visible country, postcode, city, street, and optional house_no inputs."""
    return {
        "country": await locate_first_visible(page, COUNTRY_SELECTORS),
        "postcode": await locate_first_visible(page, POSTCODE_SELECTORS),
        "city": await locate_first_visible(page, CITY_SELECTORS),
        "street": await locate_first_visible(page, STREET_SELECTORS),
        "house_no": await locate_first_visible(page, SEPARATE_HOUSE_NO_SELECTORS),
    }


async def find_visible_suggestions(
    page: Page,
    selectors: tuple[str, ...] = DEFAULT_SUGGESTION_OPTION_SELECTORS,
) -> list[dict[str, Any]]:
    """Inspect DOM for currently visible suggestion options."""
    try:
        items = await page.evaluate(_VISIBLE_SUGGESTIONS_JS, list(selectors))
        return items if isinstance(items, list) else []
    except Exception:
        return []


async def click_matching_suggestion(
    page: Page,
    target_value: str,
    *,
    selectors: tuple[str, ...] = DEFAULT_SUGGESTION_OPTION_SELECTORS,
    street_mode: bool = False,
) -> bool:
    """Find a visible matching suggestion option and click it with real mouse action."""
    suggestions = await find_visible_suggestions(page, selectors=selectors)
    matched: dict[str, Any] | None = None
    best_tier = 0
    for item in suggestions:
        tier = _match_option_tier(
            item.get("val"),
            item.get("text"),
            target_value,
            street_mode=street_mode,
        )
        if tier > best_tier:
            best_tier = tier
            matched = item
            if best_tier == 2:
                break

    if matched is None:
        return False

    option_loc = page.locator(matched["selector"]).nth(int(matched["index"]))
    try:
        await option_loc.scroll_into_view_if_needed()
    except Exception:
        pass
    await option_loc.click()
    await page.wait_for_timeout(250)
    return True


async def select_country_deutschland(
    page: Page,
    country_select: Locator,
    target_country: str = "Deutschland",
) -> str:
    """Select Deutschland (Germany / ISO DE) in the country dropdown and verify selection."""
    await country_select.scroll_into_view_if_needed()
    option_info = await country_select.evaluate(_SELECT_COUNTRY_JS, target_country)
    if not isinstance(option_info, dict) or not option_info.get("value"):
        raise RuntimeError(f"Could not find country option for {target_country!r}")

    await country_select.select_option(value=option_info["value"])
    await page.wait_for_timeout(550)

    selected = await country_select.evaluate(_READ_SELECTED_OPTION_JS)
    selected_val = (selected.get("value") or "").strip()
    selected_label = (selected.get("label") or "").strip()
    if selected_val != option_info["value"]:
        raise RuntimeError(
            f"Country selection verification failed: expected {option_info['value']!r}, got {selected_val!r}"
        )
    if selected_val.upper() != "DE" and not re.search(r"deutschland|germany", selected_label, re.IGNORECASE):
        raise RuntimeError(f"Confirmed country is not Germany/Deutschland: {selected!r}")
    return selected_label or target_country


async def type_letter_by_letter_and_select(
    page: Page,
    field: Locator,
    target_value: str,
    *,
    street_mode: bool = False,
    pause_range_ms: tuple[int, int] = (500, 700),
    suggestion_selectors: tuple[str, ...] = DEFAULT_SUGGESTION_OPTION_SELECTORS,
    rng: random.Random | None = None,
) -> tuple[bool, int]:
    """Type text char-by-char waiting 500-700ms per char and click matching suggestion on sight."""
    min_ms, max_ms = pause_range_ms
    rand = rng or random.Random()

    await field.scroll_into_view_if_needed()
    await field.click()
    if (await field.input_value()).strip():
        await field.fill("")

    for idx, ch in enumerate(target_value, start=1):
        await field.press_sequentially(ch, delay=0)
        delay_ms = min_ms if min_ms == max_ms else rand.randint(min_ms, max_ms)
        await page.wait_for_timeout(delay_ms)
        if await click_matching_suggestion(
            page,
            target_value,
            selectors=suggestion_selectors,
            street_mode=street_mode,
        ):
            return True, idx
    return False, len(target_value)


async def wait_for_city_autofill(
    page: Page,
    city_input: Locator,
    *,
    timeout_ms: int = 2500,
    poll_ms: int = 250,
    initial_value: str = "",
    target_city: str = "",
) -> str:
    """Poll city input after postcode entry because extension autofill is async."""
    await page.wait_for_timeout(600)
    elapsed = 600
    want_city = _normalize_city_text(target_city)
    while True:
        val = (await city_input.input_value()).strip()
        if val and (
            not initial_value
            or val != initial_value
            or (want_city and _normalize_city_text(val) == want_city)
        ):
            return val
        if elapsed >= timeout_ms:
            return ""
        step = min(poll_ms, timeout_ms - elapsed)
        await page.wait_for_timeout(step)
        elapsed += step


async def run_address_entry(
    page: Page,
    address: dict[str, Any],
    *,
    country_name: str = "Deutschland",
    pause_range_ms: tuple[int, int] = (500, 700),
    suggestion_selectors: tuple[str, ...] = DEFAULT_SUGGESTION_OPTION_SELECTORS,
    autofill_wait_ms: int = 2500,
) -> dict[str, Any]:
    """Execute the deterministic postal-address entry flow on a visible checkout form."""
    postcode = str(address.get("postcode") or "").strip()
    city = str(address.get("city") or "").strip()
    street = str(address.get("street") or "").strip()
    house_no = str(address.get("house_no") or "").strip()
    if not all((postcode, city, street, house_no)):
        raise ValueError("Complete address (postcode, city, street, house_no) is required")

    controls = await find_address_controls(page)
    country_el = controls["country"]
    postcode_el = controls["postcode"]
    city_el = controls["city"]
    street_el = controls["street"]
    house_no_el = controls["house_no"]

    missing_controls = [
        name
        for name, el in (
            ("country", country_el),
            ("postcode", postcode_el),
            ("city", city_el),
            ("street", street_el),
        )
        if el is None
    ]
    if missing_controls:
        raise RuntimeError(f"Checkout address controls not visible: {', '.join(missing_controls)}")

    assert country_el is not None
    assert postcode_el is not None
    assert city_el is not None
    assert street_el is not None

    confirmed_country = await select_country_deutschland(page, country_el, target_country=country_name)
    city_before = (await city_el.input_value()).strip()

    await postcode_el.scroll_into_view_if_needed()
    await postcode_el.click()
    if (await postcode_el.input_value()).strip():
        await postcode_el.fill("")
    await postcode_el.press_sequentially(postcode, delay=110)

    autofilled_city = await wait_for_city_autofill(
        page,
        city_el,
        timeout_ms=autofill_wait_ms,
        initial_value=city_before,
        target_city=city,
    )
    city_autofilled = bool(autofilled_city)
    city_suggested = False
    if not city_autofilled:
        city_suggested, _ = await type_letter_by_letter_and_select(
            page,
            city_el,
            city,
            street_mode=False,
            pause_range_ms=pause_range_ms,
            suggestion_selectors=suggestion_selectors,
        )

    street_suggested, _ = await type_letter_by_letter_and_select(
        page,
        street_el,
        street,
        street_mode=True,
        pause_range_ms=pause_range_ms,
        suggestion_selectors=suggestion_selectors,
    )

    if house_no_el is not None:
        await house_no_el.scroll_into_view_if_needed()
        await house_no_el.click()
        if (await house_no_el.input_value()).strip():
            await house_no_el.fill("")
        await house_no_el.press_sequentially(house_no, delay=100)
        final_house_val = (await house_no_el.input_value()).strip()
    else:
        await street_el.click()
        await street_el.press("End")
        current_street = await street_el.input_value()
        separator = "" if current_street.endswith(" ") else " "
        await street_el.press_sequentially(separator + house_no, delay=100)
        final_house_val = house_no

    await page.wait_for_timeout(900)

    return {
        "country": confirmed_country,
        "postcode_entered": postcode,
        "city_value": (await city_el.input_value()).strip(),
        "street_value": (await street_el.input_value()).strip(),
        "house_no_value": final_house_val,
        "city_autofilled": city_autofilled,
        "city_suggested": city_suggested,
        "street_suggested": street_suggested,
        "separate_house_no": house_no_el is not None,
    }
