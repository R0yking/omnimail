FROM python:3.11-slim

RUN useradd -m -u 10001 omnimail
WORKDIR /app

COPY server.py ./
COPY backend ./backend
COPY static ./static

RUN mkdir -p /app/data && chown -R omnimail:omnimail /app
USER omnimail

ENV MAILHUB_HOST=0.0.0.0
ENV MAILHUB_PORT=8765
ENV MAILHUB_DATA_DIR=/app/data
ENV MAILHUB_REQUIRE_AUTH=true

VOLUME ["/app/data"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/health', timeout=3)" || exit 1

CMD ["python", "server.py"]
