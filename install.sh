#!/bin/sh
# VoxArbor Node installer for Linux and WSL — https://github.com/voxarbor/node (docs/install.md explains every step).
#
#   sh install.sh --coordinator https://<coordinator> --join <code> [--name NAME] [--services tts,stt,diarize,fetch]
#                 [--gpu auto|off] [--mode normal|gentle] [--light] [--no-liltts|--liltts] [--dry-run]
#                 [--uninstall [--yes]] [--help]
#
# Trust: the release's SHA256SUMS and manifest.json are verified with cosign (signed by this repository's release
# workflow); the node files are checked against SHA256SUMS; every image is pulled by the digest the signed manifest
# names. Docker is installed only from Docker's own apt repository, its GPG key checked. No secrets in this file.
set -eu

COORD="__COORDINATOR__"   # a coordinator serving this file may fill this in; otherwise pass --coordinator
REPO="voxarbor/node"
DIR="${NODE_DIR:-$HOME/voxarbor-node}"
PORT="${GATEWAY_PORT:-}"   # empty: 8790, or what the .env of an installed node says
RELEASE="${NODE_RELEASE:-}"   # vX.Y.Z; empty = the newest release
COSIGN="ghcr.io/sigstore/cosign/cosign:v3.1.4@sha256:0f06154836d2de34f887a5c273506d52ca43edaa1d9e53e6510fa78a48f69c2d"
DOCKER_GPG_FPR="9DC858229FC7DD38854AE2D88D81803C0EBFCD88"   # Docker's apt key, as published on docs.docker.com

die() { echo "ПОМИЛКА: $*" >&2; exit 1; }
say() { echo "==> $*"; }
usage() {
  cat <<'HELP'
Встановлення вузла VoxArbor Node (Linux або WSL) і підключення до координатора.

  sh install.sh --coordinator https://<координатор> --join <код> [параметри]

  --coordinator URL     адреса координатора (https://…)
  --join CODE           одноразовий код приєднання з сайту координатора («Мої вузли»)
  --name NAME           назва вузла (типово: ім'я цього комп'ютера)
  --services LIST       tts, stt, diarize (хоча б один) і за бажанням fetch; типово tts,stt,diarize.
                        Переклад працює завжди. fetch — завантаження з YouTube з IP цього ПК.
  --gpu auto|off        auto: відеокарта NVIDIA, якщо Docker її бачить (типово); off: лише процесор
  --mode normal|gentle  gentle — економний режим: одна задача за раз, половина потоків
  --light               легкий вузол: переклад, пунктуація й озвучення LilTTS (без stt, diarize, fetch і
                        відеокарти): переклад до 4 потоків і 4 ГБ пам'яті, озвучення до 4 потоків і 4 ГБ.
                        Такий вузол координатор приймає лише від адміністратора
  --no-liltts           без моделі озвучення LilTTS (LILTTS=off у .env; з --light: лише переклад)
  --liltts              знову увімкнути LilTTS. Без обох параметрів лишається, як було
  --dry-run             лише перевірити параметри, нічого не змінюючи
  --uninstall [--yes]   повністю видалити вузол: контейнери, томи з моделями, образи, теку ~/voxarbor-node
  --help                ця довідка

Змінні: GATEWAY_PORT (8790), NODE_DIR (~/voxarbor-node), NODE_RELEASE (vX.Y.Z).
Повторне встановлення зберігає з .env порт, режим, потоки, ядра й інші профілі, якщо їх не вказати знову.
HELP
}

# ---------- 1. parameters ----------
JOIN=""; NAME=""; WANT="tts,stt,diarize"; GPU_MODE="auto"; MODE=""; DRY=""; UNINSTALL=""; YES=""; LIGHT=""; LT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --join) [ $# -ge 2 ] || die "--join: потрібен код"; JOIN="$2"; shift ;;
    --join=*) JOIN="${1#--join=}" ;;
    --coordinator) [ $# -ge 2 ] || die "--coordinator: потрібна адреса"; COORD="$2"; shift ;;
    --coordinator=*) COORD="${1#--coordinator=}" ;;
    --name) [ $# -ge 2 ] || die "--name: потрібна назва"; NAME="$2"; shift ;;
    --name=*) NAME="${1#--name=}" ;;
    --services) [ $# -ge 2 ] || die "--services: потрібен список"; WANT="$2"; shift ;;
    --services=*) WANT="${1#--services=}" ;;
    --gpu) [ $# -ge 2 ] || die "--gpu: auto або off"; GPU_MODE="$2"; shift ;;
    --gpu=*) GPU_MODE="${1#--gpu=}" ;;
    --mode) [ $# -ge 2 ] || die "--mode: normal або gentle"; MODE="$2"; shift ;;
    --mode=*) MODE="${1#--mode=}" ;;
    --dry-run) DRY=1 ;;
    --light) LIGHT=1 ;;
    --no-liltts) LT=off ;;
    --liltts) LT=on ;;
    --uninstall) UNINSTALL=1 ;;
    --yes|-y) YES=1 ;;
    -h|--help) usage; exit 0 ;;
    *) die "невідомий параметр: $1 (--help)" ;;
  esac
  shift
