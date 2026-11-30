FROM python:3.14-slim

# quiet/peak hours run on local time; tzdata makes TZ env work in the container
RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

# never run as root; data/ arrives via bind mount, owned to match host uid 1000
RUN useradd --create-home --uid 1000 watcher
USER watcher

CMD ["python", "-m", "mcraigs"]
