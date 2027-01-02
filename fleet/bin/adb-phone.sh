#!/usr/bin/env bash
# Generic USB/TCP Android device automation and telemetry helper for fleet testing.
# Requires one authorized Android device over USB (default) or an explicit TCP endpoint (--tcp / --serial).
# Never alters device lock state, system permissions, or hardcoded origins.
set -euo pipefail
export LC_ALL=C

usage() {
  cat <<'EOF'
usage: adb-phone.sh [options] <command>

Commands:
  --check                  Verify adb is installed and exactly one authorized device is ready.
  --reverse PORT           Forward host/device port (PORT or LOCAL:REMOTE, tcp:N tcp:N).
  --reverse-remove PORT    Remove an existing reverse port forward.
  --open URL               Wake screen and open an http(s) URL in the target browser package.
  --wake                   Send KEYCODE_WAKEUP to wake the device screen.
  --keep-awake             Keep device screen awake while plugged in over USB.
  --no-keep-awake          Restore default screen sleep behavior.
  --stop                   Disable stay-awake and force-stop the target browser package.
  --telemetry              Print section-delimited device properties, battery, thermal, and power telemetry.
  --help, -h               Show this help text and exit 0 (no device required).

Options:
  --serial ID              Target a specific adb serial (same as adb -s ID). Also via ADB_SERIAL.
  --tcp HOST:PORT          Connect and target an adb TCP transport.
  --package PKG            Android browser package for --open/--stop (default: com.android.chrome).
  --allow-origin ORIGIN    Restrict --open URLs to this exact scheme://host[:port] origin (repeatable).
                           Also accepts comma-separated ADB_ALLOWED_ORIGINS.
EOF
}

is_valid_port() {
  local p=$1
  [[ $p =~ ^[0-9]+$ ]] || return 1
  (( p >= 1 && p <= 65535 ))
}

is_valid_package() {
  [[ $1 =~ ^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$ ]]
}

is_valid_tcp_target() {
  local target=$1 host port
  [[ $target =~ ^(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+):([0-9]+)$ ]] || return 1
  host=${BASH_REMATCH[1]}
  port=${BASH_REMATCH[2]}
  [[ -n $host ]] && is_valid_port "$port"
}

