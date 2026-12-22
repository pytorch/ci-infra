# actions-cache fetcher image (scripts/python/fetcher*.py). Keeps shallow git mirrors of
# the configured repos, builds each new main archive with git archive + pigz, and
# uploads it to this cluster's bucket with the pod's IRSA role. Built and pushed by the
# module's deploy.sh under a content-hash tag (scripts/python/image_tag.py).
FROM public.ecr.aws/docker/library/debian:12-slim

# boto3 from apt rather than pip, so the image has no pip. It is here for SigV4 (uploads
# and presigned URLs) and the IRSA web-identity exchange.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        git \
        pigz \
        python3 \
        python3-boto3 \
    && rm -rf /var/lib/apt/lists/*

COPY fetcher*.py /app/

# The root filesystem is read-only in the pod and /tmp is an emptyDir, so git and boto3
# write their config and caches there.
ENV HOME=/tmp

# UID 1000, non-root. The pod securityContext enforces this too.
USER 1000

EXPOSE 8080
ENTRYPOINT ["python3", "/app/fetcher.py"]
