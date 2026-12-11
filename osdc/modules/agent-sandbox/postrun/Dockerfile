# Post-run service image (postrun.py). Writes each finished task's record and output
# files to its cluster's run-record bucket, with the pod's write-only IRSA role.
#
# Its own image, like the dispatcher's: boto3 is here and nowhere else, and the
# dispatcher image keeps no AWS SDK. Built and pushed by the module's deploy.sh under a
# content-hash tag.
FROM public.ecr.aws/docker/library/debian:12-slim

# boto3 from apt rather than pip, so the image keeps the no-pip property the dispatcher's
# has. It is here for SigV4 and the IRSA web-identity exchange, which the standard library
# does not do.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        python3 \
        python3-boto3 \
    && rm -rf /var/lib/apt/lists/*

COPY postrun.py /usr/local/lib/sandbox-postrun/

# UID 1000, non-root. The pod securityContext enforces this too.
USER 1000

EXPOSE 8080
ENTRYPOINT ["python3", "/usr/local/lib/sandbox-postrun/postrun.py"]
