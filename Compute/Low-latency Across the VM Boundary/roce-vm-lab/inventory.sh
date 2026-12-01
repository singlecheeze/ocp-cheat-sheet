#!/usr/bin/env bash
# Read-only snapshot for the two nodes named in the customer configuration.
set -euo pipefail
config=${1:-lab.json}
client=$(jq -er '.nodes[0]' "$config")
server=$(jq -er '.nodes[1]' "$config")
ns=$(jq -er '.nad_namespace' "$config")
nad=$(jq -er '.nad' "$config")
oc whoami --show-server
oc get clusterversion version -o custom-columns='OPENSHIFT:.status.desired.version'
virtctl version
oc get node "$client" "$server" -o json |
  jq '.items[] | {node:.metadata.name, hostname:.metadata.labels["kubernetes.io/hostname"], os:.status.nodeInfo.osImage, kernel:.status.nodeInfo.kernelVersion, kubelet:.status.nodeInfo.kubeletVersion, capacity:.status.capacity.memory, devices:(.status.allocatable | with_entries(select(.key|contains("/"))))}'
oc get csv -A -o json |
  jq -r '.items[] | select(.metadata.name|test("sriov|nvidia-network|hyperconverged")) | [.metadata.namespace,.metadata.name,.status.phase] | @tsv' | sort -u
oc get network-attachment-definitions.k8s.cni.cncf.io -n "$ns" "$nad" --ignore-not-found -o yaml
for node in "$client" "$server"; do
  oc get sriovnetworknodestates.sriovnetwork.openshift.io -A --field-selector "metadata.name=$node" -o json |
    jq '.items[] | {node:.metadata.name,sync:.status.syncStatus,interfaces:[.status.interfaces[]? | {name,pciAddress,vendor,deviceID,driver,linkType,linkSpeed,mtu,numVfs,totalvfs,Vfs}]}'
done
