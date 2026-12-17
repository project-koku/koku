#!/usr/bin/env bash
# Run from a Linux checkout with librdkafka initialized, Podman and python3-yaml.
# Builds locally only. Set ARCHIVE_DIR to also export the image for CI.
set -euo pipefail

cd "$(dirname "$0")/../.."
case "$(uname -m)" in
    aarch64) arch=arm64 ;;
    x86_64) arch=amd64 ;;
    *) echo "Unsupported architecture: $(uname -m)" >&2; exit 1 ;;
esac

if [[ ! -x librdkafka/configure ]]; then
    echo "Run git submodule update --init librdkafka before building" >&2
    exit 1
fi

image="localhost/koku-onprem:$arch"
commit=${GITHUB_SHA:-$(git rev-parse HEAD)}
prefetch=$(mktemp -d)
trap 'rm -rf "$prefetch"' EXIT

# Share the dependency list with the Konflux build.
inputs=$(python3 - <<'PY'
import yaml

with open(".tekton/koku-onprem-push.yaml") as pipeline:
    params = yaml.safe_load(pipeline)["spec"]["params"]
print(next(param["value"] for param in params if param["name"] == "prefetch-input"))
PY
)

# Hermeto 0.65.1. Keep generated files owned by the checkout user.
hermeto() {
    sudo podman run --rm --user "$(id -u):$(id -g)" --env HOME=/tmp \
        --volume "$PWD:/src:z" --workdir /tmp --volume "$prefetch:/prefetch:z" \
        quay.io/konflux-ci/hermeto@sha256:ec67b5def27373dc30fe28a58cba42bf567f07c4fcdf534d217f26bd9463df79 "$@"
}

hermeto fetch-deps --source /src --output /prefetch/output "$inputs"
hermeto generate-env /prefetch/output -o /prefetch/prefetch.env
hermeto inject-files /prefetch/output

# microdnf writes redhat.repo alongside the generated repository files.
sudo podman build --network none --file Dockerfile.onprem \
    --volume "$prefetch:/prefetch:ro,z" \
    --volume "$prefetch/output/deps/rpm/$(uname -m)/repos.d:/etc/yum.repos.d:rw,z" \
    --build-arg GIT_COMMIT="$commit" --build-arg IMAGE_NAME="${IMAGE:-koku-onprem}" \
    --tag "$image" .

if [[ -n ${ARCHIVE_DIR:-} ]]; then
    sudo podman save "$image" > "$ARCHIVE_DIR/$arch.tar"
fi
