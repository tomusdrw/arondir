FROM python:3.15-slim-trixie AS build
WORKDIR /src
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/*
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
COPY README.md LICENSE pyproject.toml ./
COPY arondir ./arondir
RUN pip wheel --no-cache-dir --wheel-dir /wheels .

FROM python:3.15-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends \
      bubblewrap ca-certificates git gh python3 tini \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system credential.https://github.com.helper '!gh auth git-credential' \
    && useradd --uid 10001 --create-home --shell /bin/bash arondir \
    && install -d -o arondir -g arondir -m 0700 /var/lib/arondir
COPY --from=build /usr/local/bin/opencode /usr/local/bin/
COPY --from=build /wheels /tmp/wheels
RUN pip install --no-cache-dir --no-index --find-links=/tmp/wheels arondir-worker && rm -rf /tmp/wheels
COPY deploy/licenses/opencode-LICENSE /usr/share/doc/opencode/copyright
COPY deploy/container-entrypoint /usr/local/bin/arondir-container
ENV HOME=/home/arondir ARONDIR_CONFIG=/etc/arondir/config.toml
USER 10001:10001
WORKDIR /home/arondir
ENTRYPOINT ["/usr/bin/tini", "-g", "--", "/usr/local/bin/arondir-container"]
CMD ["serve"]
