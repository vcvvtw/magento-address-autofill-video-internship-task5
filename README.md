# Magento QWFV Address Autofill Video Recorder

Automated PostgreSQL + Playwright Chromium pipeline that ensures company postal addresses (using DeepSeek Impressum extraction when DB fields are incomplete), navigates Magento storefronts to the shipping address form with the unpacked QWFV Chrome extension active in a persistent profile, records the address autofill/autocomplete interaction with pointer and click highlighting via `page.screencast`, uploads videos to the Flask backend, and updates PostgreSQL.

## Prerequisites

- Python 3.11+ (`playwright>=1.59.0` for `page.screencast`)
- Docker Desktop / PostgreSQL + Flask video service
- Playwright-managed Chromium (`python -m playwright install chromium`)

## 1. Install Dependencies & QWFV Extension

Install Python dependencies:

```bash
pip install -r requirements.txt
python -m playwright install chromium
```

Download and extract the QWFV integration Chrome extension into `./extensions/qwfv-integration-chrome-extension-1.0.0/` (must contain `manifest.json`):

```bash
python -c "import urllib.request, zipfile, pathlib; d=pathlib.Path('extensions/qwfv-integration-chrome-extension-1.0.0'); d.mkdir(parents=True, exist_ok=True); urllib.request.urlretrieve('https://download.qaddress.com/test/qwfv-integration-chrome-extension-1.0.0.zip', 'qwfv.zip'); zipfile.ZipFile('qwfv.zip').extractall(d); pathlib.Path('qwfv.zip').unlink()"
```

## 2. Configure Environment & Start Backend

Copy `.env.example` to `.env` and fill in `DEEPSEEK_API_KEY`:

```bash
cp .env.example .env
```

Start PostgreSQL and the Flask upload service (`web` on port `8000`, `db` on port `5432`):

```bash
docker compose up --build -d
```

Import sample companies (`rupp-onlineshop.de`, `samenfest.de`, `helmexpress.com`, `demo.mage-os.org`):

```bash
curl -F "file=@companies.csv" http://127.0.0.1:8000/upload_companies
```

## 3. Run Address Video Capture

Process all companies in `companies` without a row/URL in `videos` using a headed persistent Chrome profile:

```bash
python capture_address_video.py
```

Common options (mirrored via `QWFV_*` and `DB_*` env vars):

```bash
# Process one specific company or limit batch size
python capture_address_video.py --company "demo.mage-os.org"
python capture_address_video.py --limit 2 --stop-on-first

# Custom profile/extension paths and resolution
python capture_address_video.py --extension-dir ./extensions/qwfv-integration-chrome-extension-1.0.0 --profile-dir ./.chrome-profile --width 1280 --height 720 --output results.json
```

Important notes:
- Chromium must run **headed** (`headless=False`) with `launch_persistent_context` and Playwright's bundled Chromium (Chrome/Edge channels ignore unpacked `--load-extension` flags).
- Do not mix `--channel chrome`/`msedge` when loading the unpacked QWFV extension.
- Reusing `--profile-dir` preserves extension state across runs; pass `--fresh-profile` to reset it.

## Output

- Recorded `.webm` clips saved in `./video/` and uploaded via `POST /upload` to the `videos` table.
- Updated `companies` columns (`postcode`, `city`, `street`, `house_no`, `status`, `updated_at`).
- Per-company report written to `results.json` (`company_name`, `status`, `video_path`, `video_url`, `address_source`, `country`, `city_autofilled`, `street_suggested`, `error`).
- A recorded sample run summary is included in [`sample_results.json`](sample_results.json).

## Sample Run

```text
Selected 4 company row(s) without video.
[1/4] rupp-onlineshop.de -> status=ok source=Impressum city_autofilled=False street_suggested=True video_url=http://127.0.0.1:8000/media/rupp-onlineshop_de_6a9c42f3.webm
[2/4] samenfest.de -> status=ok source=Impressum city_autofilled=True street_suggested=True video_url=http://127.0.0.1:8000/media/samenfest_de_a903c14c.webm
[3/4] helmexpress.com -> status=address_incomplete source=Impressum city_autofilled=False street_suggested=False video_url=None
[4/4] demo.mage-os.org -> status=ok source=DB city_autofilled=True street_suggested=True video_url=http://127.0.0.1:8000/media/demo_mage-os_org_d5a067d2.webm
```

## Tests

```bash
python -m unittest discover -s tests -v
# or with pytest:
python -m pytest tests/ -v
```
