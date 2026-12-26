FROM python:3.15-slim-trixie AS build
WORKDIR /src
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates libatomic1 && rm -rf /var/lib/apt/lists/*
RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
      amd64) arch=x64; digest=09f44302c10fd036912f59c81fd1aef5df45dd06f649197f9dfc9bbe2a79614e ;; \
      arm64) arch=arm64; digest=5a528f42caf576c6cdece6a191eb273d3db54effa5518e0402684d8f8026aeb6 ;; \
      *) exit 1 ;; \
    esac; \
    curl --fail --location --retry 3 --output /tmp/opencode.tgz \
      "https://github.com/anomalyco/opencode/releases/download/v2.2.5/opencode-linux-${arch}.tar.gz"; \
    echo "$digest  /tmp/opencode.tgz" | sha256sum --check; \
    mkdir -p /tmp/opencode; tar -xf /tmp/opencode.tgz -C /tmp/opencode; \
    install -m 0755 "$(find /tmp/opencode -type f -name opencode)" /usr/local/bin/opencode; \
    rm -rf /tmp/opencode*
RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
      amd64) node_arch=x64; node_digest=a531f5c08156828506cb0db029ef0ed4c4411482a2961763bcb1408ff2dbc0c0 ;; \
      arm64) node_arch=arm64; node_digest=7fee839b2ac4e5f1ed4cf56c2e484b317e9ca8e06b7829fa10ba465a98251e67 ;; \
      *) exit 1 ;; \
    esac; \
    curl --fail --location --retry 3 --output /tmp/node.tgz \
      "https://nodejs.org/dist/v26.15.0/node-v26.15.0-linux-${node_arch}.tar.gz"; \
    echo "$node_digest  /tmp/node.tgz" | sha256sum --check; \
    mkdir -p /opt/pi; \
    tar -xzf /tmp/node.tgz --strip-components=1 -C /opt/pi --exclude='share/man' --exclude='include'; \
    curl --fail --location --retry 3 --output /tmp/pi-autoresearch.tgz \
      "https://registry.npmjs.org/pi-autoresearch/-/pi-autoresearch-2.4.0.tgz"; \
    echo "887aaf5c9d80b8c3cbfc34634b214a694ba9ae1671bdcb6faa9060c2a8fc8dea  /tmp/pi-autoresearch.tgz" | sha256sum --check; \
    mkdir -p /opt/pi/pi-autoresearch; \
    tar -xzf /tmp/pi-autoresearch.tgz --strip-components=1 -C /opt/pi/pi-autoresearch; \
    rm -f /tmp/node.tgz /tmp/pi-autoresearch.tgz
COPY deploy/pi/package.json deploy/pi/package-lock.json /opt/pi/
RUN set -eu; \
    cd /opt/pi; \
    PATH="/opt/pi/bin:$PATH" /opt/pi/bin/npm ci --ignore-scripts --omit=dev --no-audit --no-fund; \
    rm -f /opt/pi/bin/pi; \
    printf '%s\n' \
      '#!/bin/sh' \
      'exec /opt/pi/bin/node /opt/pi/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js "$@"' \
      > /opt/pi/bin/pi; \
    rm -rf /opt/pi/lib/node_modules/npm /opt/pi/lib/node_modules/corepack \
      /opt/pi/bin/npm /opt/pi/bin/npx /opt/pi/bin/corepack /root/.npm; \
    chmod 0755 /opt/pi/bin/node /opt/pi/bin/pi /opt/pi/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js; \
    chmod -R a+rX /opt/pi; \
    PATH="/opt/pi/bin:$PATH" test "$(/opt/pi/bin/pi --version)" = "1.10.0"
COPY README.md LICENSE pyproject.toml ./
COPY arondir ./arondir
# Test subprocesses, including isolated Python invocations from another cwd,
# must import the checked-out project. Never install the worker in this venv.
RUN pip wheel --no-cache-dir --wheel-dir /wheels --group dev . \
    && python -m venv --without-pip /usr/local/share/arondir/test-python \
    && find /wheels -name '*.whl' ! -name 'arondir_worker-*.whl' \
       -exec pip --python /usr/local/share/arondir/test-python install --no-index --no-deps {} + \
    && cd /tmp \
    && /usr/local/share/arondir/test-python/bin/python -c \
       "import importlib.util, httpx, jwt, mcp, pytest, yaml; assert importlib.util.find_spec('arondir') is None" \
    && site=$(/usr/local/share/arondir/test-python/bin/python -c "import sysconfig; print(sysconfig.get_path('purelib'))") \
    && printf '%s\n' /workspace > "$site/workspace.pth"

FROM python:3.15-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends \
      bubblewrap ca-certificates git gh libatomic1 python3 ripgrep tini \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system credential.https://github.com.helper '!gh auth git-credential' \
    && useradd --uid 10001 --create-home --shell /bin/bash arondir \
    && install -d -o arondir -g arondir -m 0700 /var/lib/arondir
COPY --from=build /usr/local/bin/opencode /usr/local/bin/
COPY --from=build /opt/pi /opt/pi
COPY --from=build /usr/local/share/arondir/test-python /usr/local/share/arondir/test-python
COPY --from=build /wheels /tmp/wheels
RUN pip install --no-cache-dir --no-index --find-links=/tmp/wheels arondir-worker && rm -rf /tmp/wheels
COPY deploy/licenses/opencode-LICENSE /usr/share/doc/opencode/copyright
COPY deploy/licenses/pi-LICENSE /usr/share/doc/pi/copyright
COPY deploy/licenses/pi-autoresearch-LICENSE /usr/share/doc/pi-autoresearch/copyright
COPY --from=build /opt/pi/LICENSE /usr/share/doc/nodejs/copyright
COPY deploy/container-entrypoint /usr/local/bin/arondir-container
ENV HOME=/home/arondir ARONDIR_CONFIG=/etc/arondir/config.toml
ENV ARONDIR_WEB_DIR=/var/lib/arondir-web
USER 10001:10001
WORKDIR /home/arondir
ENTRYPOINT ["/usr/bin/tini", "-g", "--", "/usr/local/bin/arondir-container"]
CMD ["serve"]
