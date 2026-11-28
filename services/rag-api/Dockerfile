# Build context is the repository root (the image needs corpus/ as well as the service code).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 CORPUS_ROOT=/srv
WORKDIR /srv/services/rag-api

COPY services/rag-api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY corpus /srv/corpus
COPY eval/questions.yaml eval/run.py /srv/eval/
COPY services/rag-api/app ./app

# a+rX: the build machine's permissions must not decide whether the app can read its own files
RUN useradd --system --uid 10001 app && mkdir -p /srv/eval/results && chown -R app /srv/corpus /srv/eval && chmod -R a+rX /srv
USER app

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=5 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
