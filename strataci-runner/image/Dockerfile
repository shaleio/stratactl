# Optional prebaked runner image (recommended for reproducible runs).
#
# Build + push to ECR, then point the CodeBuild project at it
# (terraform var runner_image = "<acct>.dkr.ecr.<region>.amazonaws.com/strataci-runner:latest").
# With this image the buildspec's install phase is a no-op (tofu + strata present).

FROM python:3.12-slim

ARG TOFU_VERSION=1.13.9
# OpenTofu's published checksum for that zip (tofu_<v>_SHA256SUMS); change both together.
ARG TOFU_SHA256=bc44eb6b06446ba83bd4072114891987f590f66cca712737a7f1147c50c539ce

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl unzip ca-certificates \
    && curl -fsSL "https://github.com/opentofu/opentofu/releases/download/v${TOFU_VERSION}/tofu_${TOFU_VERSION}_linux_amd64.zip" -o /tmp/tofu.zip \
    && echo "${TOFU_SHA256}  /tmp/tofu.zip" | sha256sum -c - \
    && unzip -o /tmp/tofu.zip -d /usr/local/bin tofu \
    && rm -rf /tmp/tofu.zip /var/lib/apt/lists/*

# Install the strata package (CLI + runner share one codebase). The [runner]
# extra adds cryptography for offline bundle-signature verification.
COPY ../../stratactl /opt/stratactl
RUN pip install --no-cache-dir "/opt/stratactl[runner]"

# CodeBuild overrides the command via buildspec; this is the default for local runs.
ENTRYPOINT ["python", "-m", "strata.runner"]
