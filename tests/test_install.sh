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

# ---------- 1c. a reinstall keeps what the owner set in .env and saves his compose.override.yaml ----------
printf '#!/bin/sh\necho 8\n' > "$T/bin/nproc"; chmod +x "$T/bin/nproc"
has() { grep -qx "$1" "$T/node2/.env" || fail "$2: no line $1 in .env: $(grep "^${1%%=*}=" "$T/node2/.env")"; }
baks() { find "$T/node2" -name 'compose.override.yaml.bak-*' | wc -l | tr -d ' '; }
again() { (cd "$T" && NODE_DIR="$T/node2" sh "$ROOT/install.sh" --coordinator https://c.invalid --join j_1 --gpu off "$@" 2>&1) || true; }
again --services tts,stt,fetch --mode gentle >/dev/null
for l in GATEWAY_PORT=127.0.0.1:8790 COMPOSE_PROFILES=fetch NODE_MODE=gentle TTS_CPUS=8 STT_THREADS=4 TTS_THREADS=2; do has "$l" "fresh install"; done
# reinstall_keeps_port_profile_mode_and_cpus; the installer's own override is not saved
sed -i -e 's/^GATEWAY_PORT=.*/GATEWAY_PORT=127.0.0.1:9000/' -e 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES="gen, fetch"  # render/' \
  -e 's/^TTS_CPUS=.*/TTS_CPUS=3/' -e 's/^STT_CPUS=.*/STT_CPUS=64/' -e 's/^STT_THREADS=.*/STT_THREADS=6/' -e '/^DIARIZE_THREADS=/d' "$T/node2/.env"
sed -i '1i COMPOSE_PROFILES=old' "$T/node2/.env"   # the last line of a key counts, as for compose
again --services tts,stt >/dev/null
for l in GATEWAY_PORT=127.0.0.1:9000 COMPOSE_PROFILES=gen NODE_MODE=gentle TTS_CPUS=3 STT_THREADS=6 DIARIZE_THREADS=2; do has "$l" "reinstall"; done
has STT_CPUS=8 "more cores than the machine has"
[ "$(baks)" = 0 ] || fail "the installer's own override was saved as the owner's"
# an_explicit_choice_wins: mode, port, fetch
(export GATEWAY_PORT=9100; again --services tts,stt,fetch --mode normal >/dev/null)
has GATEWAY_PORT=127.0.0.1:9100 "GATEWAY_PORT given"; has COMPOSE_PROFILES=fetch,gen "fetch chosen"
grep -q '^NODE_MODE=' "$T/node2/.env" && fail "--mode normal did not win over gentle"
again --light >/dev/null
has TRANSLATE_CPUS=4 "--light"; has TRANSLATE_THREADS=4 "--light"; has TRANSLATE_MEM=4g "--light"
# a_persons_override_is_saved
printf 'services:\n  tts: { scale: 0, profiles: [off] }\n  gen: { mem_limit: 10g }\n' > "$T/node2/compose.override.yaml"
out=$(again --services tts,stt,diarize)
[ "$(baks)" = 1 ] && grep -q "mem_limit: 10g" "$T"/node2/compose.override.yaml.bak-* || fail "the owner's override was lost: $out"
echo "$out" | grep -q "compose.override.yaml збережено" || fail "not a word about the saved override: $out"
[ ! -e "$T/node2/compose.override.yaml" ] || fail "the owner's override is still in force"
echo "reinstall: port, profiles, mode, threads and cores kept, explicit choices win, the owner's override saved ok"

# ---------- 1e. --light carries liltts (bounded, kept on reinstall); --no-liltts / --liltts switch it ----------
get() { sed -n "s/^$1=//p" "$T/node2/.env" | tail -n 1; }
no() { grep -q "^$1=" "$T/node2/.env" && fail "$2: $(grep "^$1=" "$T/node2/.env") in .env"; return 0; }
offs() { sed -n 's/^  \([a-z-]*\): { scale: 0.*/\1/p' "$T/node2/compose.override.yaml" | paste -sd, -; }
rm -rf "$T/node2"
out=$(again --light)
for l in NODE_SERVICES=translate,tts TTS_ENGINES=liltts TTS_DEFAULT_ENGINE=liltts TTS_CPUS=4 TTS_THREADS=4 TTS_MEM=4g \
         TRANSLATE_CPUS=4 TRANSLATE_MEM=4g COMPOSE_FILE=; do
  case "$l" in COMPOSE_FILE=) no COMPOSE_FILE "a light node is CPU only" ;; *) has "$l" "fresh --light" ;; esac
