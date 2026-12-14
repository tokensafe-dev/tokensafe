# ==============================================================================
# TokenSafe B2B Enterprise On-Premise AI Proxy
# Multi-stage production container with Nuitka C-compilation for IP protection
# ==============================================================================

FROM python:3.11-slim AS builder

WORKDIR /build

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    patchelf \
    python3-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /build/requirements.txt
RUN pip install --no-cache-dir -r /build/requirements.txt nuitka

COPY tokensafe/ /build/tokensafe/
COPY proto/ /build/proto/

# Compile Python proxy entrypoint into a high-performance C native binary
RUN python3 -m nuitka \
    --standalone \
    --onefile \
    --include-package=tokensafe \
    --remove-output \
    --output-dir=/dist \
    --output-filename=tokensafe-proxy \
    tokensafe/proxy.py

# ==============================================================================
# Minimal Production Runner
# ==============================================================================
FROM debian:bookworm-slim AS runner

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -r -u 1000 -d /app tokensafe \
    && mkdir -p /app/data \
    && chown -R tokensafe:tokensafe /app

# Copy compiled native binary from builder stage
COPY --from=builder /dist/tokensafe-proxy /app/tokensafe-proxy
RUN chmod +x /app/tokensafe-proxy

# The container must listen on all interfaces for a published port to reach
# it. That makes the publish mapping the boundary: bind it to 127.0.0.1 on
# the host, or set TOKENSAFE_PROXY_TOKEN so callers must authenticate before
# the proxy uses the server-side provider keys.
ENV TOKENSAFE_HOST=0.0.0.0
ENV PORT=8765
ENV TOKENSAFE_DATA_DIR=/app/data
ENV PYTHONUNBUFFERED=1

USER tokensafe

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD curl -f http://127.0.0.1:8765/health || exit 1

ENTRYPOINT ["/app/tokensafe-proxy"]
CMD ["8765"]
