#!/bin/sh
# install.sh against fake docker and curl (no network, nothing installed):
#   sh tests/test_install.sh            (from the repository root; CI: .github/workflows/checks.yml)
# Checks: a failed image pull stops the installation; .env is 0600 and never readable by others while written;
# --uninstall honours --dry-run and refuses folders that are not a node; plain http only for this machine.
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin" "$T/rel" "$T/home"
fail() { echo "FAIL: $*" >&2; exit 1; }

# ---------- a fake release (the signature check is the fake docker's cosign run: it passes) ----------
for f in compose.yaml compose.gpu.yaml Caddyfile prune.sh; do cp "$ROOT/$f" "$T/rel/$f"; done
cp "$ROOT/.env.example" "$T/rel/env.example"
DIG="ghcr.io/voxarbor/node-tts@sha256:$(printf '%064d' 1)"
cat > "$T/rel/manifest.json" <<EOF
{
 "version": "v0.0.1",
 "images": {
  "ghcr.io/voxarbor/node-tts:v0.0.1": "$DIG"
 }
}
EOF
(cd "$T/rel" && sha256sum compose.yaml compose.gpu.yaml Caddyfile prune.sh env.example > SHA256SUMS)
: > "$T/rel/SHA256SUMS.sigstore.json"; : > "$T/rel/manifest.json.sigstore.json"

# curl: -o FILE URL -> copies the release file by its name
cat > "$T/bin/curl" <<EOF
#!/bin/sh
out=""; url=""
while [ \$# -gt 0 ]; do case "\$1" in -o) out="\$2"; shift ;; -*) ;; *) url="\$1" ;; esac; shift; done
cp "$T/rel/\$(basename "\$url")" "\$out"
EOF
# docker: info / compose version / cosign run succeed; pull fails when FAIL_PULL=1; .env modes are recorded
cat > "$T/bin/docker" <<EOF
#!/bin/sh
echo "\$*" >> "$T/docker.log"
[ -f .env ] && stat -c '%a' .env >> "$T/envmodes"
case "\$1 \${2:-}" in
  "info "*) exit 0 ;;
  "compose version") exit 0 ;;
  "compose config") echo "ghcr.io/voxarbor/node-tts:v0.0.1"; exit 0 ;;
  "run "*) exit 0 ;;
  "pull "*) [ "\${FAIL_PULL:-}" = 1 ] && exit 1; exit 0 ;;
  "tag "*) exit 0 ;;
  "compose "*) exit 0 ;;
esac
exit 0
EOF
# sleep: no waiting in the pull retries
printf '#!/bin/sh\nexit 0\n' > "$T/bin/sleep"
chmod +x "$T/bin/"*
export PATH="$T/bin:$PATH" HOME="$T/home"

# ---------- 1. a failed pull stops the installation; nothing of the node is switched (audit #26) ----------
umask 022
run_install() { (cd "$T" && NODE_DIR="$T/node" sh "$ROOT/install.sh" --coordinator https://c.invalid --join j_1 \
                 --services stt --gpu off 2>&1); }
out=$(FAIL_PULL=1 run_install) && fail "install went on after a failed pull: $out"
echo "$out" | grep -q "не вдалося завантажити образ ghcr.io/voxarbor/node-tts:v0.0.1" || fail "no pull error: $out"
grep -q "compose up" "$T/docker.log" && fail "compose up ran after a failed pull"
[ ! -e "$T/node/compose.yaml" ] && [ ! -e "$T/node/.env" ] || fail "a failed fresh install left node files"
[ ! -e "$T/node/.install-new" ] || fail "staging folder left behind"
# a full run (it stops at the connector wait: the fake node never connects) puts the files in place
out=$(run_install) && fail "the fake node connected?"
[ -f "$T/node/compose.yaml" ] && [ "$(stat -c '%a' "$T/node/.env")" = 600 ] || fail "files not switched: $out"
grep -qv '^600$' "$T/envmodes" && fail ".env was readable by others at some point: $(sort -u "$T/envmodes" | tr '\n' ' ')"
[ ! -e "$T/node/.env.new" ] || fail ".env.new left behind"
# a reinstall that fails half-way leaves the running node's files and settings as they were
echo "# the running node" >> "$T/node/compose.yaml"; echo "MINE=1" >> "$T/node/.env"
before=$(cat "$T/node/compose.yaml" "$T/node/.env" | sha256sum)
out=$(FAIL_PULL=1 run_install) && fail "reinstall went on after a failed pull"
[ "$(cat "$T/node/compose.yaml" "$T/node/.env" | sha256sum)" = "$before" ] || fail "a failed reinstall changed the node's files"
[ ! -e "$T/node/.install-new" ] || fail "staging folder left behind after a failed reinstall"
echo "failed pull: nothing switched, reinstall keeps the node; .env 0600 all the time ok"

# reinstall_removes_a_leftover_pending: an old unfinished update is not rolled back over the version installed now
mkdir -p "$T/node/.updater/prev"; echo '{"from": "v0.0.0", "to": "v0.0.1"}' > "$T/node/.updater/prev/pending.json"
out=$(FAIL_PULL=1 run_install) && fail "reinstall went on after a failed pull"
[ -e "$T/node/.updater/prev/pending.json" ] || fail "a failed reinstall dropped the running node's pending update"
out=$(run_install) && fail "the fake node connected?"
[ ! -e "$T/node/.updater/prev/pending.json" ] || fail "a leftover pending.json survived the reinstall: $out"
echo "reinstall: the leftover of an unfinished update is dropped ok"

