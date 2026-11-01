FROM python:3.12-slim

ENV TZ=Europe/Budapest
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir .

COPY src/ ./src/
COPY iksAI/ ./iksAI/

# pip install runs before src/ is copied (for layer caching), so the wheel
# contains only metadata. PYTHONPATH makes Python use the actual source files.
ENV PYTHONPATH=/app/src

CMD ["python", "-m", "market_digest_bot"]