done

SUDO=""; [ "$(id -u)" = 0 ] || { command -v sudo >/dev/null 2>&1 && SUDO="sudo"; }
docker_cmd() {  # prints "docker" or "sudo docker": whichever may talk to the Docker daemon
  if docker info >/dev/null 2>&1; then echo docker
  elif [ -n "$SUDO" ] && $SUDO docker info >/dev/null 2>&1; then echo "$SUDO docker"
  else return 1; fi
}

# ---------- uninstall: the whole node goes, nothing else on the PC is touched ----------
if [ -n "$UNINSTALL" ]; then
  # the real folder (symlinks and trailing slashes resolved), at least two levels deep, not $HOME, and it must hold a
  # VoxArbor node (compose.yaml of project voxarbor-node or a .env with VOXARBOR_NODE_TAG): checked before anything
  REAL=$(cd "$DIR" 2>/dev/null && pwd -P) || die "немає теки вузла $DIR"
  HOMEREAL=$(cd "$HOME" 2>/dev/null && pwd -P || echo "$HOME")
  case "$REAL" in /*/*) ;; *) die "дивна тека вузла: $REAL, не видаляю" ;; esac
  [ "$REAL" != "$HOMEREAL" ] || die "тека вузла — домашня тека ($REAL), не видаляю"
  grep -qx 'name: voxarbor-node' "$REAL/compose.yaml" 2>/dev/null || grep -q '^VOXARBOR_NODE_TAG=' "$REAL/.env" 2>/dev/null \
    || die "у $REAL немає вузла VoxArbor (compose.yaml проєкту voxarbor-node або .env), не видаляю"
  if [ -n "$DRY" ]; then
    say "сухий прогін: видалив би контейнери, томи й образи проєкту voxarbor-node і теку $REAL"
    exit 0
  fi
  DOCKER=$(docker_cmd) || die "docker не запущений або немає прав"
  say "видаляю вузол: контейнери й томи проєкту voxarbor-node, його образи і теку $REAL"
  if [ -z "$YES" ]; then
    printf 'Продовжити? Введіть yes: '; read -r answer </dev/tty || answer=""
    [ "$answer" = yes ] || die "скасовано"
  fi
  if [ -f "$REAL/compose.yaml" ]; then
    (cd "$REAL" && $DOCKER compose --env-file .env down -v --rmi all --remove-orphans </dev/null) || true
  fi
  $SUDO rm -rf "$REAL"
  say "готово. Docker лишився встановленим"
  exit 0
fi

# LilTTS off: asked now, or LILTTS=off kept in the installed node's .env (the last line counts, as for compose)
LT_OFF=""
if [ "$LT" = off ]; then LT_OFF=1
elif [ -z "$LT" ] && [ -f "$DIR/.env" ]; then
  [ "$(sed -n 's/^LILTTS=//p' "$DIR/.env" | tail -n 1 | sed 's/[[:space:]]#.*//' | tr -d "\"' \t\r" | tr 'OF' 'of')" != off ] || LT_OFF=1
fi
# --light: translation and the LilTTS voice (e.g. next to the coordinator on a server), CPU only; the coordinator decides
# at enroll whether a node like that is allowed (only nodes the admin added), the node just reports its services honestly
if [ -n "$LIGHT" ]; then WANT=""; [ -n "$LT_OFF" ] || WANT=tts; GPU_MODE=off; fi
SERVICES="translate"; OFF=""; FETCH=""; HEAVY=0
for s in $(echo "$WANT" | tr ',' ' '); do
  case "$s" in
    tts|stt|diarize|fetch) ;;
    translate) die "переклад працює завжди, у --services його вказувати не треба" ;;
    *) die "невідомий сервіс: $s (можна: tts, stt, diarize, fetch)" ;;
  esac
