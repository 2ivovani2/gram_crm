FROM python:3.11-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && addgroup --system --gid 10001 gramly \
    && adduser --system --uid 10001 --ingroup gramly --home /app gramly
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY shared ./shared
COPY services/partners/pyproject.toml ./
COPY services/partners/src ./src
COPY services/partners/assets ./assets
COPY services/partners/alembic.ini ./
COPY services/partners/alembic ./alembic
RUN python -m pip install --upgrade "pip>=26.2.1,<27" "setuptools>=84.1.0,<85" \
    && python -m pip install ./shared .
ARG PARTNERS_OWNER_UI_ENABLED=true
ENV PARTNERS_OWNER_UI_ENABLED=${PARTNERS_OWNER_UI_ENABLED}
USER 10001:10001
EXPOSE 8080 9090
CMD ["uvicorn", "gramly_partners.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-proxy-headers", "--no-access-log"]
