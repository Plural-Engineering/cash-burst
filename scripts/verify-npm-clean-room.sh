#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "usage: $0 <dist-directory>" >&2
  exit 2
fi

dist="$(cd "$1" && pwd)"
artifact() {
  node -e 'const m=require(process.argv[1]); const a=m.artifacts.find(x=>x.package===process.argv[2]); if (!a) process.exit(1); process.stdout.write(a.tarball)' "$dist/manifest.json" "$1"
}
platform_package="$(node -e '
const p=process.platform, a=process.arch;
let libc="gnu";
if (p === "linux" && !process.report?.getReport?.().header?.glibcVersionRuntime) {
  const {spawnSync}=require("node:child_process"); const result=spawnSync("ldd", ["--version"], {encoding:"utf8", timeout:1000});
  if (`${result.stdout ?? ""}${result.stderr ?? ""}`.toLowerCase().includes("musl")) libc="musl";
}
const name=p === "darwin" && (a === "arm64" || a === "x64") ? `cash-burst-${p}-${a}` : p === "linux" && a === "arm64" && libc === "gnu" ? "cash-burst-linux-arm64-gnu" : p === "linux" && a === "x64" && (libc === "gnu" || libc === "musl") ? `cash-burst-linux-x64-${libc}` : null;
if (!name) process.exit(1); process.stdout.write(name);')"
version="$(node -e 'process.stdout.write(require(process.argv[1]).version)' "$dist/manifest.json")"
temp_dir="$(mktemp -d "${TMPDIR:-/tmp}/cash burst.XXXXXX")"
pid_file="$temp_dir/state/cash-burst/ci-daemon.pid"

cleanup() {
  if [ -f "$pid_file" ] && kill -0 "$(cat "$pid_file")" 2>/dev/null; then
    kill -INT "$(cat "$pid_file")" 2>/dev/null || true
    for _ in $(seq 1 100); do kill -0 "$(cat "$pid_file")" 2>/dev/null || break; sleep 0.05; done
  fi
  rm -rf "$temp_dir"
}
trap cleanup EXIT

