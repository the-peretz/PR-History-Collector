FROM python:3.12-alpine3.25@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc AS base
RUN apk upgrade --no-cache

FROM base AS build
WORKDIR /app
RUN python -m pip install --no-cache-dir uv==0.13.6
COPY pyproject.toml uv.lock LICENSE README.md ./
RUN uv sync --frozen --no-dev --all-extras --no-install-project
COPY src/ src/
RUN uv sync --frozen --no-dev --all-extras --no-editable

FROM base
WORKDIR /app
COPY --from=build /app/LICENSE /app/LICENSE
COPY --from=build /app/.venv /app/.venv
# Empty named volumes inherit these subdirectories on first use.
RUN addgroup -g 10001 collector && adduser -D -u 10001 -G collector collector \
    && install -d -o collector -g collector -m 0700 /state/private /history/private
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
# Check native wheels, runtime imports and volume permissions on each target platform.
RUN --network=none python -c "import os, sqlite3, ssl, psycopg, fastmcp, portal.api, mcp_server.server; \
    assert os.getuid() == os.getgid() == 10001; \
    assert all(os.access(path, os.W_OK) for path in ('/state/private', '/history/private'))"
CMD ["portal-api"]
