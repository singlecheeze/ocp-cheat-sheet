#!/usr/bin/env bash
# Sample amdgpu sensors from one temporary node debug pod.
set -euo pipefail
usage() {
  cat <<'USAGE'
Usage: bash tests/r9700-power.sh [--samples N] [--bdf 0000:43:00.0] [--server URL]
Read power, cap, GPU activity and temperature about once per second.
Defaults to continuous display. Press Ctrl+C to stop.
Uses the Ready Mistral predictor's node and its single AMD 1002:7551 card.
Set GPU_BDF or use --bdf to select a card if several match.
USAGE
}
die() { printf '%s\n' "$*" >&2; exit 2; }
ns=mistral-nemo-instruct-2407
server=${R9700_SERVER:-https://api.ocp4.localdomain:6443}
bdf=${GPU_BDF:-}
samples=0
while (($#)); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --samples) [[ ${2:-} =~ ^[1-9][0-9]{0,8}$ ]] || die 'Use --samples with a positive integer.'
               samples=$2; shift 2 ;;
    --bdf) bdf=${2:?Missing PCI address}; shift 2 ;;
    --server) server=${2:?Missing API URL}; shift 2 ;;
    *) usage >&2; exit 2 ;;
  esac
done
[[ -z $bdf || $bdf =~ ^[[:xdigit:]]{4}:[[:xdigit:]]{2}:[[:xdigit:]]{2}\.[0-7]$ ]] ||
  die 'Expected a PCI address such as 0000:43:00.0.'
ctx=$(oc config current-context)
actual=$(oc --context "$ctx" whoami --show-server)
[[ $actual == "$server" ]] || die "Active API is $actual, expected $server."
target=$(oc --context "$ctx" -n "$ns" get pods -l "serving.kserve.io/inferenceservice=$ns" -o json |
  jq -er '[.items[] | select(.metadata.deletionTimestamp == null)
         | select(any(.status.conditions[]?; .type == "Ready" and .status == "True"))
         | select(any(.spec.containers[]?; .name == "kserve-container" and
                    (.resources.limits["amd.com/gpu"] | tostring) == "1"))]
         | if length==1 then .[0] | [.metadata.name,.spec.nodeName] | @tsv
           else error("Expected one Ready single-AMD-GPU Mistral predictor.") end')
IFS=$'\t' read -r pod node <<<"$target"
[[ -n $node ]] || die 'Predictor has no node assignment.'
printf 'API %s  Pod %s  Node %s\n' "$server" "$pod" "$node" >&2

monitor=$(cat <<'HOST'
set -eo pipefail
export LC_ALL=C
bdf=$1
samples=$2
# Do not guess a DRM card number on a mixed AMD/NVIDIA node.
matches=()
for dev in /sys/bus/pci/devices/*; do
  [[ -r $dev/vendor && -r $dev/device ]] || continue
  [[ -z $bdf || ${dev##*/} == "$bdf" ]] || continue
  [[ $(<"$dev/vendor") == 0x1002 && $(<"$dev/device") == 0x7551 ]] || continue
  [[ $(readlink "$dev/driver") == */amdgpu ]] || continue
  matches+=("$dev")
done
if (( ${#matches[@]} != 1 )); then
  echo 'Expected one matching 1002:7551 device bound to amdgpu. Check step 3 and --bdf.' >&2
  exit 1
fi
gpu=${matches[0]}
hw=
for dir in "$gpu"/hwmon/hwmon*; do
  if [[ -r $dir/name && $(<"$dir/name") == amdgpu ]]; then hw=$dir; break; fi
done
if [[ -z $hw || ( ! -r $hw/power1_average && ! -r $hw/power1_input ) ]]; then
  echo 'No amdgpu power sensor for this card. See the AMD SMI alternative in the runbook.' >&2
  exit 1
fi
read_sensor() {
  local v
  if [[ -r $1 ]] && IFS= read -r v 2>/dev/null < "$1" && [[ $v =~ ^-?[0-9]+$ ]]; then
    printf '%s' "$v"
  fi
}
printf 'PCI %s  Sensor %s\n' "${gpu##*/}" "$hw" >&2
printf '%-20s %-11s %-9s %9s %9s %8s %8s\n' UTC STATE SOURCE POWER_W CAP_W GPU_PCT TEMP_C
for (( i=1; samples==0 || i<=samples; i++ )); do
  state=unknown
  if [[ -r $gpu/power/runtime_status ]]; then
    read -r state < "$gpu/power/runtime_status" || state=unknown
  fi
  p= cap= busy= temp= src=-
  if [[ $state == active || $state == unsupported || $state == unknown ]]; then
    p=$(read_sensor "$hw/power1_average")
    if [[ -n $p ]]; then
      src=average
    else
      p=$(read_sensor "$hw/power1_input")
      if [[ -n $p ]]; then src=instant; fi
    fi
    cap=$(read_sensor "$hw/power1_cap")
    busy=$(read_sensor "$gpu/gpu_busy_percent")
    temp=$(read_sensor "$hw/temp1_input")
  fi
  awk -v t="$(date -u +%FT%TZ)" -v st="$state" -v src="$src" -v p="$p" -v cap="$cap" \
      -v busy="$busy" -v temp="$temp" '
    function val(n, divisor, fmt) { return length(n) ? sprintf(fmt,n/divisor) : "N/A" }
    BEGIN {printf "%-20s %-11s %-9s %9s %9s %8s %8s\n", t,st,src,
                 val(p,1000000,"%.2f"),val(cap,1000000,"%.2f"),val(busy,1,"%d"),val(temp,1000,"%.1f")}'
  if (( i != samples )); then sleep 1; fi
done
HOST
)
exec oc --context "$ctx" debug "node/$node" -- chroot /host bash -c "$monitor" bash "${bdf,,}" "$samples"