clean_home="$temp_dir/home"
clean_config="$temp_dir/config"
clean_state="$temp_dir/state"
clean_data="$temp_dir/data"
clean_codex="$temp_dir/codex"
clean_runtime="$temp_dir/runtime"
clean_tmp="$temp_dir/tmp"
clean_npm_cache="$temp_dir/npm-cache"
mock_bin="$temp_dir/mock-bin"
mkdir -p "$clean_home" "$clean_config" "$clean_state" "$clean_data" "$clean_codex" "$clean_runtime" "$clean_tmp" "$clean_npm_cache" "$mock_bin"
export HOME="$clean_home" XDG_CONFIG_HOME="$clean_config" XDG_STATE_HOME="$clean_state" XDG_DATA_HOME="$clean_data" CODEX_HOME="$clean_codex" XDG_RUNTIME_DIR="$clean_runtime" TMPDIR="$clean_tmp" NPM_CONFIG_CACHE="$clean_npm_cache" PATH="$mock_bin:$PATH"
for isolated in "$HOME" "$XDG_CONFIG_HOME" "$XDG_STATE_HOME" "$XDG_DATA_HOME" "$CODEX_HOME" "$XDG_RUNTIME_DIR" "$TMPDIR" "$NPM_CONFIG_CACHE"; do case "$isolated" in "$temp_dir"/*) ;; *) echo "ambient state path: $isolated" >&2; exit 1;; esac; done

case "$platform_package" in
  cash-burst-linux-*)
    cash_burst_state="$XDG_STATE_HOME/cash-burst"
    cat > "$mock_bin/systemctl" <<'SYSTEMCTL'
#!/usr/bin/env bash
set -euo pipefail
state="$XDG_STATE_HOME/cash-burst"
pid_file="$state/ci-daemon.pid"
case " $* " in
  *" enable --now cash-burst.service "*)
    mkdir -p "$state/logs"
    "$state/bin/cash-burst" daemon >>"$state/logs/ci-daemon.log" 2>&1 &
    echo "$!" > "$pid_file"
    ;;
  *" show cash-burst.service "*)
    binary="$state/bin/cash-burst"; active="inactive"
    if test -f "$pid_file" && kill -0 "$(cat "$pid_file")" 2>/dev/null; then active="active"; fi
    printf 'LoadState=loaded\nActiveState=%s\nExecStart={ path=%s ; argv[]=%s daemon ; }\n' "$active" "$binary" "$binary"
    ;;
  *" disable --now cash-burst.service "*)
    if test -f "$pid_file" && kill -0 "$(cat "$pid_file")" 2>/dev/null; then
      kill -INT "$(cat "$pid_file")"
      for _ in $(seq 1 100); do kill -0 "$(cat "$pid_file")" 2>/dev/null || break; sleep 0.05; done
    fi
    ;;
esac
SYSTEMCTL
    chmod +x "$mock_bin/systemctl"
    ;;
  cash-burst-darwin-*)
    cash_burst_state="$HOME/Library/Application Support/cash-burst"
    cat > "$mock_bin/launchctl" <<'LAUNCHCTL'
#!/usr/bin/env bash
set -euo pipefail
state="$HOME/Library/Application Support/cash-burst"
pid_file="$state/ci-daemon.pid"
case "$1" in
  bootstrap) ;;
  kickstart)
    mkdir -p "$state/logs"
    "$state/bin/cash-burst" daemon >>"$state/logs/ci-daemon.log" 2>&1 &
    echo "$!" > "$pid_file"
    ;;
  print)
    binary="$state/bin/cash-burst"
    if test -f "$pid_file" && kill -0 "$(cat "$pid_file")" 2>/dev/null; then
      printf 'gui/%s/com.cash-burst.daemon = {\nprogram = %s\narguments = daemon\nstate = running\n}\n' "$(id -u)" "$binary"
    else
      echo 'Could not find service'
    fi
    ;;
  bootout)
    if test -f "$pid_file" && kill -0 "$(cat "$pid_file")" 2>/dev/null; then
      kill -INT "$(cat "$pid_file")"
      for _ in $(seq 1 100); do kill -0 "$(cat "$pid_file")" 2>/dev/null || break; sleep 0.05; done
    fi
    ;;
esac
LAUNCHCTL
    chmod +x "$mock_bin/launchctl"
    ;;
  *)
    echo "unsupported clean-room platform: $platform_package" >&2
    exit 1
    ;;
esac
pid_file="$cash_burst_state/ci-daemon.pid"

wait_healthy() {
  local status
  for _ in $(seq 1 100); do
    status="$(npx --no-install cash-burst status --json 2>/dev/null || true)"
    if node -e 'const x=JSON.parse(process.argv[1]); process.exit(x.installed === true && x.loopback_healthy === true ? 0 : 1)' "$status" 2>/dev/null; then break; fi
    sleep 0.05
  done
  node -e 'const x=JSON.parse(process.argv[1]); if (x.installed !== true || x.loopback_healthy !== true || x.compaction_policy !== "adaptive" || x.schema_version !== 1) process.exit(1)' "$status"
  local doctor="$(npx --no-install cash-burst doctor --json)"
  node -e 'const x=JSON.parse(process.argv[1]); if (!x.healthy || x.schema_version !== 1) process.exit(1)' "$doctor"
}
digest() { node -e 'const {createHash}=require("crypto"); const {readFileSync}=require("fs"); process.stdout.write(createHash("sha256").update(readFileSync(process.argv[1])).digest("hex"))' "$1"; }

printf 'model_provider = "openai"\n' > "$CODEX_HOME/config.toml"
mkdir -p "$temp_dir/work"
cd "$temp_dir/work"
npm init --yes >/dev/null
npm install --ignore-scripts --no-audit --no-fund "$dist/$(artifact cash-burst)" "$dist/$(artifact "$platform_package")"
test "$(npx --no-install cash-burst --version)" = "cash-burst $version"
npx --no-install cash-burst install --client codex
test -s "$CODEX_HOME/config.toml"
test -s "$cash_burst_state/install-receipt.json"
wait_healthy

receipt="$cash_burst_state/install-receipt.json"
key="$cash_burst_state/install.key"
backup="$(find "$CODEX_HOME" -maxdepth 1 -type f -name 'config.cash-burst.*.backup' -print -quit)"
test -n "$backup"
receipt_hash="$(digest "$receipt")"; key_hash="$(digest "$key")"; backup_hash="$(digest "$backup")"
npx --no-install cash-burst install --client codex
test "$(digest "$receipt")" = "$receipt_hash"
test "$(digest "$key")" = "$key_hash"
test "$(digest "$backup")" = "$backup_hash"
wait_healthy

stats="$(npx --no-install cash-burst stats --json)"
node -e 'const x=JSON.parse(process.argv[1]); if (x.schema_version !== 5 || typeof x.event_count !== "number") process.exit(1)' "$stats"
npx --no-install cash-burst uninstall
test -s "$cash_burst_state/metrics.sqlite"
test ! -e "$receipt"
grep -Eq '^model_provider = "openai"$' "$CODEX_HOME/config.toml"
! grep -q 'cash_burst' "$CODEX_HOME/config.toml"

npx --no-install cash-burst install --client codex
wait_healthy
npx --no-install cash-burst uninstall --purge-data
test ! -e "$receipt"
for suffix in '' '-wal' '-shm'; do test ! -e "$cash_burst_state/metrics.sqlite$suffix"; done
grep -Eq '^model_provider = "openai"$' "$CODEX_HOME/config.toml"
! grep -q 'cash_burst' "$CODEX_HOME/config.toml"
