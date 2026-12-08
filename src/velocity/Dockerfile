FROM itzg/mc-proxy:java25

ENV TYPE=VELOCITY

WORKDIR /usr/src/init_data
COPY ./server .
# Set permissions for the server files (user's name is 
# bungeecord in the base image despite using Velocity)
RUN chown -R bungeecord:bungeecord . && \ 
    find . -type d -exec chmod 755 {} + && \
    find . -type f -exec chmod 644 {} +

WORKDIR /

# mc-server-runner gives the proxy the same websocket console the Fabric
# servers get from itzg/minecraft-server, which is how ops sends it commands.
# itzg/mc-proxy execs Java directly and ships no runner, so it is added here:
# a pinned release, checked against its published sha256. TARGETARCH is set
# by BuildKit; the two hashes are from the release's checksums.txt.
ARG MC_SERVER_RUNNER_VERSION=1.18.0
ARG TARGETARCH
RUN case "${TARGETARCH:-amd64}" in \
      amd64) sha=828c8b9cda05923a8fef276767a2b899c572283458e0010b59853ecc496a0846 ;; \
      arm64) sha=0f3f3261cb918fb038cba50654d8f71048dfc20b25da9b2733dd638a00306a14 ;; \
      *) echo "no mc-server-runner checksum for ${TARGETARCH}" >&2; exit 1 ;; \
    esac && \
    curl -fsSL -o /tmp/runner.tgz "https://github.com/itzg/mc-server-runner/releases/download/${MC_SERVER_RUNNER_VERSION}/mc-server-runner_${MC_SERVER_RUNNER_VERSION}_linux_${TARGETARCH:-amd64}.tar.gz" && \
    echo "${sha}  /tmp/runner.tgz" | sha256sum -c - && \
    tar -xzf /tmp/runner.tgz -C /usr/local/bin mc-server-runner && \
    rm /tmp/runner.tgz

COPY ./entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

CMD ["/entrypoint.sh"]

WORKDIR /server