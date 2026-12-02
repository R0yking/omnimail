FROM python:3.11-slim

# Optional PostgreSQL driver (only used when DATABASE_URL is set; local SQLite needs zero deps)
RUN pip install --no-cache-dir "psycopg[binary]>=3.2,<4"

RUN useradd -m -u 10001 omnimail
WORKDIR /app

COPY server.py ./
COPY backend ./backend
COPY static ./static

RUN mkdir -p /app/data && chown -R omnimail:omnimail /app
USER omnimail

ENV MAILHUB_HOST=0.0.0.0
ENV MAILHUB_DATA_DIR=/app/data
ENV MAILHUB_TRUST_PROXY=true

VOLUME ["/app/data"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os, urllib.request; p = os.environ.get('PORT') or os.environ.get('MAILHUB_PORT') or '8765'; urllib.request.urlopen(f'http://127.0.0.1:{p}/api/health', timeout=3)" || exit 1

CMD ["python", "server.py"]