extract_origin() {
  local url=$1
  [[ $url =~ ^(https?://[^/?#]+) ]] || return 1
  printf '%s' "${BASH_REMATCH[1]}"
}

validate_url() {
  local url=$1 origin allowed
  # Reject control characters, whitespace, and non-HTTP(S) schemes.
  [[ $url =~ ^https?://[^[:space:][:cntrl:]]+$ ]] || return 1
  # Reject embedded credentials (scheme://user:pass@host).
  origin=$(extract_origin "$url") || return 1
  [[ $origin != *@* ]] || return 1
  if (( ${#ALLOWED_ORIGINS[@]} > 0 )); then
    for allowed in "${ALLOWED_ORIGINS[@]}"; do
      [[ $origin == "$allowed" ]] && return 0
    done
    return 1
  fi
  return 0
}

parse_reverse_spec() {
  local spec=$1 local_port remote_port
  if [[ $spec =~ ^([0-9]+):([0-9]+)$ ]]; then
    local_port=${BASH_REMATCH[1]}
    remote_port=${BASH_REMATCH[2]}
  elif [[ $spec =~ ^([0-9]+)$ ]]; then
    local_port=$spec
    remote_port=$spec
  else
    return 1
  fi
  is_valid_port "$local_port" && is_valid_port "$remote_port" || return 1
  REVERSE_REMOTE=$remote_port
  REVERSE_LOCAL=$local_port
}

SERIAL=${ADB_SERIAL:-}
TCP_TARGET=""
BROWSER_PKG=${ADB_BROWSER_PACKAGE:-com.android.chrome}
ALLOWED_ORIGINS=()
if [[ -n ${ADB_ALLOWED_ORIGINS:-} ]]; then
  IFS=',' read -r -a _env_origins <<< "$ADB_ALLOWED_ORIGINS"
  for _o in "${_env_origins[@]}"; do
    _o=${_o#"${_o%%[![:space:]]*}"}
    _o=${_o%"${_o##*[![:space:]]}"}
    [[ -n $_o ]] && ALLOWED_ORIGINS+=("$_o")
  done
fi

CMD=""
ARG=""

while (( $# > 0 )); do
  case "$1" in
    --help|-h)
      usage
      exit 0
      ;;
    --serial|-s)
      (( $# >= 2 )) || { echo "adb-phone: missing value for $1" >&2; exit 2; }
      SERIAL=$2
      shift 2
      ;;
    --tcp)
      (( $# >= 2 )) || { echo "adb-phone: missing value for --tcp" >&2; exit 2; }
      is_valid_tcp_target "$2" || { echo "adb-phone: invalid TCP endpoint (expected HOST:PORT)" >&2; exit 2; }
      TCP_TARGET=$2
      shift 2
      ;;
    --package)
      (( $# >= 2 )) || { echo "adb-phone: missing value for --package" >&2; exit 2; }
      is_valid_package "$2" || { echo "adb-phone: invalid Android package name" >&2; exit 2; }
      BROWSER_PKG=$2
      shift 2
      ;;
    --allow-origin)
      (( $# >= 2 )) || { echo "adb-phone: missing value for --allow-origin" >&2; exit 2; }
      extract_origin "$2" >/dev/null || { echo "adb-phone: invalid origin (expected http(s)://host[:port])" >&2; exit 2; }
      ALLOWED_ORIGINS+=("$2")
      shift 2
      ;;
    --check|--wake|--keep-awake|--no-keep-awake|--stop|--telemetry)
      [[ -z $CMD ]] || { echo "adb-phone: specify only one command" >&2; exit 2; }
      CMD=$1
      shift
      ;;
    --reverse|--reverse-remove|--open)
      [[ -z $CMD ]] || { echo "adb-phone: specify only one command" >&2; exit 2; }
      (( $# >= 2 )) || { echo "adb-phone: missing value for $1" >&2; exit 2; }
      CMD=$1
      ARG=$2
      shift 2
      ;;
    *)
      echo "adb-phone: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -z $CMD ]]; then
  usage >&2
  exit 2
fi

if [[ -n $SERIAL && -n $TCP_TARGET ]]; then
  echo "adb-phone: pass either --serial or --tcp, not both" >&2
  exit 2
fi

is_valid_package "$BROWSER_PKG" || { echo "adb-phone: invalid Android package name" >&2; exit 2; }

if [[ $CMD == "--open" ]]; then
  validate_url "$ARG" || { echo "adb-phone: refused URL (requires allowed http(s) URL without credentials or whitespace)" >&2; exit 2; }
fi

if [[ $CMD == "--reverse" || $CMD == "--reverse-remove" ]]; then
  parse_reverse_spec "$ARG" || { echo "adb-phone: invalid port specification (expected PORT or LOCAL:REMOTE in 1..65535)" >&2; exit 2; }
fi

if ! command -v adb >/dev/null 2>&1; then
  echo "adb-phone: adb binary not found in PATH" >&2
  exit 1
fi

ADB_TARGET=(-d)
if [[ -n $TCP_TARGET ]]; then
  adb connect "$TCP_TARGET" >/dev/null 2>&1 || {
    echo "adb-phone: failed to connect to TCP device" >&2
    exit 1
  }
  ADB_TARGET=(-s "$TCP_TARGET")
elif [[ -n $SERIAL ]]; then
  ADB_TARGET=(-s "$SERIAL")
fi

adb_cmd() { adb "${ADB_TARGET[@]}" "$@"; }
phone_shell() { adb_cmd shell "$@"; }

state=$(adb_cmd get-state 2>/dev/null || true)
if [[ $state != "device" ]]; then
  echo "adb-phone: connect exactly one authorized device (state=${state:-missing})" >&2
  exit 1
fi

wake_device() {
  phone_shell input keyevent KEYCODE_WAKEUP
}

case "$CMD" in
  --check)
    model=$(phone_shell getprop ro.product.model | tr -d '\r')
    android=$(phone_shell getprop ro.build.version.release | tr -d '\r')
    printf 'ok model=%s android=%s\n' "${model:-unknown}" "${android:-unknown}"
    ;;
  --wake)
    wake_device
    ;;
  --keep-awake)
    phone_shell svc power stayon usb
    ;;
  --no-keep-awake)
    phone_shell svc power stayon false
    ;;
  --reverse)
    adb_cmd reverse "tcp:${REVERSE_REMOTE}" "tcp:${REVERSE_LOCAL}"
    ;;
  --reverse-remove)
    adb_cmd reverse --remove "tcp:${REVERSE_REMOTE}"
    ;;
  --open)
    wake_device
    # Android may echo the full intent URI on failure; keep target URLs out of error output.
    if ! result=$(phone_shell am start -W -a android.intent.action.VIEW -d "$ARG" -p "$BROWSER_PKG" 2>&1) ||
       ! grep -q '^Status: ok' <<< "$result"; then
      echo "adb-phone: browser failed to open target URL" >&2
      exit 1
    fi
    ;;
  --stop)
    phone_shell svc power stayon false
    phone_shell am force-stop "$BROWSER_PKG"
    ;;
  --telemetry)
    printf '=== props ===\n'
    printf 'model=%s\n' "$(phone_shell getprop ro.product.model | tr -d '\r')"
    printf 'manufacturer=%s\n' "$(phone_shell getprop ro.product.manufacturer | tr -d '\r')"
    printf 'android_version=%s\n' "$(phone_shell getprop ro.build.version.release | tr -d '\r')"
    printf 'sdk_int=%s\n' "$(phone_shell getprop ro.build.version.sdk | tr -d '\r')"
    printf '=== battery ===\n'
    phone_shell dumpsys battery | tr -d '\r' || true
    printf '=== thermal ===\n'
    phone_shell dumpsys thermalservice | tr -d '\r' || true
    printf '=== power ===\n'
    phone_shell dumpsys power | tr -d '\r' || true
    printf '=== battery_saver ===\n'
    printf 'low_power=%s\n' "$(phone_shell settings get global low_power 2>/dev/null | tr -d '\r' || printf '')"
    ;;
esac
