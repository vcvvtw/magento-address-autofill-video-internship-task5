import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import address_entry as ae
import capture_address_video as cav
from impressum import CompanyStatus


class _FakeControl:
    def __init__(self, *, value: str = "", visible: bool = True, selected_val: str = "US", selected_label: str = "United States"):
        self.value = value
        self.visible = visible
        self.selected_val = selected_val
        self.selected_label = selected_label
        self.clicked = 0
        self.pressed_keys: list[str] = []
        self.typed_chunks: list[str] = []
        self.filled_values: list[str] = []
        self.on_type_callback = None

    async def count(self) -> int:
        return 1 if self.visible else 0

    def nth(self, _idx: int):
        return self

    async def is_visible(self) -> bool:
        return self.visible

    async def scroll_into_view_if_needed(self) -> None:
        return None

    async def click(self) -> None:
        self.clicked += 1

    async def input_value(self) -> str:
        return self.value

    async def fill(self, text: str) -> None:
        self.value = text
        self.filled_values.append(text)

    async def press(self, key: str) -> None:
        self.pressed_keys.append(key)

    async def press_sequentially(self, text: str, delay: float = 0) -> None:
        self.typed_chunks.append(text)
        self.value += text
        if self.on_type_callback:
            self.on_type_callback(self, text)

    async def select_option(self, value: str | None = None, label: str | None = None) -> None:
        if value is not None:
            self.selected_val = value
            self.selected_label = "Deutschland" if value == "DE" else value
        elif label is not None:
            self.selected_label = label

    async def evaluate(self, script: str, arg=None):
        if "selectedOptions" in script:
            return {"value": self.selected_val, "label": self.selected_label}
        if "Array.from(el.options" in script:
            return {"value": "DE", "label": "Deutschland"}
        return None


class _FakeOptionLocator:
    def __init__(self, on_click):
        self._on_click = on_click
        self.clicks = 0

    def nth(self, _idx: int):
        return self

    async def scroll_into_view_if_needed(self) -> None:
        return None

    async def click(self) -> None:
        self.clicks += 1
        self._on_click()


class _FakePage:
    def __init__(self, controls: dict[str, _FakeControl], suggestions_provider, option_click_handler):
        self._controls = controls
        self._suggestions_provider = suggestions_provider
        self._option_click_handler = option_click_handler
        self.waits: list[int] = []
        self.screencast = MagicMock()
        self.screencast.show_actions = AsyncMock()
        self.screencast.start = AsyncMock()
        self.screencast.stop = AsyncMock()

    async def wait_for_timeout(self, ms: int) -> None:
        self.waits.append(int(ms))

    def locator(self, selector: str):
        if "country" in selector:
            return self._controls["country"]
        if "postcode" in selector or "zip" in selector or "postal-code" in selector:
            return self._controls["postcode"]
        if "city" in selector or "ort" in selector or "address-level2" in selector:
            return self._controls["city"]
        if any(tok in selector for tok in ("hausnummer", "house_no", "housenumber", "house-number", "street_number", "Nr")):
            return self._controls.get("house_no") or _FakeControl(visible=False)
        if "street" in selector or "address-line1" in selector:
            return self._controls["street"]
        if ".q-autocomplete-suggestion" in selector or '[role="option"]' in selector:
            return _FakeOptionLocator(lambda: self._option_click_handler(selector))
        return _FakeControl(visible=False)

    async def evaluate(self, script: str, arg=None):
        if "querySelectorAll(sel)" in script:
            return self._suggestions_provider()
        if "qautocomplete" in script.lower() or "chrome-extension://" in script:
            return ["chrome-extension://abcdef1234567890/css/qAutocomplete.css"]
        return None