done
for s in tts stt diarize; do
  case ",$WANT," in *",$s,"*) SERVICES="$SERVICES,$s"; HEAVY=$((HEAVY + 1)) ;; *) OFF="$OFF $s" ;; esac
done
case ",$WANT," in *",fetch,"*) FETCH=1; SERVICES="$SERVICES,fetch" ;; esac
[ "$HEAVY" -gt 0 ] || [ -n "$LIGHT" ] || die "потрібен хоча б один із tts, stt, diarize: вузол лише з перекладом координатору не потрібен"
case "$GPU_MODE" in auto|off) ;; *) die "--gpu: auto або off" ;; esac
case "$MODE" in ""|normal|gentle) ;; *) die "--mode: normal або gentle" ;; esac
COORD="${COORD%/}"
case "$COORD" in
  https://?*) ;;
  http://localhost|http://localhost[:/]*|http://127.0.0.1|http://127.0.0.1[:/]*|http://\[::1\]*) ;;  # tests on this PC
  http://*) die "координатор лише через https:// (код приєднання й токен не можна слати відкритим текстом)" ;;
  *) die "потрібна адреса координатора: --coordinator https://…" ;;
esac
[ -n "$JOIN" ] || die "потрібен код приєднання: --join <код> (сайт координатора, «Мої вузли»)"
case "$JOIN" in *[!A-Za-z0-9_-]*) die "код приєднання: лише літери, цифри, - і _" ;; esac
NAME=$(printf '%s' "${NAME:-$(hostname 2>/dev/null || true)}" | tr -cd 'A-Za-z0-9._-' | cut -c1-40)
case "$PORT" in *[!0-9]*) die "GATEWAY_PORT: потрібне число" ;; esac
case "$RELEASE" in ''|v[0-9]*.[0-9]*.[0-9]*) ;; *) die "NODE_RELEASE: версія виду v0.16.0" ;; esac
command -v curl >/dev/null 2>&1 || die "немає curl"
command -v sha256sum >/dev/null 2>&1 || die "немає sha256sum"
if [ -n "$DRY" ]; then
  say "сухий прогін: координатор $COORD, вузол «$NAME», сервіси $SERVICES, відеокарта $GPU_MODE, режим ${MODE:-normal (або як у наявному .env)}, тека $DIR"
  exit 0
fi

# ---------- 2. Docker: from Docker's official apt repository only, after checking its signing key ----------
if ! command -v docker >/dev/null 2>&1; then
  ID=$(sed -n 's/^ID=//p' /etc/os-release | tr -d '"'); CODENAME=$(sed -n 's/^VERSION_CODENAME=//p' /etc/os-release | tr -d '"')
  case "$ID" in ubuntu|debian) ;; *) die "Docker не встановлено: поставте його за https://docs.docker.com/engine/install/ і повторіть" ;; esac
  say "встановлюю Docker з download.docker.com ($ID $CODENAME), спершу звіряю ключ репозиторію"
  $SUDO apt-get update -qq </dev/null && $SUDO apt-get install -y -qq ca-certificates curl gnupg </dev/null >/dev/null
  key=$(mktemp); curl -fsSL "https://download.docker.com/linux/$ID/gpg" -o "$key"
  fpr=$(gpg --show-keys --with-colons "$key" | awk -F: '/^fpr/ {print $10; exit}')
  [ "$fpr" = "$DOCKER_GPG_FPR" ] || die "ключ репозиторію Docker не той ($fpr)"
  $SUDO install -m 0755 -d /etc/apt/keyrings && $SUDO gpg --dearmor --yes -o /etc/apt/keyrings/docker.gpg "$key" && rm -f "$key"
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/$ID $CODENAME stable" \
    | $SUDO tee /etc/apt/sources.list.d/docker.list >/dev/null
  $SUDO apt-get update -qq </dev/null
  $SUDO apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-compose-plugin </dev/null >/dev/null
  $SUDO systemctl enable --now docker >/dev/null 2>&1 || $SUDO service docker start >/dev/null 2>&1 || true
fi
DOCKER=$(docker_cmd) || die "docker не запущений або немає прав (sudo, або користувач у групі docker)"
$DOCKER compose version >/dev/null 2>&1 || die "немає docker compose v2 (пакет docker-compose-plugin)"

