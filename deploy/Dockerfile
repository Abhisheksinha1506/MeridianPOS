# Build and test:  docker build -f deploy/Dockerfile -t meridian-pos .
# Run:             docker run -p 8443:8443 -v meridian-data:/data -v /path/to/certs:/certs:ro meridian-pos
# /certs must hold server.crt and server.key, readable by UID 10001.

FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml README.md ./
COPY config/ ./config/
COPY meridian_pos/ ./meridian_pos/

FROM base AS test
RUN apt-get update && apt-get install -y --no-install-recommends openssl
COPY deploy/ ./deploy/
COPY tests/ ./tests/
RUN python3 -m unittest discover -s tests -t . -p "test_*.py" && touch /tests-passed

FROM base AS runtime
# This copy makes every image build depend on the tests.
COPY --from=test /tests-passed /tests-passed
RUN useradd --system --uid 10001 --no-create-home meridian \
    && mkdir /data && chown meridian /data \
    && sed -i 's#= data/#= /data/#' config/store_default.ini
USER meridian
VOLUME /data
EXPOSE 8443
HEALTHCHECK --interval=30s --timeout=5s CMD ["python3", "-c", "import ssl, urllib.request as u; u.urlopen('https://127.0.0.1:8443/health', context=ssl._create_unverified_context(), timeout=4)"]
ENTRYPOINT ["python3", "-m", "meridian_pos", "--db", "/data/meridian_pos.db"]
CMD ["waystation", "--host", "0.0.0.0", "--port", "8443", "--tls-cert", "/certs/server.crt", "--tls-key", "/certs/server.key"]
