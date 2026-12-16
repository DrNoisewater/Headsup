FROM python:3.12-slim

# tzdata so "America/New_York" works; nothing else needed (stdlib only)
RUN pip install --no-cache-dir tzdata \
 && useradd --uid 1000 --create-home headsup \
 && mkdir -p /config /data && chown headsup /data

WORKDIR /app
COPY headsup ./headsup
USER headsup

ENV PYTHONUNBUFFERED=1 HEADSUP_CONFIG=/config/config.toml
EXPOSE 8080
HEALTHCHECK --interval=5m --timeout=10s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=5)" || exit 1
CMD ["python", "-m", "headsup"]
