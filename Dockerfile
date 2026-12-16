FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# CJK font so Chinese text renders in generated quote PDFs, plus
# DejaVu for the bold Latin text in the composite seal block.
# libatomic1 is needed by Playwright's bundled Node driver: without it
# `playwright install` fails with error 127 (libatomic.so.1 not found)
# before --with-deps gets a chance to install anything.
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-wqy-microhei fonts-dejavu-core libatomic1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Headless browser for candidate deep research (Playwright + Chromium).
# The image gets bigger and the build slower — expected: the worker
# renders JS-heavy candidate sites with a real browser. (ego lite was
# considered first but has no Linux build, so it cannot run on the
# server; Playwright renders the same way.)
RUN playwright install --with-deps chromium

COPY . .

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
