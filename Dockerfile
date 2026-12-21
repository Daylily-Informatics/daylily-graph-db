# syntax=docker/dockerfile:1

FROM python:3.12-slim-bookworm AS builder

ARG SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0+container
ENV SETUPTOOLS_SCM_PRETEND_VERSION=${SETUPTOOLS_SCM_PRETEND_VERSION}
ENV UV_COMPILE_BYTECODE=1
ENV UV_LINK_MODE=copy

COPY --from=ghcr.io/astral-sh/uv:0.11.16 /uv /uvx /bin/

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY admin ./admin
COPY daylily_tapdb ./daylily_tapdb
COPY schema ./schema

RUN uv sync --frozen --no-dev --extra gui --extra cli --extra aurora

FROM python:3.12-slim-bookworm AS runtime

ENV PATH="/app/.venv/bin:${PATH}"
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# Resolve the exact Bookworm client even after PGDG publishes a newer minor.
ADD https://www.postgresql.org/media/keys/ACCC4CF8.asc /etc/apt/keyrings/pgdg.asc
ENV PATH="/usr/lib/postgresql/18/bin:$PATH"
RUN chmod 0644 /etc/apt/keyrings/pgdg.asc \
    && echo 'deb [signed-by=/etc/apt/keyrings/pgdg.asc,B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8] https://apt-archive.postgresql.org/pub/repos/apt bookworm-pgdg-archive main' > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client-18=18.6-1.pgdg12+2 \
    && for tool in psql pg_dump pg_restore; do test "$("$tool" --version | awk '{print $3}')" = 18.6 || exit 1; done \
    && rm -f /etc/apt/sources.list.d/pgdg.list /etc/apt/keyrings/pgdg.asc \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --system tapdb \
    && useradd --system --gid tapdb --home-dir /app --create-home tapdb

WORKDIR /app

COPY --from=builder --chown=tapdb:tapdb /app /app
COPY --chown=tapdb:tapdb docker/entrypoint.sh /usr/local/bin/tapdb-entrypoint

RUN chmod 0755 /usr/local/bin/tapdb-entrypoint

USER tapdb
EXPOSE 8910

ENTRYPOINT ["tapdb-entrypoint"]
CMD ["python", "-m", "daylily_tapdb.container_entry"]
