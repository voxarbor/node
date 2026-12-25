#!/bin/sh
# CI release safety (audit #19), no network:  sh tests/test_ci.sh
#  - .github/changed.sh sees a service change in an earlier commit of a multi-commit push (HEAD~1 alone missed it)
#  - Dockerfiles fetch sherpa models from our release copy
#  - .github/release_manifest.py refuses a release whose v<tag> image is not the build of the tagged commit
#  - every action of the workflows is pinned by its commit (a moved tag would run in the job that signs releases)
#  - the release has the services' source zip in SHA256SUMS and uploads the minisign signature (VoxArbor Desktop)
#  - the default image tags in compose.yaml, compose.gpu.yaml, .env.example follow VERSION
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
fail() { echo "FAIL: $*" >&2; exit 1; }

# ---------- changed.sh over the whole push ----------
cd "$T" && git init -q r && cd r && git config user.email t@t && git config user.name t
mkdir -p services/tts && echo a > services/tts/f && echo x > README && git add -A && git commit -qm base
before=$(git rev-parse HEAD)
echo b > services/tts/f && git commit -qam "tts change"
echo y > README && git commit -qam "docs only"          # the push = 2 commits, the last one does not touch tts
sh "$ROOT/.github/changed.sh" "$before" HEAD '^services/tts/' || fail "tts change in an earlier commit missed"
sh "$ROOT/.github/changed.sh" "$before" HEAD '^services/stt/' && fail "stt reported changed"
sh "$ROOT/.github/changed.sh" 0000000000000000000000000000000000000000 HEAD '^services/stt/' || fail "zero before must build"
sh "$ROOT/.github/changed.sh" "" HEAD '^x$' || fail "empty before must build"
sh "$ROOT/.github/changed.sh" deadbeefdeadbeefdeadbeefdeadbeefdeadbeef HEAD '^x$' || fail "unknown before must build"
echo "changed.sh: multi-commit push, unknown before ok"

# ---------- release_manifest.py: v<tag> must be the sha-<commit> build ----------
cp "$ROOT/compose.yaml" "$ROOT/compose.gpu.yaml" "$ROOT/Caddyfile" "$ROOT/prune.sh" "$ROOT/.github/release_manifest.py" .
git add -A && git commit -qm files
mkdir -p "$T/bin"
cat > "$T/bin/docker" <<'EOF'
#!/bin/sh
# compose config --images: two node images at the tag; imagetools inspect: digest by tag, MOVED makes v-tags differ
if [ "$1" = compose ]; then printf 'ghcr.io/voxarbor/node-tts:%s\nghcr.io/voxarbor/node-models-opus:3\ncaddy:2.11.7\n' "$VOXARBOR_NODE_TAG"; exit 0; fi
ref=$4; d=1; case "$ref" in *:v*) [ "${MOVED:-}" = 1 ] && d=2 ;; esac
printf '{"digest":"sha256:%064d"}\n' "$d"
EOF
chmod +x "$T/bin/docker"
PATH="$T/bin:$PATH" python3 release_manifest.py v9.9.9 >/dev/null || fail "a consistent release refused"
PATH="$T/bin:$PATH" MOVED=1 python3 release_manifest.py v9.9.9 >/dev/null 2>&1 && fail "a moved v-tag was signed"
echo "release_manifest: refuses a v-tag that is not the commit's build ok"
# ---------- model files come from our own releases (upstream replaced the sherpa embedding in place, 2026-12-07) ----------
grep -n 'k2-fsa/sherpa-onnx/releases/download' "$ROOT"/services/*/Dockerfile && fail "a Dockerfile fetches a model from an upstream release"
echo "Dockerfiles: models from voxarbor/node releases ok"
# ---------- every uses: is a commit, not a tag that its owner can move ----------
uses=$(grep -hE '^[ -]*uses:' "$ROOT"/.github/workflows/*.yml) || fail "no uses: found in the workflows"
bad=$(echo "$uses" | grep -vE 'uses: [A-Za-z0-9._/-]+@[0-9a-f]{40} +# v[0-9.]+$') && fail "actions not pinned by commit: $bad"
echo "workflows: actions pinned by commit ok"
# ---------- VoxArbor Desktop: signed source zip ----------
rel="$ROOT/.github/workflows/release.yml"
grep -q 'SRC_ZIP=voxarbor-node-src-\$GITHUB_REF_NAME\.zip' "$rel" || fail "release.yml: no source zip"
grep -q 'sha256sum .*"\$SRC_ZIP" > SHA256SUMS' "$rel" || fail "release.yml: the source zip is not in SHA256SUMS"
grep -q 'minisign -S .*-t "\$GITHUB_REF_NAME" -m SHA256SUMS' "$rel" || fail "release.yml: SHA256SUMS is not signed with the tag"
before=$(sed '/gh release upload/q' "$rel")   # what runs before anything is uploaded
for line in 'NODE_MINISIGN_PUBKEY: ' 'signed=$(minisign -V -Q -P "$NODE_MINISIGN_PUBKEY" -m SHA256SUMS)' \
            '[ "$signed" = "$GITHUB_REF_NAME" ] || {'; do
  case "$before" in *"$line"*) ;; *) fail "release.yml: the signature is not verified before the upload ($line)" ;; esac
done
upload=$(sed -n '/gh release upload/,/--clobber/p' "$rel")
for f in SHA256SUMS.minisig '"$SRC_ZIP"'; do
  case "$upload" in *"$f"*) ;; *) fail "release.yml: $f is not uploaded" ;; esac
done
echo "release.yml: signed source zip ok"
# ---------- the default image tags (nodes without VOXARBOR_NODE_TAG in .env) are the release in VERSION ----------
want="v$(cat "$ROOT/VERSION")"
for f in compose.yaml compose.gpu.yaml .env.example; do
  tags=$(grep -o 'VOXARBOR_NODE_TAG\(:-\|=\)v[0-9][0-9.]*' "$ROOT/$f" | grep -o 'v[0-9].*' | sort -u)
  [ "$tags" = "$want" ] || fail "$f: default VOXARBOR_NODE_TAG is $(echo $tags), VERSION says $want"
done
echo "compose.yaml, compose.gpu.yaml, .env.example: default tags follow VERSION ok"
echo "CI OK"