done
[ "$(offs)" = stt,init-stt,diarize ] || fail "--light: services off: $(offs)"
sed -i -e 's/^TTS_CPUS=.*/TTS_CPUS=2/' -e 's/^TTS_MEM=.*/TTS_MEM=5g/' "$T/node2/.env"
again --light >/dev/null
has TTS_CPUS=2 "a person's change survives a reinstall"; has TTS_MEM=5g "a person's change survives a reinstall"
# off: today's light node; kept by a reinstall that says nothing; back with --liltts
again --light --no-liltts >/dev/null
has LILTTS=off "--no-liltts"; has NODE_SERVICES=translate "--light --no-liltts"
[ "$(offs)" = tts,stt,init-stt,diarize ] || fail "--light --no-liltts: services off: $(offs)"
again --light >/dev/null
has LILTTS=off "a reinstall keeps it off"; has NODE_SERVICES=translate "a reinstall keeps it off"
again --light --liltts >/dev/null
no LILTTS "--liltts"; has NODE_SERVICES=translate,tts "--liltts"; has TTS_CPUS=2 "--liltts keeps the change"
# a light node made a full one is not left with the light node's voice service
again --services tts,stt >/dev/null
for k in TTS_ENGINES TTS_DEFAULT_ENGINE; do no $k "light made full"; done
has NODE_SERVICES=translate,tts,stt "light made full"
rm -rf "$T/node2"
again --light --no-liltts >/dev/null   # a fresh one: exactly the light node of before, plus the one line
has LILTTS=off "fresh --light --no-liltts"; has NODE_SERVICES=translate "fresh"; has TTS_CPUS=8 "fresh"; has TTS_THREADS=2 "fresh"
for k in TTS_ENGINES TTS_DEFAULT_ENGINE TTS_MEM; do no $k "--light --no-liltts"; done
# a light node installed before liltts (its .env carries the old .env.example line) gets it by running the installer
printf 'NODE_TOKEN=%032d\nTTS_ENGINES=holos\nTTS_CPUS=8\nTTS_THREADS=2\nNODE_SERVICES=translate\n' 1 > "$T/node2/.env"
again --light >/dev/null
has TTS_ENGINES=liltts "old light node"; has TTS_DEFAULT_ENGINE=liltts "old light node"; has TTS_CPUS=4 "old light node"
has TTS_MEM=4g "old light node"; has NODE_SERVICES=translate,tts "old light node"
# a full node: --no-liltts / --liltts
rm -rf "$T/node2"
again --services tts,stt --no-liltts >/dev/null; has LILTTS=off "full --no-liltts"
again --services tts,stt >/dev/null; has LILTTS=off "a reinstall keeps it off"; no TTS_DEFAULT_ENGINE "full node"
again --services tts,stt --liltts >/dev/null; no LILTTS "full --liltts"
# a release from before liltts: its compose would run Holos in the light node's voice service, so --light stays as it was
cp "$T/rel/compose.yaml" "$T/compose.keep"; cp "$T/rel/SHA256SUMS" "$T/sums.keep"
sed -i '/LILTTS/d' "$T/rel/compose.yaml"
(cd "$T/rel" && sha256sum compose.yaml compose.gpu.yaml Caddyfile prune.sh env.example > SHA256SUMS)
rm -rf "$T/node2"; out=$(again --light)
has NODE_SERVICES=translate "old release"; [ "$(offs)" = tts,stt,init-stt,diarize ] || fail "old release: $(offs)"
echo "$out" | grep -q "LilTTS" || fail "old release: not a word about LilTTS: $out"
cp "$T/compose.keep" "$T/rel/compose.yaml"; cp "$T/sums.keep" "$T/rel/SHA256SUMS"
rm "$T/bin/nproc"
sh "$ROOT/install.sh" --dry-run --light --coordinator https://c.example --join x | grep -q "translate,tts" || fail "--light dry run"
sh "$ROOT/install.sh" --dry-run --light --no-liltts --coordinator https://c.example --join x | grep -q "сервіси translate," || fail "--light --no-liltts dry run"
echo "liltts: light node gets it bounded, choices kept, --no-liltts is the old light node ok"

# ---------- 1d. init-opus: a copy cut off half-way leaves no version, so the next run copies again ----------
python3 - "$ROOT/compose.yaml" "$T/opus" > "$T/init-opus.sh" <<'EOF'
import json, sys   # the command as the container's shell gets it ($$ is compose's $), its folders under a temporary one
line = next(x for x in open(sys.argv[1]) if "/cache/opus-mt/.models-version" in x and "command:" in x)
print(json.loads(line.split("command:", 1)[1])[2].replace("$$", "$").replace("/cache/", sys.argv[2] + "/cache/")
      .replace("/models/", sys.argv[2] + "/models/"))
EOF
mkdir -p "$T/opus/cache/opus-mt/en" "$T/opus/models/opus-mt/en" "$T/opusbin"
echo old > "$T/opus/cache/opus-mt/en/model.bin"; echo 3 > "$T/opus/cache/opus-mt/.models-version"
echo new > "$T/opus/models/opus-mt/en/model.bin"
printf '#!/bin/sh\necho "$*" >> "%s"\n' "$T/opus/chowned" > "$T/opusbin/chown"   # the test may run without root
printf '#!/bin/sh\n: > "%s"\nexit 1\n' "$T/opus/cache/opus-mt/en/model.bin" > "$T/opusbin/cp"   # a full disk
chmod +x "$T/opusbin/"*
opus() { PATH="$T/opusbin:$PATH" OPUS_MODELS_TAG="$1" sh "$T/init-opus.sh"; }
opus 4 && fail "init-opus: a failed copy passed"
[ ! -e "$T/opus/cache/opus-mt/.models-version" ] || fail "init-opus: truncated models still named version $(cat "$T/opus/cache/opus-mt/.models-version")"
rm "$T/opusbin/cp"
opus 3 >/dev/null || fail "init-opus: the copy failed"   # e.g. rolled back to the release with the old models
[ "$(cat "$T/opus/cache/opus-mt/en/model.bin" "$T/opus/cache/opus-mt/.models-version" | tr '\n' ' ')" = "new 3 " ] || fail "init-opus: models not copied again"
opus 3 | grep -q "opus models 3 present" || fail "init-opus: copied the same version again"
grep -qx "65534:65534 /cache" "$T/opus/chowned" || fail "init-opus: the new volume stays root's: translate cannot download punctuation"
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
