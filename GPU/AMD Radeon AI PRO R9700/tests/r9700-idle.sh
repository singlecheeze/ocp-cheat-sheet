#!/usr/bin/env bash
# Run on a management host with Bash, awk and a cluster-admin oc session.
#   bash r9700-idle.sh                       # Try local DCMI or ACPI on ocp115
#   bash r9700-idle.sh --bmc ADDRESS USER    # ipmitool on the management host
#   bash r9700-idle.sh --manual              # Read a BMC, UPS or metered PDU
# Keep the workload and fans as steady as possible. Leave monitoring unchanged.
# No MachineConfig edits, driver reloads, GPU stats queries or reboots.
# If interrupted, verify the original policy (auto) on ocp115 and restore with:
# oc debug node/ocp115.localdomain -- chroot /host bash -c 'echo auto > /sys/bus/pci/devices/0000:43:00.0/power/control'
set -euo pipefail
export LC_ALL=C
node=ocp115.localdomain
mode=local
usage() { head -n 9 "$0" | tail -n +2; }
case ${1:-} in
  '') ;;
  --manual) mode=manual ;;
  --bmc) [[ $# == 3 ]] || { usage; exit 2; }; mode=bmc; host=$2; user=$3 ;;
  -h|--help) usage; exit 0 ;;
  *) usage; exit 2 ;;
esac
ctx=$(oc config current-context)
cluster() { oc --context="$ctx" "$@"; }
echo "Target: $(cluster whoami --show-server) / $node / 0000:43:00.0"
[[ "$(cluster get node "$node" -o jsonpath='{.status.nodeInfo.architecture}')" == amd64 ]] || exit 1
if [[ $mode == bmc ]]; then
  command -v ipmitool >/dev/null || { echo 'Install ipmitool on the management host or use --manual.'; exit 1; }
  command -v timeout >/dev/null || exit 1
  unset bmc_secret
  read -r -s -p "IPMI password for $user@$host (local prompt only): " bmc_secret
  echo
  bmc_read() {
    IPMI_PASSWORD="$bmc_secret" timeout 5 ipmitool -I lanplus -H "$host" -U "$user" -L USER -E dcmi power reading |
    awk '/Instantaneous power reading/ {for(i=1;i<=NF;i++)if($i~/^[0-9]+$/ && $i>0)w=$i}
         /Power reading state.*(not active|deactivated|inactive)/ {bad=1}
         END {if(!w||bad)exit 1; print w}'
  }
  pre=$(bmc_read) || { echo 'No usable DCMI power reading. Check BMC support or use --manual.'; exit 1; }
  echo "DCMI check: $pre W. Verify that this BMC belongs to ocp115."
fi
if [[ $mode == manual ]]; then
  echo 'Record the server average watts for each START to END window. Include both PSU feeds.'
  echo 'Use a live reading with frequent refreshes. Avoid long rolling averages.'
