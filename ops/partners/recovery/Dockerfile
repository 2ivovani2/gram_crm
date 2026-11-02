FROM ghcr.io/cloudnative-pg/postgresql:17.10-standard-trixie@sha256:78c4fdf165e8ffb1b5b7a7fc6b22b3cf37890a338b4c1c8c4d913896129a86da
USER root
RUN apt-get update && apt-get install -y --no-install-recommends -t trixie barman-cli-cloud \
    && rm -rf /var/lib/apt/lists/*
COPY rehearse.py /opt/recovery/rehearse.py
RUN command -v barman-cloud-restore && command -v barman-cloud-wal-restore \
    && python3 /opt/recovery/rehearse.py --self-check
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PGDATA=/work/pgdata
USER 26:26
WORKDIR /work
ENTRYPOINT ["python3", "/opt/recovery/rehearse.py"]
