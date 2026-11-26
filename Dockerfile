# ---------------------------------------------------------------------------
# Stage 1 — prebuilt Tailwind CSS (speed plan WP4).
# scripts/build_css.py downloads the pinned Tailwind v3.4 standalone binary
# (SHA-256 checked) and scans templates, static JS and app/**/*.py for class
# names. No Node.js, and nothing from this stage reaches the final image
# except the built stylesheet.
# ---------------------------------------------------------------------------
FROM python:3.12-slim AS css

WORKDIR /src
COPY scripts/build_css.py scripts/build_css.py
COPY tailwind.config.js ./
COPY app ./app
RUN python scripts/build_css.py \
    && test -s app/static/css/tailwind.css

# ---------------------------------------------------------------------------
# Stage 2 — the app.
# ---------------------------------------------------------------------------
FROM python:3.12-slim

WORKDIR /app

# Install system dependencies.
#
# WeasyPrint runtime deps (libpango, libharfbuzz, libpangoft2) are what
# lets us render report PDFs from the actual HTML template — same look
# as the web view. fonts-liberation provides the default sans/serif
# faces WeasyPrint falls back to when the template doesn't declare a
# custom font.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libmagic1 \
    libpq-dev \
    gcc \
    libpango-1.0-0 \
    libpangoft2-1.0-0 \
    libharfbuzz0b \
    fonts-liberation \
    fonts-dejavu \
    shared-mime-info \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY . .

# Prebuilt, content-hashed Tailwind stylesheet from the css stage
# (gitignored locally; TAILWIND_MODE=cdn switches back to the CDN).
COPY --from=css /src/app/static/css/tailwind.css app/static/css/tailwind.css

# Create non-root user for security
RUN useradd -m -u 1000 appuser && chown -R appuser:appuser /app
USER appuser

# Default command (Railway overrides this with startCommand)
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