# ---------- 3. GPU: used when Docker can reach an NVIDIA card (nvidia-container-toolkit) ----------
GPU=""
if [ "$GPU_MODE" = auto ]; then
  SMI=$(command -v nvidia-smi || true); [ -n "$SMI" ] || [ ! -x /usr/lib/wsl/lib/nvidia-smi ] || SMI=/usr/lib/wsl/lib/nvidia-smi
  DRV=$([ -n "$SMI" ] && "$SMI" --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -n 1 || true)
  if [ -n "$SMI" ] && $DOCKER run --rm --gpus all ubuntu:24.04 nvidia-smi -L </dev/null >/dev/null 2>&1; then
    if [ -n "$DRV" ] && [ "${DRV%%.*}" -lt 580 ] 2>/dev/null; then   # = x-gpu-min-driver in compose.gpu.yaml (CUDA 13.2)
      say "драйвер NVIDIA $DRV застарий для відеокарти (потрібен 580 або новіший) — поки все на процесорі; оновіть драйвер і запустіть установлення ще раз"
    else
      GPU=1; say "відеокарта: $("$SMI" --query-gpu=name --format=csv,noheader | head -n 1) — розпізнавання, озвучення й мовці на ній"
    fi
  else say "відеокарта NVIDIA для Docker не знайдена — усе на процесорі"; fi
fi

# ---------- 4. release: check the signatures, then the files ----------
if [ -n "$RELEASE" ]; then BASE="https://github.com/$REPO/releases/download/$RELEASE"
else BASE="https://github.com/$REPO/releases/latest/download"; fi
# audit #26: everything is prepared in a staging folder (release files, .env, images); the node's own files are
# switched only after all of it succeeded, so a failed reinstall leaves the running node as it was
mkdir -p "$DIR"
STAGE="$DIR/.install-new"
rm -rf "$STAGE" && mkdir "$STAGE" && cd "$STAGE"
trap 'rm -rf "$STAGE"' EXIT
say "завантажую реліз і перевіряю підпис (cosign)"
for f in SHA256SUMS SHA256SUMS.sigstore.json manifest.json manifest.json.sigstore.json; do
  curl -fsSL "$BASE/$f" -o "$f" || die "не вдалося завантажити $f"
done
TAG=$(sed -n 's/^ *"version": *"\(v[0-9][0-9.]*\)".*/\1/p' manifest.json | head -n 1)
[ -n "$TAG" ] || die "manifest.json без версії"
for f in SHA256SUMS manifest.json; do   # signer must be this repository's release workflow at this very tag
  $DOCKER run --rm -v "$STAGE:/w" -w /w "$COSIGN" verify-blob "$f" --bundle "$f.sigstore.json" \
    --certificate-identity "https://github.com/$REPO/.github/workflows/release.yml@refs/tags/$TAG" \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com </dev/null >/dev/null 2>&1 \
    || die "$f: підпис релізу не підтверджено"
done
FILES="compose.yaml Caddyfile env.example prune.sh"; [ -z "$GPU" ] || FILES="$FILES compose.gpu.yaml"
for f in $FILES; do   # each file must match its line in the signed SHA256SUMS
  curl -fsSL "$BASE/$f" -o "$f" || die "не вдалося завантажити $f"
  grep -q "^$(sha256sum "$f" | cut -d' ' -f1)  $f\$" SHA256SUMS || die "$f: контрольна сума не збігається"
done
# a release from before LilTTS knows no such engine: its voice service would be Holos, too big for a light node
if [ -n "$LIGHT" ] && [ -z "$LT_OFF" ] && ! grep -q LILTTS compose.yaml; then
  say "реліз $TAG ще без LilTTS: легкий вузол ставиться лише з перекладом"
  SERVICES=translate; OFF=" tts stt diarize"; LT_OFF=1
fi
chmod 755 prune.sh
chmod 644 compose.yaml Caddyfile env.example SHA256SUMS manifest.json; [ -z "$GPU" ] || chmod 644 compose.gpu.yaml

