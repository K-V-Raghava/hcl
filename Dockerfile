# Build a self-contained demo image with synthetic data and policy search.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MOCK_LLM=true
WORKDIR /app

# Install dependencies first so code edits can reuse this layer.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ app/
COPY frontend/ frontend/
COPY data/docs/ data/docs/
COPY evaluation/ evaluation/
COPY assets/ assets/

# Seed 42 is the generator default; both services read this same snapshot.
RUN python -m app.data.generate --seed 42 && python -m app.retrieval.ingest \
    && useradd --create-home --uid 10001 appuser
USER appuser

# The route returns HTTP 200 even when the database is missing, so check its body too.
HEALTHCHECK --interval=5s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import json, urllib.request; r = json.load(urllib.request.urlopen('http://localhost:8000/health', timeout=2)); assert r['status'] == 'ok' and r['db_exists']"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
