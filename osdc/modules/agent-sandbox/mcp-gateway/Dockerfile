# The MCP gateway (gateway.py): stdlib Python, like the post-run service. It holds the MCP
# services' credentials, so it runs outside the task pods, on the base nodes. PyJWT and
# cryptography sign the GitHub App's token; from apt, not pip, as in dispatcher/Dockerfile.
FROM public.ecr.aws/docker/library/debian:12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        python3 \
        python3-cryptography \
        python3-jwt \
    && rm -rf /var/lib/apt/lists/*

COPY gateway.py gateway_grants.py gateway_credentials.py github_app.py clickhouse_token.py grafana_token.py /usr/local/lib/mcp-gateway/

USER 1000
EXPOSE 8080
ENTRYPOINT ["python3", "/usr/local/lib/mcp-gateway/gateway.py"]
