# node-updater: updates this node to a signed GitHub release of voxarbor/node (docs/updater.md). The only service with
# the docker socket. Pinned tools: docker CLI (static), compose plugin, cosign; checksums verified at build time.
FROM python:3.12.16-slim
ARG DOCKER_VERSION=29.10.2
ARG DOCKER_SHA256=6813af07af22b513006ef8c5a06ce9de8e19342274fdd300999ebd11ef5501d9
ARG COMPOSE_VERSION=v5.8.1
ARG COMPOSE_SHA256=cf2713394ca63900da5d00e0be12045634cea93a504e1ab2f2ae24eed7f2d359
ARG COSIGN_VERSION=v3.1.7
ARG COSIGN_SHA256=51c91de4d1a42872db0067b48518175e8cb08f6c1d53c21bdc8cb1c552f53afe
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL --retry 10 --retry-all-errors -o /tmp/d.tgz https://download.docker.com/linux/static/stable/x86_64/docker-${DOCKER_VERSION}.tgz \
    && echo "${DOCKER_SHA256}  /tmp/d.tgz" | sha256sum -c \
    && tar xzf /tmp/d.tgz -C /tmp docker/docker && mv /tmp/docker/docker /usr/local/bin/docker && rm -rf /tmp/d.tgz /tmp/docker \
    && mkdir -p /usr/local/lib/docker/cli-plugins \
    && curl -fsSL --retry 10 --retry-all-errors -o /usr/local/lib/docker/cli-plugins/docker-compose \
       https://github.com/docker/compose/releases/download/${COMPOSE_VERSION}/docker-compose-linux-x86_64 \
    && echo "${COMPOSE_SHA256}  /usr/local/lib/docker/cli-plugins/docker-compose" | sha256sum -c \
    && curl -fsSL --retry 10 --retry-all-errors -o /usr/local/bin/cosign https://github.com/sigstore/cosign/releases/download/${COSIGN_VERSION}/cosign-linux-amd64 \
    && echo "${COSIGN_SHA256}  /usr/local/bin/cosign" | sha256sum -c \
    && chmod +x /usr/local/lib/docker/cli-plugins/docker-compose /usr/local/bin/cosign
ARG VOXARBOR_NODE_RELEASE=dev
ENV UPDATER_RELEASE=${VOXARBOR_NODE_RELEASE} HOME=/tmp PYTHONUNBUFFERED=1
WORKDIR /app
# Sigstore's trusted root, fetched through TUF at build time (fresh with every updater release, the ARG above busts the
# cache): signatures are then verified offline, a node does not depend on reaching the TUF mirror (live TUF stays the
# fallback when this root is too old for a newer certificate)
RUN echo "release ${VOXARBOR_NODE_RELEASE}" && HOME=/tmp/b cosign initialize >/dev/null \
    && cp /tmp/b/.sigstore/root/tuf-repo-cdn.sigstore.dev/targets/trusted_root.json /app/trusted_root.json \
    && rm -rf /tmp/b
COPY updater.py VERSION ./
# root: the docker socket's group differs between hosts (Linux, WSL, Docker Desktop)
CMD ["python", "updater.py"]
