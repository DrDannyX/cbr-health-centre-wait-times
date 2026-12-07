FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WAIT_TIMES_DATA=/data

WORKDIR /app

# Timezone data for zoneinfo (the app works in Canberra time) and for TZ set by deploy.sh
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*

# deploy.sh passes the build tag (git tag or commit). It changes with every commit, so this step and the app code
# copied below are always rebuilt instead of being reused from Docker's cache.
ARG BUILD_TAG=unknown
RUN echo "$BUILD_TAG" > BUILD_TAG
COPY server.py .
COPY static static

RUN useradd --system --uid 1000 waittimes && mkdir /data && chown waittimes /data
USER waittimes
VOLUME /data
EXPOSE 8050

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8050/api/latest')"

# Standard library only: no dependencies to install. One process: it runs the poller and the web server.
CMD ["python", "server.py", "--host", "0.0.0.0", "--port", "8050"]
