# The MCP gateway (gateway.py): stdlib Python, like the post-run service. It holds the MCP
# services' credentials, so it runs outside the task pods, on the base nodes.
FROM public.ecr.aws/docker/library/debian:12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        python3 \
    && rm -rf /var/lib/apt/lists/*

COPY gateway.py gateway_registry.py /usr/local/lib/mcp-gateway/

USER 1000
EXPOSE 8080 8081
ENTRYPOINT ["python3", "/usr/local/lib/mcp-gateway/gateway.py"]
