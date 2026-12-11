# Edge SI API server (FastAPI + OR-Tools). The model runs in the separate "ollama" service.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    EDGE_SI_OLLAMA_HOST=http://ollama:11434 \
    EDGE_SI_DATA_DIR=/app/edge_si_data

WORKDIR /app

# Install dependencies first so code changes don't re-download ortools.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY edge_si ./edge_si
COPY scripts ./scripts
COPY main.py run_server.py ./

# Run as a non-root user; the ledger, users and JWT secret live in the data volume.
RUN useradd --create-home --uid 1000 edgesi \
    && mkdir -p /app/edge_si_data \
    && chown -R edgesi:edgesi /app
USER edgesi
VOLUME ["/app/edge_si_data"]

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"

CMD ["python", "main.py", "--host", "0.0.0.0", "--port", "8000"]
