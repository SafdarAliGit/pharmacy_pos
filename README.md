### Pharmacy Pos

for pharmacy store

### Installation

You can install this app using the [bench](https://github.com/frappe/bench) CLI:

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app $URL_OF_THIS_REPO --branch develop
bench install-app pharmacy_pos
```

### Invoice OCR & AI Rectification (single settings pane)

Pharmacy POS can scan a supplier invoice (image or PDF) and create a
draft Purchase Order / Receipt / Invoice from it. All configuration lives
in one panel at `/pharmacy/settings` → **Invoice OCR & AI Rectification**.

- **OCR Engine** — `Tesseract (local, free)` (default) OR a paid cloud
  engine (Google Vision, AWS Textract, Azure Document Intelligence).
- **AI Rectification** — optional LLM post-processor that fixes merged
  cells and missing columns on tricky invoices. Backend: `Ollama
  (local, free, qwen3:1.7b)` OR paid (OpenAI / Anthropic / Google Gemini).
- **Trigger** — AI runs on every scan, only when the rule-based parser
  returns fewer than 2 rows, or only when the user explicitly clicks
  "Retry with AI".

> **Install model: no auto-install.** All commands below are also
> displayed in the Settings panel as collapsible "Requirements" sections
> with copy buttons. Enabling features without installing the matching
> packages will show a clear error on the first scan — nothing gets
> installed in the background.

#### 1. Install the required packages (one-time)

Python packages (into the bench virtualenv):

```bash
bench pip install pytesseract Pillow pdf2image opencv-python-headless rapidfuzz
```

OS packages — pick the row for your distro:

| Platform        | Command |
|-----------------|---------|
| Debian / Ubuntu | `sudo apt-get install -y tesseract-ocr poppler-utils` |
| RHEL / Fedora   | `sudo dnf install -y tesseract poppler-utils` |
| macOS           | `brew install tesseract poppler` |

Extra OCR languages (optional — for Urdu, Hindi, etc.):

```bash
sudo apt-get install -y tesseract-ocr-urd tesseract-ocr-hin
```

Then set `eng+urd` / `eng+hin` in **Pharmacy Settings → Tesseract
Language(s)**.

#### 2. Enable the feature

1. Open **Settings** in the Pharmacy portal (`/pharmacy/settings`).
2. Scroll to **Purchase OCR (Image / PDF Scan)** and turn on
   **Enable Purchase OCR**.
3. Click **Save Settings**.

#### 3. Using OCR

Once enabled, the **OCR Scan** button appears on these pages:

- `/pharmacy/purchase-orders`
- `/pharmacy/purchase-receipts`
- `/pharmacy/purchase-invoices`

The wizard walks you through four steps: **Upload → Review →
Match Items → Finalize**. The matcher fuzzy-links each extracted line
to an existing medicine by name, generic name, salt composition or
barcode; unmatched rows can be resolved manually or by quick-creating
a new medicine.

#### Troubleshooting

- **"Tesseract engine not found"** — run the OS-package command above
  for your distro, then re-scan.
- **"OCR produced no readable text"** — scan is too low-resolution or
  blurry. Try a higher-DPI photo, or disable **Image Preprocessing**
  in Settings if OpenCV can't be installed.
- **PDFs rejected** — `poppler-utils` is missing on the server. Run
  `sudo apt-get install -y poppler-utils` (or the equivalent) and
  retry.
- **Faint headers / columns bleed into one cell** — turn off **Image
  Preprocessing**. Pastel-coloured headers get erased by adaptive
  thresholding. (An AI Rectification post-processor is in development
  to automate this fix — see section below.)

### AI Rectification (preview — not yet active)

An optional LLM post-processor that cleans up OCR output when columns
merge or batch IDs get dropped. The Settings page shows install
commands now so you can prepare the server before the feature ships.

#### Option A — Local LLM (Ollama + qwen3:1.7b, free)

Fully offline. Needs ~1.3 GB disk for the model and ~2 GB RAM.

```bash
# Install Ollama (Linux, needs sudo):
curl -fsSL https://ollama.com/install.sh | sh

# macOS alternative:
brew install --cask ollama

# Pull the model:
ollama pull qwen3:1.7b

# Verify:
curl http://localhost:11434/api/tags
```

#### Option B — Paid LLM (OpenAI / Anthropic / Google Gemini)

No local install. You paste an API key once the feature ships. The SDK
gets installed on first use:

```bash
bench pip install openai                 # OpenAI
bench pip install anthropic              # Anthropic
bench pip install google-generativeai    # Google Gemini
```

#### Option C — Cloud OCR engine (replaces Tesseract)

Alternative to Tesseract for pharmacies with low-contrast or handwritten
invoices.

```bash
bench pip install google-cloud-vision                # Google Vision
bench pip install boto3                              # AWS Textract
bench pip install azure-ai-documentintelligence      # Azure Document Intelligence
```

### Contributing

This app uses `pre-commit` for code formatting and linting. Please [install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/pharmacy_pos
pre-commit install
```

Pre-commit is configured to use the following tools for checking and formatting your code:

- ruff
- eslint
- prettier
- pyupgrade

### License

mit
# pharmacy_pos