# ---------- 1b. GPU: a driver older than the GPU images need (580) installs the CPU variant with a reason ----------
printf '#!/bin/sh\ncase "$*" in *driver_version*) echo "$FAKE_DRV" ;; *name*) echo "RTX Test" ;; *) echo "GPU 0: RTX Test" ;; esac\n' > "$T/bin/nvidia-smi"
chmod +x "$T/bin/nvidia-smi"
out=$(cd "$T" && FAKE_DRV=570.86.15 NODE_DIR="$T/node" sh "$ROOT/install.sh" --coordinator https://c.invalid --join j_1 \
      --services stt 2>&1) || true
echo "$out" | grep -q "застарий" || fail "an old driver was not reported: $out"
grep -q "^COMPOSE_FILE=.*compose.gpu.yaml" "$T/node/.env" && fail "GPU variant with driver 570"
out=$(cd "$T" && FAKE_DRV=596.36 NODE_DIR="$T/node" sh "$ROOT/install.sh" --coordinator https://c.invalid --join j_1 \
      --services stt 2>&1) || true
grep -q "^COMPOSE_FILE=.*compose.gpu.yaml" "$T/node/.env" || fail "no GPU variant with driver 596: $out"
rm -f "$T/bin/nvidia-smi"
echo "GPU driver older than 580: CPU variant with a reason; 596: GPU variant ok"

# ---------- 1c. init-opus: a copy cut off half-way leaves no version, so the next run copies again ----------
python3 - "$ROOT/compose.yaml" "$T/opus" > "$T/init-opus.sh" <<'EOF'
import json, sys   # the command as the container's shell gets it ($$ is compose's $), its folders under a temporary one
line = next(x for x in open(sys.argv[1]) if "/cache/opus-mt/.models-version" in x and "command:" in x)
print(json.loads(line.split("command:", 1)[1])[2].replace("$$", "$").replace("/cache/", sys.argv[2] + "/cache/")
      .replace("/models/", sys.argv[2] + "/models/"))
EOF
mkdir -p "$T/opus/cache/opus-mt/en" "$T/opus/models/opus-mt/en" "$T/opusbin"
echo old > "$T/opus/cache/opus-mt/en/model.bin"; echo 3 > "$T/opus/cache/opus-mt/.models-version"
echo new > "$T/opus/models/opus-mt/en/model.bin"
printf '#!/bin/sh\nexit 0\n' > "$T/opusbin/chown"   # the test may run without root
printf '#!/bin/sh\n: > "%s"\nexit 1\n' "$T/opus/cache/opus-mt/en/model.bin" > "$T/opusbin/cp"   # a full disk
chmod +x "$T/opusbin/"*
opus() { PATH="$T/opusbin:$PATH" OPUS_MODELS_TAG="$1" sh "$T/init-opus.sh"; }
opus 4 && fail "init-opus: a failed copy passed"
[ ! -e "$T/opus/cache/opus-mt/.models-version" ] || fail "init-opus: truncated models still named version $(cat "$T/opus/cache/opus-mt/.models-version")"
rm "$T/opusbin/cp"
opus 3 >/dev/null || fail "init-opus: the copy failed"   # e.g. rolled back to the release with the old models
[ "$(cat "$T/opus/cache/opus-mt/en/model.bin" "$T/opus/cache/opus-mt/.models-version" | tr '\n' ' ')" = "new 3 " ] || fail "init-opus: models not copied again"
opus 3 | grep -q "opus models 3 present" || fail "init-opus: copied the same version again"
echo "init-opus: a copy cut off half-way is done again ok"

# ---------- 2. uninstall: --dry-run touches nothing; odd folders are refused ----------
: > "$T/docker.log"
out=$(NODE_DIR="$T/node" sh "$ROOT/install.sh" --uninstall --dry-run 2>&1) || fail "dry-run uninstall failed: $out"
[ -d "$T/node" ] || fail "dry-run removed the node folder"
grep -q "down" "$T/docker.log" && fail "dry-run ran docker compose down"
for d in / "$T/home" "$T"; do   # the root, $HOME, a folder without a node
  NODE_DIR="$d" sh "$ROOT/install.sh" --uninstall --yes >/dev/null 2>&1 && fail "uninstall accepted $d"
done
ln -s "$T/home" "$T/homelink"
NODE_DIR="$T/homelink/" sh "$ROOT/install.sh" --uninstall --yes >/dev/null 2>&1 && fail "uninstall accepted a link to \$HOME"
[ -d "$T/home" ] || fail "\$HOME removed"
NODE_DIR="$T/node" sh "$ROOT/install.sh" --uninstall --yes >/dev/null 2>&1 || fail "real uninstall failed"
[ ! -e "$T/node" ] || fail "node folder still there"
grep -q "compose --env-file .env down -v --rmi all" "$T/docker.log" || fail "no compose down"
echo "uninstall: dry-run, refused folders, real removal ok"

# ---------- 3. coordinator address: https, plain http only for this machine ----------
sh "$ROOT/install.sh" --dry-run --coordinator http://c.example --join x >/dev/null 2>&1 && fail "http accepted"
for c in https://c.example http://localhost:8000 http://127.0.0.1 "http://[::1]:9"; do
  sh "$ROOT/install.sh" --dry-run --coordinator "$c" --join x >/dev/null 2>&1 || fail "$c refused"
done
echo "coordinator: https only, http for localhost ok"
echo "INSTALL OK"
