# Git object cache image: the server and the certificate rotator (scripts/python/goc_*.py).
# deploy.sh builds and pushes it under a content-hash tag, with only the runtime files in the
# build context.
FROM public.ecr.aws/docker/library/debian:12-slim

# Python libraries come from apt rather than pip, so the image has no pip.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        git \
        python3 \
        python3-cryptography \
        python3-prometheus-client \
    && rm -rf /var/lib/apt/lists/*

COPY goc_*.py /app/

# The root filesystem is read-only in the pod and /tmp is an emptyDir.
ENV HOME=/tmp

USER 1000

EXPOSE 8443 8444 9090
ENTRYPOINT ["python3", "/app/goc_server.py"]
