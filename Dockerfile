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
# Stage 2 — Python dependencies, installed into a venv in their own stage
# so the compiler toolchain (gcc, libpq-dev) never reaches the runtime
# image. Every pinned package ships a manylinux wheel for 3.12; the
# toolchain is only a fallback for a future pin without one.
# Only requirements.txt: dev/test tools (requirements-dev.txt) stay out.
# ---------------------------------------------------------------------------
FROM python:3.12-slim AS deps

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

# ---------------------------------------------------------------------------
# Stage 3 — the app (runtime libraries only).
# ---------------------------------------------------------------------------
FROM python:3.12-slim

WORKDIR /app

# Runtime system libraries.
#
# libmagic1 backs python-magic's upload checks. WeasyPrint runtime deps
# (libpango, libharfbuzz, libpangoft2) are what lets us render report PDFs
# from the actual HTML template — same look as the web view.
# fonts-liberation provides the default sans/serif faces WeasyPrint falls
# back to when the template doesn't declare a custom font.
# psycopg2-binary and asyncpg wheels bundle what they need (no libpq-dev).
RUN apt-get update && apt-get install -y --no-install-recommends \
    libmagic1 \
    libpango-1.0-0 \
    libpangoft2-1.0-0 \
    libharfbuzz0b \
    fonts-liberation \
    fonts-dejavu \
    shared-mime-info \
    && rm -rf /var/lib/apt/lists/*

COPY --from=deps /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

# Copy application code (.dockerignore keeps tests, docs, spreadsheets and
# seed scripts out of the runtime image).
COPY . .

# Prebuilt, content-hashed Tailwind stylesheet from the css stage
# (gitignored locally; TAILWIND_MODE=cdn switches back to the CDN).
COPY --from=css /src/app/static/css/tailwind.css app/static/css/tailwind.css

# Create non-root user for security
RUN useradd -m -u 1000 appuser && chown -R appuser:appuser /app
USER appuser

# Liveness probe for plain Docker / compose (F-26): GET /health on $PORT,
# always healthy in a worker container (no HTTP). Railway ignores this and
# uses the "/health/ready" healthcheck from .railway/railway.ts (web only).
# start-period covers migrations run under the lock on first boot.
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD ["python", "scripts/healthcheck.py"]

# Default command (Railway overrides this with startCommand)
CMD ["python", "scripts/startup.py"]
