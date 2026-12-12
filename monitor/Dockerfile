FROM python:3.11-slim

# curl-cffi needs gcc + libcurl for the C extension
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates gcc libcurl4-openssl-dev \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY mercari_monitor.py mercari_bot.py mercari_config.json ./

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENV PYTHONUNBUFFERED=1

ENTRYPOINT ["/entrypoint.sh"]
