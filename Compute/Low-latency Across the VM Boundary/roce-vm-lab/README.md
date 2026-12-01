# Benchmark hardware RoCEv2 between two OpenShift virtual machines

Use two Fedora VMs on separate OpenShift nodes to measure how long an RDMA WRITE takes to complete and how much verified payload the pair can transfer per second. Each VM gets a dedicated NVIDIA/Mellanox Ethernet virtual function (VF). The client writes into registered system RAM on the server. The test checks the live mlx5 RoCEv2 path at both ends and compares every payload byte on the receiver.

In the reference run, **5 GB transferred in 2.106 seconds using 4 KiB writes at queue depth 32**. Verified throughput was **18.989 Gbit/s**, active-write throughput was **44.302 Gbit/s**, and p99 write completion latency was **33.859 µs**. The three commands in step 5 reproduce the workloads behind the results table.

## Reference hardware and software

| Component | Configuration used in the reference runs |
|---|---|
| Physical hosts | Two x86-64 OpenShift nodes with AMD EPYC 9554 processors (64 physical cores per processor) and DDR5-4800 RAM. The effective DDR transfer rate is 4,800 MT/s. |
| Fabric adapters | NVIDIA/Mellanox ConnectX-6 Dx Ethernet adapters (PF PCI ID `15b3:101d`). The host inventory showed 100 Gbit/s per physical port. Each test node dedicated port `enp1s0f1np1` (`0000:01:00.1`) to the VF path. |
| Fabric attachment | One VF per VM on an untagged switch access port. NAD `roce-vm-poc/roce-vf` reported VLAN 0 and resource `openshift.io/rocevmpoc`. Each node advertised one VF from that pool. |
| Cluster | Red Hat OpenShift Container Platform **4.22.22**, OpenShift Virtualization **4.22.16**, SR-IOV Network Operator **4.22.0-202611210521**. The operators reported `Succeeded`. The lab's `virtctl version` reported client and server **v1.8.4**. |
| Host OS and kernel | Both `ocp113.localdomain` and `ocp115.localdomain` reported Red Hat Enterprise Linux CoreOS **9.8.20261103-0 (Plow)** and kernel `5.14.0-687.65.1.el9_8.x86_64`. |
| VM placement and sizing | `roce-client` on `ocp113.localdomain` and `roce-server` on `ocp115.localdomain`. Each VM requested **2 vCPUs** (`cpu.cores: 2`) and **2 GiB RAM** (`memory: 2Gi`). The manifest uses a hostname node selector and manual start. It requests neither dedicated CPU placement nor huge pages. |
| VM storage and interfaces | Fedora container disk plus cloud-init NoCloud seed, both on virtio. Each VM has one masquerade management NIC and one passed-through SR-IOV fabric NIC. No data disk or GPU is required. |
| Guest OS | Fedora 44 x86-64, image `quay.io/containerdisks/fedora:44`, running kernel **6.19.10-300.fc44.x86_64**. The image tag and package repositories can advance. |
| RDMA stack | Guest `mlx5_core` and `mlx5_ib`, adapter firmware **22.47.1026** (PSID `SM_1291000001000`). Guest packages included `rdma-core-61.1^20260812git975bdaf-1.fc44.x86_64` and `gcc-c++-16.2.1-3.fc44.x86_64`. Build uses C++23, `-O2`, libibverbs, librdmacm and libmlx5. |
| Live data path | Client `172.16.150.113/24` → server `172.16.150.115/24`. On both VMs the established queue pair used HCA `rocep8s0`, port 1, GID index 3, type `RoCEv2`, netdev `enp8s0`. Management used `enp1s0`. |

