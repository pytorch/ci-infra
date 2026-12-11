# Credential-free sandbox task image.
#
# The pod runs sandboxd, which idles on :9090 until the dispatcher starts task.py through
# it — once per pod. task.py clones a public repo directly and calls Bedrock THROUGH the
# sigv4 proxy, prints the result as JSON, and exits. No state survives the pod. The image
# holds no secrets and no AWS SDK: Bedrock is reached as plain HTTP to the signing proxy,
# which owns the credential.
#
# Built and pushed to the in-cluster Harbor osdc project by the module's deploy.sh
# under a content-hash tag — not built by hand. See the module README.

# sandboxd (kubernetes-sigs/agent-sandbox): the daemon through which the dispatcher starts
# each task. A static binary, pinned by digest.
FROM registry.k8s.io/agent-sandbox/sandboxd:v1.0.10@sha256:91c6c3fef9a3790d0e3c152efc647b36dcf6aaac3728a63770f91a1051553728 AS sandboxd

FROM public.ecr.aws/docker/library/debian:12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        git \
        python3 \
        python3-jsonschema \
    && rm -rf /var/lib/apt/lists/*

# Claude Code, for manifests whose sandbox.harness is claude-code: the native binary from
# downloads.claude.ai, where Anthropic's install.sh gets it, checked against that version's
# manifest.json. Version and checksum move together, with the version pytorch's
# hardened-pr-review-run.yml pins.
ARG CLAUDE_CODE_VERSION=2.1.280
ADD --checksum=sha256:1e08503dbdf3c2cb0d706d32f3408277388d1c76ef108673e8fe42c1b322925b --chmod=0755 \
    https://downloads.claude.ai/claude-code-releases/${CLAUDE_CODE_VERSION}/linux-x64/claude \
    /usr/local/bin/claude

# pi, for the pi harness: installed from the lockfile copied from
# pytorch's .github/actions/pi-agent (pi/SOURCE.md), with integrity hashes and no package
# install scripts. It runs on Node.js, from the official tarball checked against that
# release's SHASUMS256.txt, and its grep and find tools use ripgrep and fd, from their
# GitHub releases with the checksums pytorch's install-tools.sh pins. Each version and
# its checksum move together.
# Node 22 because pi 1.8.0 needs >=22.19.0 and pi's own CI and release builds run only
# on 22. Node 22 support ends 2027-04-30: move to the LTS pi moves to before then.
ARG NODE_VERSION=22.24.0
ADD --checksum=sha256:041b90ba23e6cdf953295aa9eb437e4eba1e161eb492d52b63c1860ae428a463 \
    https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.gz /tmp/node.tar.gz
# pi's grep tool runs rg and its find tool runs fd. Without them on PATH, pi downloads
# them from GitHub on first use, which the sandbox can't reach (and PI_OFFLINE skips),
# so both tools would fail.
ARG RIPGREP_VERSION=15.2.0
ADD --checksum=sha256:33e15bcf1624b25cdd2a55813a47a2f95dbe126268203e76aa6a585d1e7b149c \
    https://github.com/BurntSushi/ripgrep/releases/download/${RIPGREP_VERSION}/ripgrep-${RIPGREP_VERSION}-x86_64-unknown-linux-musl.tar.gz \
    /tmp/ripgrep.tar.gz
ARG FD_VERSION=10.5.0
ADD --checksum=sha256:761c72dc8e120d85b22292063be8a796e2eeb20eb3e4f38b8fa2343ccf3514a7 \
    https://github.com/sharkdp/fd/releases/download/v${FD_VERSION}/fd-v${FD_VERSION}-x86_64-unknown-linux-musl.tar.gz \
    /tmp/fd.tar.gz
COPY pi/ /opt/pi/
RUN tar -xzf /tmp/node.tar.gz -C /usr/local --strip-components=1 --no-same-owner \
        node-v${NODE_VERSION}-linux-x64/bin node-v${NODE_VERSION}-linux-x64/lib \
    && tar -xzf /tmp/ripgrep.tar.gz -C /usr/local/bin --strip-components=1 --no-same-owner \
        ripgrep-${RIPGREP_VERSION}-x86_64-unknown-linux-musl/rg \
    && tar -xzf /tmp/fd.tar.gz -C /usr/local/bin --strip-components=1 --no-same-owner \
        fd-v${FD_VERSION}-x86_64-unknown-linux-musl/fd \
    && rm /tmp/node.tar.gz /tmp/ripgrep.tar.gz /tmp/fd.tar.gz \
    && npm ci --prefix /opt/pi --ignore-scripts --omit=dev --no-fund --no-audit \
    && rm -rf /root/.npm

COPY sandbox.py agent_loop.py harness_common.py claude_harness.py pi_harness.py task.py /usr/local/bin/
RUN chmod 0755 /usr/local/bin/sandbox.py /usr/local/bin/agent_loop.py /usr/local/bin/harness_common.py \
    /usr/local/bin/claude_harness.py /usr/local/bin/pi_harness.py /usr/local/bin/task.py

# task.py imports sandbox.py from the same directory.
ENV PYTHONPATH=/usr/local/bin

COPY --from=sandboxd /usr/local/bin/sandboxd /usr/local/bin/sandboxd
# sandboxd's --root-dir. The task starts in run/, kept empty; the repository is checked
# out to repo/, input files arrive in inputs/, and whatever the task leaves in outputs/
# is returned. The home directory is where trusted files (the manifest's, from the
# default branch) go, such as an agent harness's skills under .claude/.
RUN mkdir -p /workspace/run /workspace/repo /workspace/inputs /workspace/outputs /home/sandbox \
    && chown -R 1000:1000 /workspace /home/sandbox
ENV HOME=/home/sandbox

# UID 1000, non-root. The pod securityContext enforces this too.
USER 1000

ENTRYPOINT ["/usr/local/bin/sandboxd"]
