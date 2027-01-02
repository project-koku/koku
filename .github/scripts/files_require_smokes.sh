#!/usr/bin/env bash
set -euo pipefail

tmp_dir=$(mktemp -d)
context="$tmp_dir/context"
image_tag="koku-smokes-context-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-1}-$$"

cleanup() {
    docker image rm -f "$image_tag" >/dev/null 2>&1 || true
    rm -rf "$tmp_dir"
}
trap cleanup EXIT

mkdir -p "$context"
cp .dockerignore "$context/.dockerignore"
cat > "$tmp_dir/changed-files.json"
cat > "$context/Dockerfile" <<'EOF'
FROM busybox
COPY . /build-context
WORKDIR /build-context
CMD ["sh", "-c", "find . -type f | wc -l"]
EOF

# Under pull_request_target, classify changed path names with the trusted base
# .dockerignore. Never check out or execute files from the pull request.
python3 - "$context" "$tmp_dir/require-smokes" "$tmp_dir/changed-files.json" <<'PY'
import json
import os
import pathlib
import sys

context = pathlib.Path(sys.argv[1])
require_smokes = pathlib.Path(sys.argv[2])
changed_files = json.loads(pathlib.Path(sys.argv[3]).read_text(encoding="utf-8"))
if not isinstance(changed_files, list):
    raise ValueError("changed files must be a JSON array")

forced_paths = {
    ".dockerignore",
    "Dockerfile",
    "deploy/clowdapp.yaml",
    "librdkafka",
}
onprem_build_requirements = {"requirements-build.txt", "requirements-build-1.txt", "requirements-build-2.txt"}
skip_onprem_smokes = os.environ.get("SKIP_MINTMAKER_ONPREM_SMOKES") == "true"
validated_paths = []
for changed_file in changed_files:
    if not isinstance(changed_file, str) or "\x00" in changed_file:
        raise ValueError("changed file path is invalid")

    path_parts = changed_file.split("/")
    if changed_file.startswith("/") or any(part in {"", ".", ".."} for part in path_parts):
        raise ValueError(f"changed file path is unsafe: {changed_file!r}")
    if skip_onprem_smokes and (changed_file in onprem_build_requirements or path_parts[0] == "librdkafka"):
        continue
    validated_paths.append((changed_file, path_parts))

if any(
    path in forced_paths or path.startswith("librdkafka/")
    for path, _ in validated_paths
):
    require_smokes.touch()
    raise SystemExit(0)

for _, path_parts in validated_paths:
    destination = context.joinpath(*path_parts)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.touch()

probe = ".koku-smokes-context-probe"
while probe in {path for path, _ in validated_paths}:
    probe += "_"
(context / probe).touch()
with (context / ".dockerignore").open("a", encoding="utf-8") as dockerignore:
    dockerignore.write(f"\n!/{probe}\n")
PY

if [ -f "$tmp_dir/require-smokes" ]; then
    echo "A workflow or on-prem image input changed; smoke tests are required."
    exit 0
fi

docker build -q -f "$context/Dockerfile" -t "$image_tag" "$context" >/dev/null
included_files=$(docker run --rm "$image_tag" | tr -d '[:space:]')
case "$included_files" in
    ""|*[!0-9]*)
        echo "Docker context probe returned an invalid file count." >&2
        exit 2
        ;;
esac

if [ "$included_files" -gt 1 ]; then
    echo "An image-context file changed; smoke tests are required."
    exit 0
fi

echo "No image-context files changed."
exit 10