class TestAddressEntryAndVideoCapture(unittest.TestCase):
    def test_option_matching_and_german_street_normalization(self):
        self.assertTrue(ae.option_matches_target("Münster", "Münster", "Münster"))
        self.assertTrue(ae.option_matches_target(None, "55234 Framersheim", "Framersheim"))
        self.assertTrue(ae.option_matches_target(None, "Framersheim (55234)", "Framersheim"))
        self.assertTrue(ae.option_matches_target("Adalbert-Stifter-Str.", "Adalbert-Stifter-Str., Münster", "Adalbert-Stifter-Str.", street_mode=True))
        self.assertTrue(ae.option_matches_target(None, "Diegelsberger Straße", "Diegelsbergerstr.", street_mode=True))
        self.assertTrue(ae.option_matches_target(None, "Bahnhofstr", "Bahnhofstraße", street_mode=True))
        self.assertFalse(ae.option_matches_target("Am Mittelhafen", "Am Mittelhafen", "Am", street_mode=True))
        self.assertEqual(ae.normalize_german_street_text("Hauptstr."), "hauptstrasse")
        self.assertEqual(ae.normalize_german_street_text("Hauptstr"), "hauptstrasse")

    def test_click_matching_suggestion_prefers_exact_match_over_normalized(self):
        clicked_selectors: list[str] = []

        class _MultiOptLocator:
            def __init__(self):
                self.chosen_idx = None

            def nth(self, idx: int):
                self.chosen_idx = idx
                return self

            async def scroll_into_view_if_needed(self) -> None:
                return None

            async def click(self) -> None:
                clicked_selectors.append(f"idx={self.chosen_idx}")

        opt_loc = _MultiOptLocator()
        page = MagicMock()
        page.evaluate = AsyncMock(
            return_value=[
                {"selector": ".q-autocomplete-suggestion", "index": 0, "val": None, "text": "Bahnhofstr."},
                {"selector": ".q-autocomplete-suggestion", "index": 1, "val": "Bahnhofstraße", "text": "Bahnhofstraße"},
            ]
        )
        page.locator = MagicMock(return_value=opt_loc)
        page.wait_for_timeout = AsyncMock()

        ok = asyncio.run(ae.click_matching_suggestion(page, "Bahnhofstraße", street_mode=True))
        self.assertTrue(ok)
        self.assertEqual(clicked_selectors, ["idx=1"])

    def test_stale_city_before_postcode_does_not_falsely_mark_autofilled(self):
        country = _FakeControl()
        postcode = _FakeControl()
        city = _FakeControl(value="Berlin")
        street = _FakeControl()

        def suggestions():
            if city.value == "Eb" and not street.typed_chunks:
                return [{"selector": ".q-autocomplete-suggestion", "index": 0, "val": "Ebersbach", "text": "55555 Ebersbach"}]
            if street.value == "Di":
                return [{"selector": ".q-autocomplete-suggestion", "index": 0, "val": "Diegelsbergerstr.", "text": "Diegelsbergerstr., Ebersbach"}]
            return []

        def on_opt_click(_sel):
            if city.value == "Eb" and not street.typed_chunks:
                city.value = "Ebersbach"
            elif street.value == "Di":
                street.value = "Diegelsbergerstr."

        page = _FakePage(
            {"country": country, "postcode": postcode, "city": city, "street": street},
            suggestions,
            on_opt_click,
        )
        res = asyncio.run(
            ae.run_address_entry(
                page,
                {"postcode": "73061", "city": "Ebersbach", "street": "Diegelsbergerstr.", "house_no": "24"},
                autofill_wait_ms=800,
            )
        )
        self.assertFalse(res["city_autofilled"])
        self.assertTrue(res["city_suggested"])
        self.assertEqual(res["city_value"], "Ebersbach")

    def test_run_address_entry_city_autofilled_and_street_suggested_trailing_space(self):
        country = _FakeControl()
        postcode = _FakeControl()
        city = _FakeControl()
        street = _FakeControl()

        def on_postcode_type(_ctrl, _txt):
            if postcode.value == "48155":
                city.value = "Münster"

        postcode.on_type_callback = on_postcode_type

        def suggestions():
            if street.value == "Am M":
                return [
                    {
                        "selector": ".q-autocomplete-suggestions .q-autocomplete-suggestion",
                        "index": 0,
                        "val": "Am Mittelhafen",
                        "text": "Am Mittelhafen",
                    }
                ]
            return []

        def on_opt_click(_sel):
            street.value = "Am Mittelhafen "

        page = _FakePage(
            {"country": country, "postcode": postcode, "city": city, "street": street},
            suggestions,
            on_opt_click,
        )

        res = asyncio.run(
            ae.run_address_entry(
                page,
                {"postcode": "48155", "city": "Münster", "street": "Am Mittelhafen", "house_no": "56"},
            )
        )
        self.assertTrue(res["city_autofilled"])
        self.assertFalse(res["city_suggested"])
        self.assertTrue(res["street_suggested"])
        self.assertEqual(city.typed_chunks, [])
        self.assertEqual(street.typed_chunks, ["A", "m", " ", "M", "56"])
        self.assertEqual(res["street_value"], "Am Mittelhafen 56")
        letter_waits = [w for w in page.waits if 500 <= w <= 700]
        self.assertGreaterEqual(len(letter_waits), 4)

    def test_run_address_entry_city_not_autofilled_and_separate_house_no(self):
        country = _FakeControl()
        postcode = _FakeControl()
        city = _FakeControl()
        street = _FakeControl()
        house_no = _FakeControl()

        def suggestions():
            if city.value == "Ebe" and not street.typed_chunks:
                return [
                    {
                        "selector": ".q-autocomplete-suggestions .q-autocomplete-suggestion",
                        "index": 0,
                        "val": "Ebersbach",
                        "text": "Ebersbach",
                    }
                ]
            if street.value == "Di":
                return [
                    {
                        "selector": ".q-autocomplete-suggestions .q-autocomplete-suggestion",
                        "index": 0,
                        "val": "Diegelsbergerstr.",
                        "text": "Diegelsbergerstr., Ebersbach",
                    }
                ]
            return []

        def on_opt_click(_sel):
            if city.value == "Ebe" and not street.typed_chunks:
                city.value = "Ebersbach"
            elif street.value == "Di":
                street.value = "Diegelsbergerstr."

        page = _FakePage(
            {"country": country, "postcode": postcode, "city": city, "street": street, "house_no": house_no},
            suggestions,
            on_opt_click,
        )

        res = asyncio.run(
            ae.run_address_entry(
                page,
                {"postcode": "73061", "city": "Ebersbach", "street": "Diegelsbergerstr.", "house_no": "24"},
                autofill_wait_ms=900,
            )
        )
        self.assertFalse(res["city_autofilled"])
        self.assertTrue(res["city_suggested"])
        self.assertTrue(res["street_suggested"])
        self.assertTrue(res["separate_house_no"])
        self.assertEqual(city.typed_chunks, ["E", "b", "e"])
        self.assertEqual(street.typed_chunks, ["D", "i"])
        self.assertEqual(res["street_value"], "Diegelsbergerstr.")
        self.assertEqual(res["house_no_value"], "24")

    def test_select_companies_without_video_uses_parameterized_sql(self):
        cur = MagicMock()
        cur.fetchall.return_value = [{"id": 1, "company_name": "ACME GmbH"}]
        cur.__enter__ = MagicMock(return_value=cur)
        cur.__exit__ = MagicMock(return_value=False)
        conn = MagicMock()
        conn.cursor.return_value = cur

        rows = cav.select_companies_without_video(conn, company="ACME GmbH", limit=3)
        self.assertEqual(len(rows), 1)
        sql, params = cur.execute.call_args[0]
        self.assertIn("LEFT JOIN videos v ON v.company_name = c.company_name", sql)
        self.assertIn("%s", sql)
        self.assertNotIn("ACME GmbH", sql)
        self.assertEqual(params, ("ACME GmbH", 3))
        self.assertEqual(cav.select_companies_without_video(conn, limit=0), [])

    def test_ensure_company_address_preserves_non_empty_and_runs_impressum_fallback(self):
        conn = MagicMock()
        cur = MagicMock()
        cur.__enter__ = MagicMock(return_value=cur)
        cur.__exit__ = MagicMock(return_value=False)
        conn.cursor.return_value = cur

        full_row = {
            "id": 1,
            "company_name": "DB Co",
            "postcode": "48155",
            "city": "Münster",
            "street": "Am Mittelhafen",
            "house_no": "56",
            "country": "Germany",
        }
        with patch.object(cav.enrich_companies, "enrich_company") as mock_enrich:
            addr, source, ok = cav.ensure_company_address(conn, full_row)
            mock_enrich.assert_not_called()
            self.assertEqual(source, "DB")
            self.assertTrue(ok)
            self.assertEqual(addr["postcode"], "48155")

        partial_row = {
            "id": 2,
            "company_name": "Imp Co",
            "postcode": "48155",
            "city": None,
            "street": None,
            "house_no": None,
            "raw_json": None,
        }
        refreshed_incomplete = {
            **partial_row,
            "raw_json": {"postal_address": {"postcode": "99999", "city": "Münster", "street": None, "house_no": None}},
        }
        cur.fetchone.return_value = refreshed_incomplete
        with patch.object(cav.enrich_companies, "enrich_company", return_value=CompanyStatus.ADDRESS_INCOMPLETE):
            addr2, src2, ok2 = cav.ensure_company_address(conn, partial_row)
            self.assertEqual(src2, "Impressum")
            self.assertFalse(ok2)
            # Pre-existing postcode "48155" must not be overwritten by extracted "99999"
            self.assertEqual(addr2["postcode"], "48155")
            update_sql, update_params = cur.execute.call_args_list[-1][0]
            self.assertIn("COALESCE(NULLIF(BTRIM(city), ''), %s)", update_sql)
            self.assertIn("status = %s", update_sql)
            self.assertIn(int(CompanyStatus.ADDRESS_INCOMPLETE), update_params)

    def test_verify_extension_loaded_supports_content_script_and_worker(self):
        ctx_worker = MagicMock()
        ctx_worker.service_workers = [MagicMock(url="chrome-extension://kplmnopqrstuvwxyz/bg.js")]
        self.assertEqual(asyncio.run(cav.verify_qwfv_extension_loaded(ctx_worker)), "kplmnopqrstuvwxyz")

        ctx_css = MagicMock()
        ctx_css.service_workers = []
        page_with_css = MagicMock()
        page_with_css.evaluate = AsyncMock(return_value=["chrome-extension://hnlompmomigniplgfbhipibfklfbblof/css/qAutocomplete.css"])
        page_with_css.wait_for_timeout = AsyncMock()
        self.assertEqual(
            asyncio.run(cav.verify_qwfv_extension_loaded(ctx_css, page_with_css)),
            "hnlompmomigniplgfbhipibfklfbblof",
        )

        page_empty = MagicMock()
        page_empty.evaluate = AsyncMock(return_value=[])
        page_empty.wait_for_timeout = AsyncMock()
        with self.assertRaises(RuntimeError):
            asyncio.run(cav.verify_qwfv_extension_loaded(ctx_css, page_empty))

    def test_process_company_records_screencast_uploads_and_updates_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            video_dir = Path(tmp) / "video"
            args = cav.parse_args(
                [
                    "--env-file",
                    str(Path(tmp) / "missing.env"),
                    "--video-dir",
                    str(video_dir),
                    "--server",
                    "http://127.0.0.1:8000",
                    "--width",
                    "1280",
                    "--height",
                    "720",
                ]
            )
            row = {
                "id": 7,
                "company_name": "Demo Shop GmbH",
                "web": "demo.mage-os.org",
                "postcode": "48155",
                "city": "Münster",
                "street": "Am Mittelhafen",
                "house_no": "56",
                "country": "Germany",
            }
            page = MagicMock()
            page.bring_to_front = AsyncMock()
            page.evaluate = AsyncMock()
            page.wait_for_timeout = AsyncMock()
            page.screencast = MagicMock()
            page.screencast.show_actions = AsyncMock()
            page.screencast.start = AsyncMock()

            async def write_fake_video():
                vp = video_dir / "007_Demo_Shop_GmbH.webm"
                vp.write_bytes(b"\x1a\x45\xdf\xa3fake-webm-bytes")

            page.screencast.stop = AsyncMock(side_effect=write_fake_video)
            ctx = MagicMock()
            ctx.pages = [page]
            conn = MagicMock()
            cur = MagicMock()
            cur.__enter__ = MagicMock(return_value=cur)
            cur.__exit__ = MagicMock(return_value=False)
            conn.cursor.return_value = cur

            with patch.object(cav, "_reset_tabs_between_companies", new=AsyncMock(return_value=page)), \
                 patch.object(cav, "deterministic_reach_checkout", new=AsyncMock(return_value=("ready", "ext123", "magento", None))), \
                 patch.object(cav, "run_address_entry", new=AsyncMock(return_value={
                     "country": "Deutschland",
                     "city_autofilled": True,
                     "street_suggested": True,
                 })), \
                 patch.object(cav, "UploadVideo", return_value="http://127.0.0.1:8000/media/007.webm") as mock_upload:
                rec, ext_id = asyncio.run(
                    cav.process_company(
                        conn,
                        ctx,
                        row,
                        args,
                        cdp_url="http://127.0.0.1:9222",
                        extension_id="ext123",
                    )
                )

            self.assertEqual(ext_id, "ext123")
            self.assertEqual(rec["status"], "ok")
            self.assertEqual(rec["address_source"], "DB")
            self.assertEqual(rec["country"], "Deutschland")
            self.assertTrue(rec["city_autofilled"])
            self.assertTrue(rec["street_suggested"])
            self.assertEqual(rec["video_url"], "http://127.0.0.1:8000/media/007.webm")
            page.screencast.show_actions.assert_awaited_once_with(cursor="pointer", duration=600)
            page.screencast.start.assert_awaited_once()
            page.screencast.stop.assert_awaited_once()
            eval_scripts = [call.args[0] for call in page.evaluate.await_args_list if call.args]
            self.assertIn(cav._INSTALL_CLICK_RIPPLE_JS, eval_scripts)
            self.assertIn(cav._REMOVE_CLICK_RIPPLE_JS, eval_scripts)
            mock_upload.assert_called_once()

    def test_validate_extension_dir_requires_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                cav._validate_extension_dir(tmp)
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text('{"manifest_version": 3, "name": "qWFV"}', encoding="utf-8")
            self.assertEqual(cav._validate_extension_dir(tmp), Path(tmp).resolve())

    def test_advance_to_shipping_form_clicks_guest_checkout_even_on_checkout_url(self):
        page = MagicMock()
        page.url = "https://example.de/checkout/"
        page.evaluate = AsyncMock(return_value=None)
        page.wait_for_timeout = AsyncMock()
        guest_btn = MagicMock()
        guest_btn.click = AsyncMock()

        visibility_calls = 0

        async def fake_visible(_page):
            nonlocal visibility_calls
            visibility_calls += 1
            return visibility_calls >= 2

        with patch.object(cav, "_address_controls_visible", side_effect=fake_visible), \
             patch.object(cav, "locate_first_visible", new=AsyncMock(return_value=guest_btn)) as mock_loc:
            reached = asyncio.run(cav._advance_to_shipping_form(page, allow_cart_links=True))

        self.assertTrue(reached)
        guest_btn.click.assert_awaited_once()
        mock_loc.assert_awaited_once_with(page, cav._GUEST_CHECKOUT_BUTTON_SELECTORS)


if __name__ == "__main__":
    unittest.main()
