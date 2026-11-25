FROM python:3.11-slim-bookworm AS runtime

RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN addgroup --system --gid 10001 gramly \
    && adduser --system --uid 10001 --ingroup gramly --home /app gramly

WORKDIR /app
COPY shared ./shared
COPY services/welcome/pyproject.toml ./
COPY services/welcome/src ./src
COPY services/welcome/assets ./assets
COPY services/crm/static/learning/00-hello-intro-v1.mp4 ./assets/learning/
COPY services/welcome/alembic.ini ./
COPY services/welcome/alembic ./alembic
RUN python -m pip install --upgrade "pip>=26.2.1,<27" "setuptools>=84.1.0,<85" \
    && python -m pip install ./shared .

USER 10001:10001
EXPOSE 8080
CMD ["uvicorn", "gramly_welcome.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers", "--timeout-keep-alive", "120"]