# ---------- 5. .env: settings of this node (mode 600, the token never leaves this PC) ----------
umask 077   # from here on files are private to this user: .env holds the node token (also while it is rewritten)
OLD=""   # a copy: the node's .env changes at the end
if [ -f "$DIR/.env" ]; then cp "$DIR/.env" .env; OLD=1; else cp env.example .env; fi
chmod 600 .env
N=$(nproc 2>/dev/null || echo 4); half=$((N / 2)); [ "$half" -ge 2 ] || half=2; quarter=$((N / 4)); [ "$quarter" -ge 1 ] || quarter=1
TOKEN=$(sed -n 's/^NODE_TOKEN=\([0-9a-f]\{32,\}\)$/\1/p' .env); [ -n "$TOKEN" ] || TOKEN=$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')
setenv() {  # KEY VALUE: replace or add one line; .env.new is created 0600 (umask 077), then renamed over .env
  grep -v "^$1=" .env > .env.new || true; [ -z "$2" ] || printf '%s=%s\n' "$1" "$2" >> .env.new; mv .env.new .env
}
keepenv() {  # KEY VALUE: as setenv, but a value the installed node already has stays (its owner may have changed it)
  if [ -z "$OLD" ] || ! grep -q "^$1=[^[:space:]#]" .env; then setenv "$1" "$2"; fi
}
dropenv() {  # KEY VALUE: the line goes when it still says VALUE
  [ "$(sed -n "s/^$1=//p" .env | tail -n 1)" != "$2" ] || setenv "$1" ""
}
setenv NODE_TOKEN "$TOKEN"
[ "$LT" != off ] || setenv LILTTS off; [ "$LT" != on ] || setenv LILTTS ""
t=4; [ "$N" -ge 4 ] || t=$N   # what a light node's services get at most: it shares its machine
if [ -z "$LIGHT" ] && grep -q '^NODE_LIGHT=1' .env; then   # a light node made a full one: the defaults below apply again
  dropenv TTS_ENGINES liltts; dropenv TTS_DEFAULT_ENGINE liltts; dropenv TTS_MEM 4g
  dropenv TTS_CPUS "$t"; dropenv TTS_THREADS "$t"; setenv NODE_LIGHT ""
fi
if [ -n "$PORT" ]; then setenv GATEWAY_PORT "127.0.0.1:$PORT"; else keepenv GATEWAY_PORT 127.0.0.1:8790; fi   # local only: the node dials out
setenv COORDINATOR_URL "$COORD";         setenv NODE_JOIN_CODE "$JOIN";          setenv NODE_NAME "$NAME"
setenv VOXARBOR_NODE_TAG "$TAG";         setenv NODE_SERVICES "$SERVICES"
keepenv STT_THREADS "$half"; keepenv TTS_THREADS "$quarter"; keepenv TRANSLATE_THREADS "$quarter"; keepenv DIARIZE_THREADS "$quarter"
for s in STT TTS TRANSLATE DIARIZE; do
  keepenv "${s}_CPUS" "$N"
  have=$(sed -n "s/^${s}_CPUS=\([0-9]*\).*/\1/p" .env | tail -n 1)
  [ "${have:-0}" -le "$N" ] || setenv "${s}_CPUS" "$N"   # Docker does not start a service with more cores than there are
done
if [ -n "$LIGHT" ]; then   # a light node shares its machine: translation gets at most 4 threads / 4 cores / 4 GB
  setenv TRANSLATE_THREADS "$t"; setenv TRANSLATE_CPUS "$t"; setenv TRANSLATE_MEM 4g
  if [ -z "$LT_OFF" ]; then   # its voice: LilTTS alone, bounded. Set once (over the installer's own earlier lines),
    if grep -q '^NODE_LIGHT=1' .env; then set_light=keepenv; else set_light=setenv; fi   # then the owner's
    $set_light TTS_ENGINES liltts; $set_light TTS_DEFAULT_ENGINE liltts
    $set_light TTS_CPUS "$t"; $set_light TTS_THREADS "$t"; $set_light TTS_MEM 4g
    setenv NODE_LIGHT 1
  fi
fi
# only the word fetch is the installer's: other profiles (gen) stay
others=$(sed -n 's/^COMPOSE_PROFILES=//p' .env | tail -n 1 | sed 's/[[:space:]]#.*//' | tr -d "\"' \t\r" | tr ',' '\n' | grep -vx -e fetch -e '' | paste -sd, -)
setenv COMPOSE_PROFILES "${FETCH:+fetch${others:+,}}$others"
if [ -z "$OLD" ] || [ -n "$MODE" ]; then setenv NODE_MODE "${MODE#normal}"; fi
OFF_ALL=""; for s in $OFF; do OFF_ALL="$OFF_ALL $s"; [ "$s" != stt ] || OFF_ALL="$OFF_ALL init-stt"; done
if [ -n "$OFF" ]; then   # unchosen services: scale 0 in compose.override.yaml, their images are not even pulled
  { echo "services:"; for s in $OFF_ALL; do echo "  $s: { scale: 0, profiles: [off] }"; done; } > compose.override.yaml
else rm -f compose.override.yaml; fi
CF=""; [ -z "$GPU" ] || CF="compose.yaml:compose.gpu.yaml"; [ -z "$CF" ] || [ ! -f compose.override.yaml ] || CF="$CF:compose.override.yaml"
setenv COMPOSE_FILE "$CF"
chmod 600 .env
say "вузол «$NAME», реліз $TAG, сервіси: $SERVICES, ядер $N"

# ---------- 6. images: each one by the digest the signed manifest names ----------
say "завантажую образи за digest із підписаного маніфесту (перший раз кілька ГБ)"
for ref in $($DOCKER compose config --images </dev/null | sort -u) \
           $(sed -n 's/^ *"ref": *"\([^"]*\)".*/\1/p' manifest.json); do   # + the translation models image
  # the images map has "ref": "repo@sha256:…" on one line; the models image has its digest on the next line
  dig=$(grep -F -A1 "\"$ref\"" manifest.json | sed -n 's/.*"\([^"]*@sha256:[0-9a-f]\{64\}\)".*/\1/p' | head -n 1)
  [ -n "$dig" ] || die "образ $ref не описаний у підписаному маніфесті"
  ok=""
  for try in 1 2 3; do
    if $DOCKER pull -q "$dig" </dev/null >/dev/null; then ok=1; break; fi
    say "не вдалося завантажити $ref (спроба $try з 3)"; sleep $((try * 5))
  done
  [ -n "$ok" ] || die "не вдалося завантажити образ $ref: перевірте мережу й повторіть установлення"
  $DOCKER tag "$dig" "$ref" || die "не вдалося позначити образ $ref"
done

# ---------- switch: the verified release and settings replace the node's files ----------
# an update that did not end is not rolled back over the version installed now
rm -f "$DIR/.updater/prev/pending.json" 2>/dev/null || $SUDO rm -f "$DIR/.updater/prev/pending.json" 2>/dev/null || true
MINE="$DIR/compose.override.yaml"   # the installer's own one only switches services off; anything else in it is the owner's
if [ -f "$MINE" ] && grep -qvxE 'services:|  (tts|stt|diarize|init-stt): \{ scale: 0, profiles: \[off\] \}' "$MINE"; then
  BAK="$MINE.bak-$(date +%Y%m%d-%H%M%S)"; cp -p "$MINE" "$BAK"
  say "ваш compose.override.yaml збережено як $BAK: потрібні рядки перенесіть назад і виконайте docker compose up -d"
fi
for f in $FILES SHA256SUMS SHA256SUMS.sigstore.json manifest.json manifest.json.sigstore.json .env; do mv -f "$f" "$DIR/$f"; done
if [ -f compose.override.yaml ]; then mv -f compose.override.yaml "$DIR/"; else rm -f "$DIR/compose.override.yaml"; fi
cd "$DIR" && rm -rf "$STAGE"; trap - EXIT

# ---------- 7. start ----------
say "копіюю моделі перекладу в том (один раз) і запускаю вузол"
$DOCKER compose --profile init run --rm init-opus </dev/null
$DOCKER compose up -d --pull never </dev/null
DOCKER="$DOCKER" ./prune.sh </dev/null >/dev/null 2>&1 || true   # old images of this node, if any

# ---------- 8. join: the connector enrolls with the code by itself; then the code is deleted ----------
say "чекаю, доки вузол підключиться до $COORD"
i=0
until $DOCKER compose exec -T connector python -c "import urllib.request as u;print(u.urlopen('http://127.0.0.1:8000/health').read().decode())" \
      </dev/null 2>/dev/null | grep -q '"connected": true'; do
  i=$((i + 1)); [ $i -lt 60 ] || die "вузол не підключився (подробиці: cd $DIR && $DOCKER compose logs connector)"
  sleep 5
done
setenv NODE_JOIN_CODE ""   # one-time code: used up, the node now holds its own token
say "готово: вузол «$NAME» ($TAG) підключився до $COORD"
say "оновлюється сам; вимкнути: UPDATER_MODE=off у $DIR/.env. Зупинити: cd $DIR && $DOCKER compose stop. Видалити: sh install.sh --uninstall"