fi
remote=$(cat <<'REMOTE'
set -euo pipefail
export LC_ALL=C
gpu=/sys/bus/pci/devices/0000:43:00.0
mode=$1
[[ $(cat "$gpu/vendor") == 0x1002 && $(cat "$gpu/device") == 0x7551 ]] || { echo 'Wrong PCI device. Stopping.'; exit 1; }
p=$gpu/power
[[ $(cat "$p/control") == auto ]] || { echo 'Expected the starting power policy to be auto. No changes made.'; exit 1; }
[[ -r "$p/runtime_suspended_time" && -r "$p/runtime_active_time" ]] || { echo 'No runtime PM time counters.'; exit 1; }
dcmi() {
  timeout 5 ipmitool -I open dcmi power reading 2>/dev/null |
    awk '/Instantaneous power reading/ {for(i=1;i<=NF;i++)if($i~/^[0-9]+$/ && $i>0)w=$i}
         /Power reading state.*(not active|deactivated|inactive)/ {bad=1}
         END {if(!w||bad)exit 1; print w}'
}
if [[ $mode == local ]]; then
  if command -v ipmitool >/dev/null && dcmi >/dev/null; then
    mode=dcmi
    echo 'Meter: in-band BMC DCMI, instantaneous server watts.'
  else
    meters=()
    for name in /sys/class/hwmon/hwmon*/name; do
      [[ -r $name && $(cat "$name") == power_meter ]] || continue
      meter=${name%/name}/power1_average
      [[ -r $meter ]] && meters+=("$meter")
    done
    if [[ ${#meters[@]} != 1 ]]; then
      echo 'No unambiguous local server wattmeter found. No power settings changed.'
      echo 'Use --bmc ADDRESS USER on the management host, or --manual with a server power display.'
      exit 3
    fi
    meter=${meters[0]}
    interval=$(cat "${meter}_interval" 2>/dev/null || echo unknown)
    echo "ACPI meter: $meter. Confirm it measures total server power. Averaging interval (ms): $interval"
    if [[ $interval =~ ^[0-9]+$ ]] && (( interval>30000 )); then
      echo 'Averaging window too long. Use --bmc or --manual.'; exit 3
    fi
    mode=acpi
    v=$(cat "$meter")
    [[ $v =~ ^[0-9]+$ && $v -gt 0 ]] || { echo 'No usable ACPI data.'; exit 3; }
  fi
fi
restore() {
  echo auto > "$p/control" && [[ $(cat "$p/control") == auto ]] || { echo 'RESTORE FAILED. Reset power/control to auto manually.'; exit 1; }
  echo 'Restored power/control=auto'
}
trap restore EXIT
trap 'exit 130' INT TERM HUP
for stage in A1 B A2; do
  policy=auto
  if [[ $stage == B ]]; then policy=on; fi
  echo "$policy" > "$p/control"
  echo "$stage: $policy, waiting 30 seconds for power to settle."
  sleep 30
  s0=$(cat "$p/runtime_suspended_time")
  a0=$(cat "$p/runtime_active_time")
  echo "START $stage $(date -u +%FT%TZ) policy=$policy"
  for ((i=1;i<=20;i++)); do
    state=$(cat "$p/runtime_status")
    watts=-
    case $mode in
      acpi) watts=$(awk '$1>0 {printf "%.3f",$1/1000000}' "$meter") || watts=- ;;
      dcmi) watts=$(dcmi) || watts=- ;;
    esac
    echo "SAMPLE $stage $i $state ${watts:--} $(date +%s)"
    sleep 6
  done
  s1=$(cat "$p/runtime_suspended_time")
  a1=$(cat "$p/runtime_active_time")
  pct=$(awk -v s="$((s1-s0))" -v a="$((a1-a0))" 'BEGIN{if(s+a>0 && a>=0 && s>=0)printf "%.1f",100*s/(a+s);else print "unknown"}')
  echo "END $stage $(date -u +%FT%TZ) suspended_percent=$pct"
done
REMOTE
)
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
echo 'Three windows of about 2 minutes each, plus settling time. Leave the server idle.'
# The password stays off the node and off the command line. Time alignment for
# remote samples assumes NTP-synchronized management and OpenShift hosts.
if ! cluster debug "node/$node" -- chroot /host bash -c "$remote" bash "$mode" |
  while read -r tag stage i state watts epoch rest; do
    epoch=${epoch%$'\r'}
    if [[ $tag == SAMPLE && $epoch =~ ^[0-9]+$ ]]; then
      if [[ $mode == bmc ]]; then
        lag=$(( $(date +%s)-epoch ))
        if (( lag >= -2 && lag <= 3 )); then watts=$(bmc_read) || watts=-; else watts=-; fi
      fi
      echo "SAMPLE $stage $i $state $watts" >> "$tmp"
      if [[ $mode != manual ]]; then printf '%s %02d/20  %-11s  %s W\n' "$stage" "$i" "$state" "$watts"; fi
    else
      echo "$tag $stage $i $state $watts $epoch $rest" | tee -a "$tmp"
    fi
  done; then
  echo 'Test interrupted or unavailable. Check the messages above and verify auto if the test started.'
  exit 1
fi
unset bmc_secret
grep -q '^Restored power/control=auto' "$tmp" && grep -q '^END A2 ' "$tmp" || { echo 'Incomplete test. Confirm the original power policy.'; exit 1; }
if [[ $mode == manual ]]; then
  for stage in A1 B A2; do
    read -rp "Average watts for $stage: " v
    [[ $v =~ ^[0-9]+([.][0-9]+)?$ ]] || { echo 'Expected a numeric value in watts.'; exit 1; }
    echo "SAMPLE $stage 0 manual $v" >> "$tmp"
  done
fi
awk -v manual="$mode" '
  $1=="END" {split($4,p,"="); pct[$2]=p[2]}
  $1=="SAMPLE" && $5 ~ /^[0-9]+([.][0-9]+)?$/ && $5>0 {sum[$2]+=$5;n[$2]++}
  END {
    split("A1 B A2",a," ")
    for(i=1;i<=3;i++) {
      k=a[i]
      if(n[k] < (manual=="manual"?1:16)) {
        print "Insufficient samples for " k ". Check meter, NTP or use --manual.";exit 1
      }
      w[k]=sum[k]/n[k]
      printf "%s mean %.1f W, suspended %s%%\n",k,w[k],pct[k]
    }
    if(pct["A1"]=="unknown"||pct["A2"]=="unknown"||pct["B"]=="unknown"||
       pct["A1"]+0<=0||pct["A2"]+0<=0||pct["B"]+0>0){
      print "Inconclusive. Both auto windows must include suspension and on must stay awake.";exit 1
    }
    base=(w["A1"]+w["A2"])/2;delta=w["B"]-base;drift=w["A1"]-w["A2"];if(drift<0)drift=-drift
    printf "Auto baseline %.1f W. Awake minus auto %+.1f W. Baseline drift %.1f W.\n",base,delta,drift
    if(delta<=drift || delta<=0)print "Repeat before estimating energy. The increase is no larger than baseline drift."
    else printf "If idle 24/7: %.1f kWh/year extra for this server, %.1f for three identical servers.\n",delta*8.76,delta*26.28
  }
' "$tmp"