The benchmark logs establish VM placement, the live RDMA path, completion times and receiver verification. The reference evidence does not record host DIMM population, switch model or firmware, effective VF MTU, or PFC/ECN counters during the runs. Record those details locally for hardware comparisons. AMD specifies DDR5 speed in MT/s. [AMD EPYC 9554 specifications](https://www.amd.com/en/products/processors/server/epyc/4th-generation-9004-and-8004-series/amd-epyc-9554.html)

## 1. Check prerequisites

- **Hosts and fabric.** Choose two schedulable amd64 nodes with IOMMU and SR-IOV enabled. Each needs one available mlx5 Ethernet VF and room for a 2 GiB VM plus virtualization overhead. The supplied program checks the NVIDIA mlx5 provider explicitly.
- **Switch.** Start with a working RoCEv2 fabric. Have the fabric owner confirm end-to-end VLAN, MTU, traffic-class marking, PFC priority and ECN configuration for the intended path. In the reference lab, the dedicated access ports had to be removed from the switch LACP group before peer ARP worked. Use the customer's actual topology and QoS policy. [NVIDIA RoCE fabric guidance](https://docs.nvidia.com/networking-ethernet-software/cumulus-linux-58/Layer-1-and-Switch-Ports/Quality-of-Service/RDMA-over-Converged-Ethernet-RoCE/)
- **Cluster networking.** OpenShift Virtualization, Multus and the SR-IOV Network Operator must be available. The VM network uses an SR-IOV NAD (NetworkAttachmentDefinition) with empty IPAM and a qualified VF resource annotation. The host VF policy for this Mellanox VM passthrough path uses `deviceType: vfio-pci` and `isRdma: false`. The guest then loads mlx5 and uses RDMA directly. An existing shared-HCA resource for pods is a separate resource. [Red Hat virtualization networking](https://docs.redhat.com/en/documentation/openshift_container_platform/4.22/html/virtualization/networking)
- **Workstation and access.** Use Bash, Python 3.9+, `oc`, a cluster-matched `virtctl`, OpenSSH, `jq` and `unzip`. Log in to the target cluster. The runner reads nodes, cluster version, NADs, VMs, VMIs and launcher pods. VM creation and VMI port-forwarding require the corresponding permissions. Optional infrastructure provisioning and inventory require additional cluster-level permissions.
- **Addresses and software.** Reserve two distinct IPv4 addresses on the same fabric subnet outside DHCP/IPAM pools. Keep a management path for SSH and guest package installation. The nodes need the Fedora container image, and guests need a package source with modules for their **running** kernel and RDMA build dependencies. Mirrored images and repositories are usable.

## 2. Configure the kit for your cluster

Extract the archive into a new working directory. Run the remaining commands from the extracted `roce-vm-lab` directory and use the same shell for the variables below.

```bash
unzip openshift-rocev2-customer-kit.zip
cd roce-vm-lab
oc whoami --show-server
oc get nodes -o wide
virtctl version

ns=roce-vm-poc
key="$HOME/.ssh/roce-vm-poc"
mkdir -p -m 700 "$HOME/.ssh"
if [[ ! -e "$key" ]]; then
  ssh-keygen -t ed25519 -f "$key" -C roce-vm-poc
fi
test -s "$key.pub" || ssh-keygen -y -f "$key" > "$key.pub"
```

If you set a passphrase, load the key into your SSH agent with `ssh-add "$key"` before setup. The runner uses batch-mode SSH. The fixed namespace `roce-vm-poc` holds two VMs and their seed Secrets. Create that namespace once, or reuse an existing one reserved for this PoC.

```bash
oc create namespace "$ns"    # Skip when the dedicated namespace already exists.
cp lab.example.json lab.json
vi lab.json
```

| Field in `lab.json` | Customer value |
|---|---|
| `nodes` | Two distinct node names, **client first, server second**. Each name must equal its `kubernetes.io/hostname` label. |
| `addresses` | Two reserved fabric addresses with prefix, in the same order. Replace both documentation addresses in the template. |
| `nad_namespace`, `nad` | Namespace and name of the SR-IOV NAD visible to the VMs. For the optional provisioning procedure, leave these as `roce-vm-poc` and `roce-vf`. |
| `public_key` | Public half of the key used above. The default here is `~/.ssh/roce-vm-poc.pub`. |
| `image` | Fedora 44 container disk or a compatible mirrored reference. For repeatable deployments, use a recorded immutable image digest. |

**If a suitable NAD already exists**, proceed directly to step 3. **If the network team has assigned two unused, dedicated PFs but has not provisioned VFs**, use Appendix A first.

## 3. Check placement and create the VMs

```bash
bash inventory.sh lab.json | tee cluster-inventory.txt
python3 lab.py check
python3 lab.py render > pair.json
oc create --dry-run=server -f pair.json
oc create -f pair.json
virtctl -n "$ns" start roce-client
virtctl -n "$ns" start roce-server
oc -n "$ns" wait --for=condition=Ready vm/roce-client vm/roce-server --timeout=10m
oc -n "$ns" get vmi -o wide
```

Check that the two VMs landed on the selected **different nodes**. `check` validates the NAD and node **allocatable** capacity. Allocatable includes VFs assigned to existing workloads. If scheduling stalls, check allocated resources on each node and inspect the VMI events.

## 4. Configure each guest and prove a 4 KiB write

```bash
python3 lab.py setup --key "$key"
python3 lab.py run --key "$key"
```

Setup connects through the Kubernetes API using `virtctl port-forward`. In each VM it installs the matching kernel modules and verbs packages, assigns the reserved address to the single mlx5 NIC, checks the source address and route to the peer, and compiles the C++ program. The management NIC retains its default route. Container disks are ephemeral across VMI replacement. Repeat setup on replacement guests.

The smoke test starts the server on its fabric IP and RDMA-CM service 7471, checks the live queue pair on **both** endpoints and verifies the buffer on the receiver. Examples from the reference run follow. The device name and GID index can differ at your site.

```text
PATH hca=rocep8s0 provider=mlx5 port=1 sgid_index=3 type=RoCEv2 netdev=enp8s0
RDMA WRITE verified: 4096 bytes matched
PASS: cross-node hardware RoCEv2 WRITE, 4096 bytes verified by receiver.
```

## 5. Reproduce the three measured workloads

Use the same running VMs and execute these commands **sequentially**. Each starts a new connection and writes a separate evidence directory. `5GB` means exactly 5,000,000,000 payload bytes. `4KiB` means 4,096 bytes.

```bash
# A. Serial write-completion latency
python3 lab.py benchmark --key "$key" --payload 5GB --chunk-bytes 4KiB --queue-depth 1

# B. Change only queue depth
python3 lab.py throughput --key "$key" --payload 5GB --chunk-bytes 4KiB --queue-depth 32

# C. Keep queue depth 32 and increase write size
python3 lab.py throughput --key "$key" --payload 5GB --chunk-bytes 64KiB --queue-depth 32
```

On the first invocation the runner builds a benchmark binary on each guest. Later invocations reuse the binary when the sources match. `--payload` and `--chunk-bytes` accept whole bytes or integer SI/IEC units, `--queue-depth` accepts 1–256, and `--timeout` sets the guest benchmark deadline in seconds (default 600). The maximum chunk is 64 MiB. Run one test at a time per VM pair.

## 6. Read the results

**Recorded reference runs, one observation per configuration.** All three transferred 5,000,000,000 bytes and passed receiver-side verification.

| Run | Chunk | Depth | Writes | Elapsed (s) | Active-write Gbit/s | Verified Gbit/s | p50 (µs) | p99 (µs) | p99.9 (µs) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| A | 4 KiB | 1 | 1,220,704 | 8.630112 | — | 4.635 | 6.050 | 9.270 | 18.850 |
| B | 4 KiB | 32 | 1,220,704 | 2.106491 | 44.302 | 18.989 | 25.060 | 33.859 | 46.379 |
| C | 64 KiB | 32 | 76,294 | 1.941035 | 43.679 | 20.608 | 187.698 | 375.824 | 410.064 |

Run A used the earlier serial runner, which recorded verified throughput. Its active-write rate was not captured. The bundled runner reports both rates for all three configurations. Runs B and C used the bundled benchmark implementation. Both reached the requested depth of 32.

**Example output from run B**

```text
RDMA WRITE verified: 5000000000 bytes matched
PASS: 5,000,000,000 bytes verified | 1,220,704 writes | p50 25.060 µs | p99 33.859 µs | p99.9 46.379 µs
Throughput: 44.302 Gbit/s during writes | 18.989 Gbit/s including verification
```

**How to interpret the measurements**

- **Completion latency.** One sample spans the client's monotonic timestamp immediately before posting a signaled RDMA WRITE through its observation of the successful completion. The nearest-rank p50, p99 and p99.9 include every write and the short final write, if any. With multiple writes outstanding the samples include time in the queue and time until the client polls the completion. Remote application-consumption latency would require a timestamp or acknowledgement from that application.
- **Active-write throughput.** Payload bits divided by the sum of wall-clock write intervals. Each interval starts at the first post in a window and ends at the last observed write completion in that window. Overlapping writes count once in elapsed time.
- **Verified throughput.** Payload bits divided by elapsed time from first-window preparation to final receiver acknowledgement. This includes pattern generation, posting and polling writes, inter-window work, receiver comparison and acknowledgements. For run B, 40 billion payload bits divided by 2.106491 seconds gives 18.989 Gbit/s. Connection setup and compilation occur outside this interval. Both rates use application payload bytes.
- **What changed.** At 4 KiB, moving from depth 1 to 32 raised verified throughput **4.10×**, while p99.9 rose from **18.850 to 46.379 µs**. At depth 32, moving to 64 KiB improved verified throughput **8.5%** and reduced elapsed time by **165 ms**, while p99.9 increased to **410.064 µs**. Active-write rates stayed near 44 Gbit/s. The acknowledgement window also grew from 1 MiB to 2 MiB, so that comparison includes a change in verification frequency.
- **Comparing a customer run.** For small updates with a latency deadline, compare p99.9 at the intended chunk size and queue depth. For bulk copy, compare verified throughput and total elapsed time. Repeat each case under the same guest placement and background load, and retain individual runs to see variability. These reference figures are observations from one VM pair.

### Keep the evidence

The runner prints the new directory name. Substitute it below. Each benchmark directory contains `placement.json` (nodes, OpenShift version, NAD, VF resource and IPs), `client.log`, `server.log` and `benchmark.json`. A smoke-test directory has the placement file and the two logs.

```bash
run_dir=roce-proof-REPLACE_WITH_RUN_ID
jq . "$run_dir/placement.json" "$run_dir/benchmark.json"
grep -h '^PATH ' "$run_dir"/{client,server}.log
```

Keep `cluster-inventory.txt` beside the run, record switch port rate, MTU and QoS counters, and capture guest package versions and effective fabric MTU. Run the following after setup.

```bash
python3 - "$key" <<'PY' | tee guest-inventory.txt
import subprocess, sys
import lab
command = """
set -e
nic=$(cat /run/roce-poc-netdev)
cat /etc/os-release
uname -r
rpm -q gcc-c++ rdma-core libibverbs-utils rdma-core-devel NetworkManager ethtool
ip -br addr show "$nic"
ip -o link show "$nic"
ethtool -i "$nic"
rdma link show
"""
for vm in lab.VMS:
    print(vm, flush=True)
    subprocess.run(lab.ssh(vm, sys.argv[1], command), check=True)
PY
```

For a comparison across dates, capture the resolved container image IDs while both launcher pods are running. The Fedora tag can point to a newer build on a subsequent deployment.

```bash
oc -n "$ns" get pods -l kubevirt.io=virt-launcher -o json |
  jq '[.items[] | {pod:.metadata.name, node:.spec.nodeName,
      images:[(.status.initContainerStatuses[]?, .status.containerStatuses[]?) |
              {name, image, imageID}]}]' > launcher-images.json
```

## Appendix A. Provision VFs on two dedicated PFs if needed

This optional procedure uses the node names and NAD name from `lab.json`. Work with the cluster/network administrator to select each physical function (PF) by its full PCI address. The example policy sets the **total VF count on each selected PF to one**. Use it on dedicated, unused ports. Existing PF pools, active bonds and production uplinks need a site-specific change plan. Changing SR-IOV policy can reset a port, drain a node or trigger a reboot. [Red Hat SR-IOV network device configuration](https://docs.redhat.com/en/documentation/openshift_container_platform/4.22/html/hardware_networks/configuring-sriov-device)

```bash
sriov_ns=openshift-sriov-network-operator
client_node=$(jq -r '.nodes[0]' lab.json)
server_node=$(jq -r '.nodes[1]' lab.json)
oc -n "$sriov_ns" get sriovnetworknodestate "$client_node" "$server_node" -o yaml
read -rp 'Client dedicated PF PCI address: ' client_pci
read -rp 'Server dedicated PF PCI address: ' server_pci
read -rp 'VF VLAN ID (0 for an untagged access port): ' vlan

python3 network-plan.py --config lab.json --operator-namespace "$sriov_ns" \
  --client-pf "$client_pci" --server-pf "$server_pci" --vlan "$vlan" > network-plan.json
jq '.items[] | {kind, metadata, spec}' network-plan.json
oc create --dry-run=server -f network-plan.json
```

After review, create the client policy, wait for reconciliation and verify its PF/VF state, node readiness and resource advertisement. Repeat on the server. Check the policy took effect on the named PF even if the operator initially shows the previous `Succeeded` state.

```bash
jq '.items[0]' network-plan.json | oc create -f -
oc -n "$sriov_ns" get sriovnetworknodestate "$client_node" -o yaml
oc get node "$client_node" -o json | jq '.status.allocatable["openshift.io/rocevmpoc"]'
```

```bash
jq '.items[1]' network-plan.json | oc create -f -
oc -n "$sriov_ns" get sriovnetworknodestate "$server_node" -o yaml
oc get node "$server_node" -o json | jq '.status.allocatable["openshift.io/rocevmpoc"]'
```

After both nodes report `Ready`, both policies have synced, and the new VF is visible on each node, create the `SriovNetwork`. The operator generates the NAD. Resume at step 3.

```bash
jq '.items[2]' network-plan.json | oc create -f -
oc -n "$(jq -r .nad_namespace lab.json)" wait --for=create \
  "network-attachment-definitions.k8s.cni.cncf.io/$(jq -r .nad lab.json)" --timeout=2m
```

## Appendix B. Troubleshooting and teardown

| Symptom | First check |
|---|---|
| VM stays Pending | Inspect `oc -n roce-vm-poc describe vmi VM_NAME`, node labels, requested VF resource, free VF count and node memory. |
| Guest SSH fails | Use `virtctl -n roce-vm-poc console VM_NAME` and check boot status. Match `--key` to the public key used to render the seed. After replacing a VM, verify its new host identity before removing the corresponding entry from `lab_known_hosts`. |
| Guest has a DHCP fabric address | On first boot the VF can get a temporary DHCP address. Complete `lab.py setup`. Verify the route to the peer uses the VF and the configured static source address. |
| `mlx5_ib` unavailable or compilation fails | Confirm Fedora repositories provide `kernel-modules-$(uname -r)` for the running kernel plus the RDMA development packages. Inspect the first error in setup output. |
| `RDMA_CM_EVENT_ADDR_ERROR` or listener timeout | Verify peer ARP and routes on the two fabric NICs. Check host/switch LACP membership, access versus tagged VLAN, MTU and link state. Both guests must agree on the fabric subnet. |
| Application completes but path check fails | Read both `PATH` lines and check the actual QP's GID type, mlx5 provider and netdev against `/run/roce-poc-netdev`. A ping alone does not establish the RDMA path. |

To remove just the VMs and their cloud-init Secrets, use the manifest generated for this deployment.

```bash
oc delete -f pair.json --ignore-not-found
oc -n roce-vm-poc get vm,vmi,pod
```

If this exercise created the three network objects in Appendix A, retire the test `SriovNetwork` and then its two node policies, one node at a time, with the same reconciliation checks. Keep pre-existing network resources and the local evidence directories.

## Bundle contents and attribution

| File | Purpose |
|---|---|
| `lab.example.json` | Template for customer nodes, addresses, NAD, public key and image. |
| `lab.py` | Render VM and seed manifests, set up the guests, validate placement, run tests and collect results. |
| `inventory.sh` | Record the two configured hosts' OS, kernel, Kubernetes and VF details plus cluster and operator versions. |
| `network-plan.py` | Render optional SR-IOV policies and network for two customer-selected PFs. |
| `guest-setup.sh` | Install guest dependencies, configure the fabric NIC and compile the smoke test. |
| `src/rdma_write_demo.cpp`, `src/stream_bench.hpp`, `src/ch13/rdma_pattern.hpp` | RDMA endpoint program, streamed benchmark and smoke-test pattern. |
| `LICENSE-upstream` | Apache 2.0 license for the upstream example. |

The RDMA example and original pattern header derive from the latency-patterns-in-cpp project. The OpenShift kit adds the live hardware-path checks, receiver-verified stream, configurable queue depth and measurement runner. [Upstream example at its source revision](https://github.com/patterncatalyst/latency-patterns-in-cpp/tree/9d87fdb76f1b4a761d494355575c140d659ec405/examples/14-openshift-virt-rdma)
