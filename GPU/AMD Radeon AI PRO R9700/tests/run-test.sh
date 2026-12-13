#!/usr/bin/env bash
# Run from the top of the extracted bundle. Deliberate pulls only with --pull.
set -euo pipefail
mode=$1
policy=Never
case "$mode" in
  vram|hip) file=tests/r9700-$mode-test.yaml ;;
  warm) file=tests/r9700-warm.yaml ;;
  *) echo "Use bash tests/run-test.sh hip|vram|warm [--pull]" >&2; exit 2 ;;
esac
if [[ "$#" == 2 && "$2" == --pull ]]; then policy=IfNotPresent; fi
expected=$(printenv R9700_SERVER || echo 'https://api.ocp4.localdomain:6443')
[[ "$(oc whoami --show-server)" == "$expected" ]] || { echo "Check API server"; exit 2; }
uid=$(oc get ns ai-test -o json | jq -er '.metadata.annotations["openshift.io/sa.scc.uid-range"]|split("/")[0]|tonumber|select(.>0)')
pod=$(oc create -n ai-test --dry-run=client -f "$file" -o json |
  jq --argjson uid "$uid" --arg policy "$policy" '.spec.securityContext.runAsUser=$uid | .spec.containers[0].imagePullPolicy=$policy' |
  oc create -n ai-test -f - -o jsonpath='{.metadata.name}')
echo "Pod $pod with image pull policy $policy"
for count in {1..480}; do
  state=$(oc get pod "$pod" -n ai-test -o json | jq -r '.status.containerStatuses[0].state.waiting.reason // .status.phase')
  case "$state" in
    Succeeded|Failed) oc logs -n ai-test "$pod" -c rocm; [[ "$state" == Succeeded ]] && exit 0; exit 1 ;;
    ErrImageNeverPull|ImagePullBackOff|CreateContainerError|CreateContainerConfigError)
      oc describe pod "$pod" -n ai-test | tail -16; exit 1 ;;
  esac
  if (( count % 6 == 1 )); then echo "$state"; fi
  sleep 5
done
echo "Timed out. Inspect oc describe pod $pod -n ai-test"
exit 1
