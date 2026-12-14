# ResumeAI backend — runs on a Hugging Face Docker Space (or any container host).
# CPU-only PyTorch keeps the image small enough for free hosting.
FROM python:3.13-slim

# Hugging Face Spaces run containers as uid 1000
RUN useradd -m -u 1000 user
# FORWARDED_ALLOW_IPS: proxies whose X-Forwarded-For/-Proto uvicorn trusts (docs/DEPLOYMENT.md).
# Never "*": it lets any client pick the IP the per-IP rate limits see.
ENV HOME=/home/user \
    PATH=/home/user/.local/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    HF_HOME=/home/user/.cache/huggingface \
    FASTEMBED_CACHE_PATH=/home/user/.cache/fastembed \
    RESUMES_DIR=/home/user/resumes \
    FORWARDED_ALLOW_IPS=127.0.0.1 \
    PORT=7860

WORKDIR /home/user/app

COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir \
      --index-url https://download.pytorch.org/whl/cpu \
      --extra-index-url https://pypi.org/simple \
      -r requirements.txt

USER user

# Bake the ML models (~1.9 GB) into the image so the first upload doesn't download them.
# --build-arg PREFETCH_MODELS=0 skips this: smaller image, models download on first use.
# Copied before the app so code changes don't re-download them.
ARG PREFETCH_MODELS=1
COPY --chown=user scripts/prefetch_models.py /tmp/prefetch_models.py
RUN if [ "$PREFETCH_MODELS" = "1" ]; then python /tmp/prefetch_models.py; fi

COPY --chown=user . .
RUN mkdir -p "$RESUMES_DIR"

EXPOSE 7860
# Readiness: /health answers 200 only when MongoDB does (slim image has no curl)
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT', '7860'), timeout=4)"]
# WEB_CONCURRENCY: web processes (docs/DEPLOYMENT.md#several-web-processes-web_concurrency); 1 when unset
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --workers ${WEB_CONCURRENCY:-1}"]
