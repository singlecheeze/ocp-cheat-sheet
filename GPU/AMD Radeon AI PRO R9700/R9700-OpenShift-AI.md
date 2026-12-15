# Deploy Mistral NeMo Instruct 12B on a Radeon AI PRO R9700

**OpenShift AI 3.5.6 · Bare metal · KServe Standard · Lab validation 12–14 December 2026**

Deploy [Mistral NeMo Instruct 2407](https://huggingface.co/mistralai/Mistral-Nemo-Instruct-2407) in BF16 on one Radeon AI PRO R9700. Start with a healthy OpenShift cluster and the card installed. The steps cover storage, operators, GPU discovery, the non-root ROCm runtime, model staging and verification. No preloaded images or existing AI projects are assumed.

**Choose your deployment in step 8.** Use `deploy --open-webui` for an authenticated Open WebUI 0.14.0 instance in the model project. The launcher configures the Mistral parser, multi-turn chat template and **Web Search through DDGS with Yahoo**. See [step 10.4](#104-verify-yahoo-web-search) to check the provider and enable search in new chats. Plain `deploy` starts the model alone. Both options default to **24,576 tokens** per sequence, including input and output.

**One command for first install and redeployment.** Run `python3 mistral-nemo.py deploy --open-webui` after the prerequisites are ready and while the InferenceService is absent. The launcher downloads to a new claim once and removes the successful staging pod. A retained, bound model claim takes the direct path to the predictor. Add `--reuse-weights` when you want the launcher to stop if that claim is missing.

Already have the model PVC? Use [Rebuild Mistral and Open WebUI using the existing weights](#rebuild-mistral-and-open-webui-using-the-existing-weights) to repeat the application install without a model download.

### Verified in the lab

| Check | Observed result |
|---|---|
| Model and GPU | Five verified weight shards totaling 22.813 GiB. KServe reached Ready on `ocp115.localdomain` using one `amd.com/gpu`. |
| Context and generation | `/v1/models` reported `max_model_len = 24576`. Three requests each completed with about 24,000 input tokens and 128 output tokens. |
| WebUI backend | Version 0.14.0 reported an administrator account and closed registration. The WebUI pod listed Mistral and received an authenticated chat response. |
| Conversation history | All six synthetic histories passed against the live predictor. |
| Native tool calling | The model requested `lookup_code` for Paris and returned `LYNX817` after receiving a simulated result. |
| Direct search from the WebUI pod | DDGS 9.14.4 with the Yahoo backend returned three absolute HTTPS links, including AMD’s R9700 product page. Step 10.4 checks the full chat path separately. |

The results describe the working lab configuration. The temporary-pod removal and direct reuse changes were tested locally with simulated cluster responses. Repeat steps 8–10 for live validation. The lab assembled it in stages. A complete rebuild on a second empty cluster and the final browser interaction are separate checks. Follow [step 10](#10-verify-the-dedicated-open-webui) to repeat the API tests and confirm chat in your browser.

## Installation sequence

Follow the numbered steps in order. Check each result before moving on. **Do not apply the entire `platform/` directory.** It contains an optional host configuration that can reboot every control-plane node.

| Step | Task | Continue when |
|---|---|---|
| [1](#1-prepare-the-cluster) | Prepare the cluster | API and machine pools are healthy, target host identified |
| [2](#2-provision-model-storage) | Provision storage | 40 GiB RWX for the model and, if selected, 10 GiB RWO for WebUI |
| [3](#3-check-the-host-driver) | Check the host driver | The R9700 is bound to `amdgpu` and KFD is available |
| [4](#4-install-the-gpu-operators) | Install NFD, KMM and AMD GPU Operator | All three operators have succeeded |
| [5](#5-register-the-r9700) | Apply the AMD DeviceConfig | The host advertises one allocatable AMD GPU |
| [6](#6-install-openshift-ai) | Install cert-manager, OpenShift AI, KServe and the hardware profile | Dashboard and KServe are ready |
| [7](#7-validate-rocm-and-cache-the-image) | Validate the GPU and cache the RDNA image | GPU tests pass and the runtime is present |
| [8](#8-deploy-mistral-nemo) | Deploy Mistral NeMo | The predictor checks the files on the PVC and becomes ready |
| [9](#9-verify-inference) | Verify inference | A chat request returns text and a model ID |
| [10](#10-verify-the-dedicated-open-webui) | Optional · Verify the dedicated Open WebUI | Role and tool checks pass, chat history persists and a Yahoo search returns usable links |

After installation, use [troubleshooting](#troubleshooting), [operations](#operations), [optional GPU power monitoring](#optional-power-monitoring-during-inference) and the [validated configuration](#validated-configuration) as needed.

## 1. Prepare the cluster

### Requirements

- A connected x86-64 OpenShift cluster with administrator access, available Red Hat and certified operator catalogs, and the subscriptions needed for OpenShift AI and your storage provider.
- One schedulable node with a 32 GiB Radeon AI PRO R9700. The predictor requests 4 CPUs and 32 GiB of host RAM, with limits of 8 CPUs and 48 GiB. Reserve additional capacity for the platform, storage and other workloads. The temporary staging pod requests 1 CPU and 4 GiB and has limits of 3 CPUs and 12 GiB.
- DNS and trusted HTTPS from the cluster to operator and container registries, Docker Hub, Hugging Face and its download redirects, and the Python distribution hosts used by `uv`. Its fallback uses PyPI. New pods can need network access for Python even after the model is on disk.
- For `--open-webui` only, provide a working OpenShift ingress controller, an application DNS wildcard, access to `ghcr.io` and 10 GiB of additional RWO storage. Allow 500 millicores and 1 GiB of RAM for the WebUI request, with limits of 2 CPUs and 4 GiB. Pick a cluster whose application Routes are accessible only to the intended audience. The flag creates a browser-facing HTTPS Route.
- Web Search requires DNS and outbound HTTPS from the WebUI pod to Yahoo. Page retrieval also requires access to the destination site. Search terms leave the cluster, so use public test queries and keep sensitive data out of them. No provider key or separate search service is required.
- A Linux administration host with Bash, `oc` matched to the cluster, Python 3.9 or later, `jq`, `unzip` and `column`. No local GPU or Python packages are required.

**Version scope.** The lab started on OCP 4.22.22 with RHCOS 9.8. The [OpenShift AI 3.5 installation guide](https://docs.redhat.com/en/documentation/red_hat_openshift_ai_self-managed/3.5/html-single/installing_and_uninstalling_openshift_ai_self-managed/index) consulted for this runbook lists OCP 4.19–4.20 under platform requirements. Verify current vendor support before using the lab combination in production. See the [version table](#validated-configuration) before selecting operator channels.

### Set the target once

Extract the companion archive into a clean directory. Sign in with the console’s **Copy login command** for your cluster. Use the same Bash session throughout the numbered steps. In a second terminal, repeat the directory change and variable assignments.

```bash
unzip R9700-OpenShift-AI.zip
cd R9700-OpenShift-AI
oc whoami
oc whoami --show-server
oc get nodes -o wide
```

To check this launcher's storage behavior locally, optionally run `python3 tests/test-weight-lifecycle.py -v`. It uses a simulated OpenShift API and tiny synthetic files. It makes no network requests or cluster changes. For a checksum check against the actual CephFS files, use [step 8.4](#84-verify-or-repair-the-model-files).

Replace the first two example values with the **expected** API URL and the node carrying the R9700. Keep the model name unchanged. The test wrapper checks `R9700_SERVER` and the deployment script checks `--server`. Neither changes your login context.

```bash
export R9700_SERVER='https://api.ocp4.localdomain:6443'
export GPU_NODE='ocp115.localdomain'
export NS='mistral-nemo-instruct-2407'
[[ "$(oc whoami --show-server)" == "$R9700_SERVER" ]] && echo 'API target confirmed'
oc get node "$GPU_NODE"
oc get clusterversion
oc get --raw='/readyz'
oc get co | awk 'NR==1 || $3!="True" || $4!="False" || $5!="False"'
oc get mcp
oc get scheduler cluster -o jsonpath='{.spec.mastersSchedulable}{"\n"}'
oc get catalogsources.operators.coreos.com -n openshift-marketplace
oc get subscriptions.operators.coreos.com -A
```

**Check** that the target is confirmed, `readyz` returns `ok`, the operator filter returns only its header, the pools are updated and healthy, and the GPU node is Ready and schedulable. The lab used three compact nodes with worker roles, all in the `master` machine pool. If the GPU is on a control-plane node, verify that normal workloads can schedule there.

## 2. Provision model storage

On first install, the launcher creates a **40 GiB ReadWriteMany filesystem PVC** named `mistral-nemo-weights` in step 8. Prepare its storage class now. The lab used OpenShift Data Foundation (ODF) CephFS. If you already have a suitable dynamic filesystem, skip directly to the storage class check.

### Set up ODF on bare metal

This is the local-device path for a three-node installation. Confirm the [ODF bare metal requirements and installation procedure](https://docs.redhat.com/en/documentation/red_hat_openshift_data_foundation/4.22/html/deploying_openshift_data_foundation_using_bare_metal_infrastructure/deploy-using-local-storage-devices-bm) for your topology. Storage provisioning can consume whole disks. Identify the dedicated unused devices on each participating node before selecting any device.

1. In **Ecosystem → Software Catalog**, install **Local Storage Operator** in `openshift-local-storage`. Wait for installation to succeed.
2. Install **Red Hat OpenShift Data Foundation** in `openshift-storage` using the channel matching the platform release. Enable its console plugin and wait for installation to succeed.
3. Go to **Storage → Data Foundation → Storage Systems → Create StorageSystem**. Choose a new storage class using local storage devices. Define the local volume set for the intended nodes and dedicated disks. Exclude OS, etcd and any in-use devices. Review the device list, capacity, network and protection settings before creating the storage system.
4. Wait for healthy storage and the CephFS storage class. The local disk class used to build ODF is different from the CephFS class used for the model.

```bash
oc get storagecluster -n openshift-storage
oc get cephcluster -n openshift-storage
oc get sc
```

### Check the storage class

Set the class explicitly, even when the script could discover it. A different RWX filesystem needs separate validation. Check the default storage class for platform components as well.

```bash
export MODEL_SC='ocs-storagecluster-cephfs'
oc get sc "$MODEL_SC" -o custom-columns='CLASS:.metadata.name,DRIVER:.provisioner,BINDING:.volumeBindingMode'
oc get sc
```

**Check** for the expected CephFS provisioner, healthy storage and at least 40 GiB of usable claim capacity. Leave `$NS` and the model PVC for the launcher to create. It checks ownership labels before reusing either object.

**Optional WebUI storage.** The UI uses a separate single-writer filesystem for its SQLite database. With ODF, check the RBD class below. For another provider, set `WEBUI_SC` to its equivalent ReadWriteOnce filesystem class. The combined storage request with the UI is 50 GiB.

```bash
export WEBUI_SC='ocs-storagecluster-ceph-rbd'
oc get sc "$WEBUI_SC"
oc get clusteroperator ingress
```

## 3. Check the host driver

Use the RHCOS kernel’s built-in `amdgpu` driver. The validated installation left driver building and blacklisting disabled. The following privileged host inspection is for administrators. The actual model runs as a non-root project UID.

```bash
oc debug "node/$GPU_NODE" -- chroot /host bash -c '
  uname -r
  lspci -Dnnk -d 1002:
  ls -l /dev/kfd /dev/dri/
  cat /proc/cmdline
  journalctl -k -b --no-pager | grep -Ei "GECC|amdgpu.*ECC|kfd.*device" | tail -20
'
```

**Check** for the R9700, `Kernel driver in use: amdgpu`, `/dev/kfd` and a render device. The lab showed PCI ID `1002:7551` at `0000:43:00.0` and `/dev/dri/renderD128`. Device addresses and render numbers vary. If the card or driver is missing, correct the host issue before installing the device plugin.

### Match the lab’s ECC setting if needed

The successful deployment had GECC enabled and 29.86 GiB available to ROCm. To match that setting, complete the [GECC maintenance procedure](#gecc-maintenance) now if the boot log does not already confirm it. Return here after the pool recovers. GECC was a lab configuration choice. Its activation did not resolve the suspended-counter issue. Keep automatic power management enabled.

## 4. Install the GPU operators

Use classic Operator Lifecycle Manager (OLM) subscriptions in this order. The included files follow [AMD’s OpenShift installation procedure](https://instinct.docs.amd.com/projects/gpu-operator/en/latest/installation/openshift-olm.html). Review the catalog heads first. These subscriptions use automatic approval and can install newer versions than the recorded lab versions.

```bash
for package in nfd kernel-module-management amd-gpu-operator cert-manager-operator rhods-operator; do
  oc get packagemanifest "$package" -n openshift-marketplace -o json |
    jq '{package:.metadata.name,catalog:.status.catalogSource,
         channels:[.status.channels[] | {name,currentCSV}]}'
done
oc get operatorgroup -A
```

Each subscription file creates a namespace, an OperatorGroup and a Subscription. Use the following blocks individually on a new cluster. If an operator is already installed, check its status and reuse it. Avoid duplicate OperatorGroups and discovery instances. For each step, wait for the named operator’s ClusterServiceVersion (CSV) to show `Succeeded` before continuing. If needed, repeat the `oc get` checks.

### 4.1 Node Feature Discovery

```bash
oc create -f platform/01a-nfd.yaml
oc get csv -n openshift-nfd
```

Once the NFD CSV succeeds, create a single discovery instance.

```bash
oc create -f platform/01b-nfd-instance.yaml
oc get nodefeaturediscovery -A
oc get pods -n openshift-nfd -o wide
oc get nodes -L feature.node.kubernetes.io/pci-1002.present
```

Check for `nfd-instance` and a running NFD worker on the GPU host. The optional file `platform/optional-r9700-rule.yaml` adds a PCI family label for deployments that require it. This selector-free installation does not need that rule.

### 4.2 Kernel Module Management

```bash
oc create -f platform/02-kernel-module-management.yaml
oc get csv -n openshift-kmm
oc get pods -n openshift-kmm
oc get crd modules.kmm.sigs.x-k8s.io
```

Check that the KMM controller and webhook are running. The lab installed KMM before the AMD operator completed installation, even though the operating system provided the driver.

### 4.3 AMD GPU Operator

```bash
oc create -f platform/03-amd-gpu-operator.yaml
oc get csv -n openshift-amd-gpu
oc get pods -n openshift-amd-gpu
oc get crd deviceconfigs.amd.com
```

**Check** that the AMD controller is ready and the DeviceConfig CRD exists. The GPU Operator for NVIDIA is optional for separate NVIDIA workloads. If using both vendors, keep one shared NFD instance.

## 5. Register the R9700

Apply the final working configuration directly. It keeps the host driver, enables the AMD device plugin and node labeller, and leaves the metrics exporter disabled. The exporter polled unreliable ECC counters while the lab card was suspended, which caused the GPU to be marked unhealthy. With it disabled, its hardware health reporting and metrics are unavailable. See [GPU health](#gpu-health) for the evidence and precautions.

```yaml
apiVersion: amd.com/v1alpha1
kind: DeviceConfig
metadata:
  name: radeon-r9700
  namespace: openshift-amd-gpu
spec:
  driver:
    enable: false
    blacklist: false
  devicePlugin:
    enableDevicePlugin: true
    enableNodeLabeller: true
  metricsExporter:
    enable: false
    serviceType: ClusterIP
```

```bash
oc apply --dry-run=server -f platform/04-deviceconfig.yaml
oc apply -f platform/04-deviceconfig.yaml
oc get deviceconfig.amd.com radeon-r9700 -n openshift-amd-gpu -o json | jq '.status'
oc get ds,pods -n openshift-amd-gpu -o wide
oc get node "$GPU_NODE" -o json | jq '{
  node:.metadata.name,
  capacity:.status.capacity["amd.com/gpu"],
  allocatable:.status.allocatable["amd.com/gpu"],
  nvidia:.status.allocatable["nvidia.com/gpu"]}'
```

**Check** for AMD capacity `1` and allocatable `1` on the GPU host. With no DeviceConfig selector, the lab had three desired plugin and labeller pods, with only the instance on the equipped node ready. The two unequipped nodes waited in `Init:0/1`. Check the actual node resources and the GPU host's pods even when DeviceConfig reports Ready.

## 6. Install OpenShift AI

### 6.1 Install cert-manager first

In **Ecosystem → Software Catalog**, select **cert-manager Operator for Red Hat OpenShift**. Use the recommended `cert-manager-operator` namespace and all-namespaces scope. Check the `stable-v1` channel against the catalog output from step 4. Wait for the CSV to succeed and the controller, webhook and CA injector to become ready.

```bash
oc get csv -n cert-manager-operator
oc get pods -n cert-manager
oc get crd certificates.cert-manager.io
```

### 6.2 Install Red Hat OpenShift AI

Install **Red Hat OpenShift AI** from Red Hat Operators into `redhat-ods-operator`. Select a channel that provides the intended 3.5 release, checking the candidate CSV against `rhods-operator.3.5.6`. Wait for the operator to succeed. This deployment uses single-node Standard KServe. The distributed llm-d components such as Leader Worker Set and Connectivity Link are unnecessary for this path.

```bash
oc get csv -n redhat-ods-operator
oc get pods -n redhat-ods-operator
oc get datasciencecluster
```

### 6.3 Enable Dashboard and KServe

On a new installation with no DataScienceCluster, create the included v2 resource. It sets Dashboard and KServe to `Managed` and unrelated optional components to `Removed`. If a DataScienceCluster already exists, enable these two components on it instead of creating a second object.

```bash
oc create --dry-run=server -f platform/05-fresh-dsc.yaml
oc create -f platform/05-fresh-dsc.yaml
oc get datasciencecluster default-dsc -o json | jq '{
  phase:.status.phase,dashboard:.spec.components.dashboard,kserve:.spec.components.kserve}'
oc get crd inferenceservices.serving.kserve.io hardwareprofiles.infrastructure.opendatahub.io
oc get pods -n redhat-ods-applications | grep -Ei 'dashboard|kserve'
```

Wait for `default-dsc` to reach `Ready` and both APIs to exist. Recheck the pods and component status if reconciliation is still in progress.

### 6.4 Add the global AMD hardware profile

```bash
oc apply --dry-run=server -f platform/r9700-hardware-profile.yaml
oc apply -f platform/r9700-hardware-profile.yaml
oc get hardwareprofiles.infrastructure.opendatahub.io amd-radeon-r9700 -n redhat-ods-applications
```

**Check** that `amd-radeon-r9700` appears in `redhat-ods-applications`. The profile offers one `amd.com/gpu`, 2–32 CPU with a default of 8, and 8–128 GiB of host memory with a default of 32 GiB. It has no node selector. The launcher requests the same GPU resource directly in its predictor. A dashboard profile alone cannot provide the `gfx1201` kernels required by the model.

## 7. Validate ROCm and cache the image

### 7.1 Prepare for large image pulls

The lab stored etcd and container layers on the same Samsung SSD 990 boot drive. During large image operations, API GET p99 approached 60 seconds and the etcd WAL latency histogram reached its highest finite bucket of 8.192 seconds. Schedule one pull at a time during a maintenance window. Wait for the control plane to recover between pulls.

The helper creates short-lived GPU test pods in `ai-test` using that project's assigned non-root UID. This namespace is separate from the project that will hold the model.

```bash
oc get --raw='/readyz'
oc get co etcd kube-apiserver
oc create namespace ai-test
```

### 7.2 Run the HIP and VRAM checks

On the first run, `--pull` permits the development image to download if missing. Run these commands sequentially. The second uses the image already cached by the first.

```bash
bash tests/run-test.sh hip --pull
```

Check for `AMD Radeon AI PRO R9700`, `gfx1201` and `PASS: All 16777216 GPU calculations verified` before continuing.

```bash
bash tests/run-test.sh vram
```

Expect `PASS: 24 GiB, 4 patterns, 0 mismatches`. The VRAM test covers zeros, ones, an address pattern and its inverse. The lab reported 29.86 GiB of usable VRAM with GECC, so the test covers part of that memory. Investigate any mismatch before serving a model.

### 7.3 Cache the RDNA vLLM image

The exact tag tested was `docker.io/rocm/vllm:rocm7.14.1_rdna_ubuntu24.04_py3.14_pytorch_2.11_vllm_0.23.0`. The two Red Hat ROCm builds tested in the lab recognized the Radeon but lacked the `gfx1201` PyTorch kernels. Use the AMD RDNA image supplied in the helper and launcher.

```bash
oc get --raw='/readyz'
oc get co etcd kube-apiserver
bash tests/run-test.sh warm --pull
oc get pods -n ai-test -o wide
oc get --raw='/readyz'
oc get co etcd kube-apiserver
```

**Check** for `RDNA-image-present`, a completed warm-up pod on the R9700 host and a healthy API. The warm-up verifies image availability. The predictor will run the actual BF16 calculation. All three test pods must finish before the predictor can use the single GPU. The launcher defaults to `imagePullPolicy: Never` for both the downloader and predictor. If the node removes the image later, repeat the warm-up.

## 8. Deploy Mistral NeMo

### 8.1 Review the tested settings

The [Mistral NeMo Instruct 12B checkpoint](https://huggingface.co/mistralai/Mistral-Nemo-Instruct-2407) comes from Mistral AI and NVIDIA under the Apache 2.0 license. The launcher uses a pinned model revision and the tested runtime settings below. No manual editing of the Python script is required.

| Setting | Tested value | Reason |
|---|---|---|
| Project, InferenceService and served model | `mistral-nemo-instruct-2407` | Dedicated project, separate from the GPU test pods |
| Revision | [04d8a90549d23fc6bd7f642064003592df51e9b3](https://huggingface.co/mistralai/Mistral-Nemo-Instruct-2407/tree/04d8a90549d23fc6bd7f642064003592df51e9b3) | Fixed repository contents |
| Precision | BF16, unquantized | 22.813 GiB verified across five shards |
| GPU | `amd.com/gpu: 1`, one replica | 29.86 GiB seen with GECC, no NVIDIA request |
| Model length | **24,576 total tokens**, one sequence | 3.750 GiB of BF16 KV data at full length, with 2,496 cache tokens to spare in the lab |
| vLLM | GPU utilization 0.92, eager, `TRITON_ATTN`, chunked prefill 1,024 | Target budget about 27.47 GiB including weights, cache and runtime |
| Host resources | Request 4 CPU and 32 GiB, limits 8 CPU and 48 GiB | Host memory includes scratch and file cache |
| Storage | 40 GiB RWX filesystem claim `mistral-nemo-weights` | Download once, mount read-only for serving |
| Service | KServe Standard custom predictor, cluster-local visibility | Smoke test through `oc exec` and loopback. Only the optional UI gets a browser Route |

The [model config](https://huggingface.co/mistralai/Mistral-Nemo-Instruct-2407/blob/04d8a90549d23fc6bd7f642064003592df51e9b3/config.json) gives 40 layers, 8 KV heads and a head dimension of 128. Each cached token costs 2 × 40 × 8 × 128 × 2 bytes. The full advertised context would consume about 20 GiB of KV data at 131,072 tokens, before weights. vLLM may reserve more cache than the minimum for a single request. The lab measured 27,072 tokens of cache capacity. See [measured performance](#baseline-on-13-december-2026) for the 24K results.

### 8.2 Start the deployment

Both `deploy` and `serve` default to **24,576 total tokens**. No context flag is needed. Budget for the entire rendered conversation, including the chat template and the response. Reserving 2,048 tokens for the response leaves 22,528 for input. To start smaller, append `--context 4096` to either command.

With `--open-webui`, the launcher also starts vLLM with `--enable-auto-tool-choice --tool-call-parser mistral` and generates the compatible chat template under `/demo`. No separate activation command or edits to the model PVC are needed.

Keep the Bash variables from steps 1 and 2. Check the expected cluster and storage class, then start one deployment. Allow the command to finish. Let the launcher create the project on first install. For a manually recreated project, see [step 8.4](#84-verify-or-repair-the-model-files) before proceeding.

```bash
oc whoami --show-server
oc get sc "$MODEL_SC"
```

**Choose one command.** For Mistral with its own Open WebUI, use the following command. The lab defaults allow the shorter `python3 mistral-nemo.py deploy --open-webui` when there is exactly one CephFS class and the RBD class has its default name.

```bash
python3 mistral-nemo.py deploy --open-webui \
  --server "$R9700_SERVER" --storage-class "$MODEL_SC" \
  --webui-storage-class "$WEBUI_SC"
```

For Mistral alone, use the following command and skip step 10.

```bash
python3 mistral-nemo.py deploy --server "$R9700_SERVER" --storage-class "$MODEL_SC"
```

The script handles the following steps in order.

1. **Project and permissions.** It creates `mistral-nemo-instruct-2407`, reads the namespace UID and supplemental group ranges, and sets `runAsUser` and `fsGroup` on both pods. If the group range is missing, it uses the start of the UID range. The lab assigned `1001200000` for both on the first deployment and `1001210000` for both when the project was recreated. Allow OpenShift to assign your own values. This group setting made the CephFS mount writable without running as root.
2. **Admission and storage.** The launcher checks the InferenceService with a server dry run. On first use it creates `mistral-nemo-weights`, a 40 GiB RWX claim. With an existing launcher-owned, bound claim and no unfinished download, it goes straight to the predictor. It checks the claim UID before serving. A new project with the same name cannot restore a deleted claim.
3. **First download.** The temporary CPU-only `mistral-nemo-stage` pod uses the cached RDNA image on a GPU node. It tests write access, prepares Python 3.14, checks the chat template and downloads the five indexed shards. It skips the duplicate consolidated weights.
4. **Integrity and removal.** The downloader checks file sizes and SHA-256 against the pinned Hub revision, then atomically publishes `/weights/04d8a90549d23fc6bd7f642064003592df51e9b3/.verified` containing the revision. The launcher prints the final logs, confirms success and removes the matching pod. Failed pods remain available for diagnosis. Keep the terminal open for automatic removal.
5. **Inference.** KServe mounts the claim read-only. Before preparing Python or starting vLLM, the predictor checks the marker, metadata, index, expected five filenames and readable nonempty shards. It also checks aggregate size against the index when supplied. It then checks the R9700, runs the matrix test and starts vLLM. The launcher waits up to 25 minutes for Ready and sends a chat request. This startup check does not hash all 22.813 GiB. Use `verify` in [step 8.4](#84-verify-or-repair-the-model-files) for a complete shard checksum pass.
6. **Optional WebUI.** With `--open-webui`, the launcher checks the additional storage class before staging and creates a stable model API key before serving. Once chat works, it starts WebUI with a separate data volume and administrator credentials. It verifies the presence of an admin account, login enforcement, closed registration and a working authenticated model request from the WebUI pod before creating the browser Service and HTTPS Route. This stage can pull the WebUI image independently of the model’s image policy. The WebUI Deployment sets the [Yahoo defaults](#104-verify-yahoo-web-search). Startup checks use the local model and do not send a public search query.

### 8.3 Follow progress

In a second terminal, sign in to the same cluster and use the extracted directory. These checks can be repeated while the deployment runs. Set `R9700_SERVER` as in step 1.

```bash
NS=mistral-nemo-instruct-2407
oc get pod,pvc,inferenceservices.serving.kserve.io -n "$NS" -o wide
python3 mistral-nemo.py status --server "$R9700_SERVER"
```

If you want to follow a new download while the temporary pod is running, use `oc logs -f -n "$NS" mistral-nemo-stage -c download`. Logs can be unavailable during `ContainerCreating` and disappear after deletion. The launcher's first-download output should include a line like this.

```text
PASS 5 verified shards, 22.813 GiB 04d8a90549d23fc6bd7f642064003592df51e9b3
```

For a redeployment with a bound claim, expect `Reusing mistral-nemo-weights`. No staging pod is needed. In either case the new predictor should log `PASS. PVC marker, metadata, index and five readable shards checked` before vLLM starts.

```bash
oc -n "$NS" get pvc mistral-nemo-weights
oc -n "$NS" get pods -o wide
oc -n "$NS" logs -l "serving.kserve.io/inferenceservice=$NS" \
  -c kserve-container --tail=-1 | grep -E 'PVC marker|Model PVC validation|R9700 matrix'
```

**Check** for a Bound claim and a Ready InferenceService. In steady state the application has a predictor pod and, if selected, an Open WebUI pod. A missing `mistral-nemo-stage` is expected. A tokenizer warning appeared during the lab run. See [tokenizer warning](#tokenizer-warning) for the optional comparison.

### 8.4 Verify or repair the model files

Skip this section for a healthy install. The marker on the model volume survives pod removal. The launcher accepts markers from the earlier release. A leftover successful staging pod is removed on the next deploy, serve, verify or cleanup after the launcher checks ownership, revision and PVC identity. No manual pod deletion is needed.

| Command | Storage behavior |
|---|---|
| `deploy --open-webui` | Create and populate a missing claim. Reuse a bound claim. Reconnect to a matching active download or retry a failed download. |
| `deploy --open-webui --reuse-weights` | Require a bound model PVC. Never provision or download weights. |
| `serve --open-webui` | Start serving from the existing bound claim without staging. |
| `verify` | Check the existing marker, index and all five [SHA-256 digests](#verified-model-files) in a temporary read-only CPU pod. `stage --reuse-weights` is an alias. |
| `stage` | Explicitly prepare or repair the PVC with serving stopped. Refresh metadata from the Hub, hash local shards and fetch only missing or invalid shards. |

**Full local check.** You can run this with Mistral online. It reads approximately 22.8 GiB from CephFS and needs the cached image. The verifier does not write to the PVC, fetch weights or restart the predictor. Like a downloader, it is removed after success. Allow this check to finish before running another lifecycle command.

```bash
python3 mistral-nemo.py verify --server "$R9700_SERVER"
```

**Missing marker or damaged files.** A bound PVC alone cannot prove that the files are valid. If the startup check fails, vLLM stays down. Inspect the predictor or failed staging logs. Check that the correct storage is mounted and readable before repairing. For example, a previously interrupted install can leave an empty bound claim. If the only issue is a transient mount or permission error, correct it first. To repair local model files, stop the service, wait for its pods to disappear, then run these commands in order. Stop on any error. This procedure can contact Hugging Face. It preserves WebUI data.

```bash
python3 mistral-nemo.py stop --server "$R9700_SERVER"
oc -n "$NS" get pods -l "serving.kserve.io/inferenceservice=$NS"
```

Proceed when no predictor remains.

```bash
python3 mistral-nemo.py stage --server "$R9700_SERVER" &&
  python3 mistral-nemo.py deploy --open-webui --reuse-weights --server "$R9700_SERVER"
```

For model-only installations omit `--open-webui`. If you want to forbid any model download, use `verify` and investigate the PVC or restore a backup instead of running `stage`.

**Manually recreated namespace.** Inspect the target first. Deleting the project removes its namespaced claims. The underlying volume may have been reclaimed. If the old PV is `Released` with `Retain`, investigate recovery before provisioning new storage.

```bash
oc whoami --show-server
oc get namespace "$NS" --show-labels
oc -n "$NS" get pvc,pods
oc get pv -o json | jq -r --arg ns "$NS" '.items[] |
  select(.spec.claimRef.namespace==$ns) |
  [.metadata.name,.spec.claimRef.name,.status.phase,.spec.persistentVolumeReclaimPolicy] | @tsv'
```

Only if you created this empty project exclusively for this deployment and confirmed that no model storage needs recovery, add the launcher metadata. Do not relabel someone else's project or override a conflicting `app` label.

```bash
oc label namespace "$NS" app=r9700-mistral-nemo \
  opendatahub.io/dashboard=true modelmesh-enabled=false
oc annotate namespace "$NS" openshift.io/display-name="Mistral NeMo Instruct 2407"
```

Then repeat [step 8.2](#82-start-the-deployment). If the claim was deleted and no recoverable copy exists, a fresh deployment will download the weights again. For future tests use [cleanup](#rebuild-mistral-and-open-webui-using-the-existing-weights) and keep the namespace.

## 9. Verify inference

The launcher's built-in question is “What is the capital of France? Answer in one sentence.” The validated deployment returned the following response.

```text
The capital of France is Paris.
Model mistral-nemo-instruct-2407 Usage {'prompt_tokens': 15, 'total_tokens': 23, 'completion_tokens': 8, 'prompt_tokens_details': None}
```

Confirm the service conditions, actual GPU placement, model ID and ability to answer a second prompt.

```bash
oc get inferenceservice.serving.kserve.io "$NS" -n "$NS" -o json |
  jq '.status.conditions[] | select(.type=="Ready")'
oc get pods -n "$NS" -l "serving.kserve.io/inferenceservice=$NS" -o json |
  jq '.items[] | {pod:.metadata.name,node:.spec.nodeName,
    containers:[.spec.containers[]|{name,resources}],
    imageIDs:[.status.containerStatuses[]?|{name,imageID}]}'
python3 mistral-nemo.py ask "Explain a Kubernetes pod in two sentences." --server "$R9700_SERVER"
python3 mistral-nemo-bench.py --inspect --server "$R9700_SERVER"
```

**Model verification passes** when the Ready condition is true, the predictor requests one `amd.com/gpu` on the expected host, and the API returns a nonempty completion under the expected model name. Exact wording and token counts can vary. For a default deployment, confirm `active limit 24,576 total tokens` in the inspection output. If you set `--context`, check for that value instead. The [optional long-context benchmark](#optional-long-context-benchmark) exercises the 24K setting beyond the short chat test.

The client uses `oc exec` in the ready predictor and calls `http://127.0.0.1:8080/v1/chat/completions` with a pod-local API key. The user running `ask` needs permission to execute in the pod. Model-only deployments rotate the key whenever the predictor starts. With `--open-webui`, the predictor reads the persistent key from `mistral-api-key` and keeps the same local client interface. External model Routes and dashboard Playground integration remain outside this procedure.

---

## 10. Verify the dedicated Open WebUI

Skip this step for a model-only deployment. With `--open-webui`, the launcher builds an independent instance in `mistral-nemo-instruct-2407`. It preconfigures the model connection, creates the first administrator on an empty database and disables public signup. No manual API key entry or existing WebUI is required.

### 10.1 Check the resources and get the URL

Wait for the launcher to print the WebUI URL. The successful lab check reported the following before the URL.

```text
WebUI version 0.14.0
PASS. Admin present, registration closed, model listed and chat answered from the WebUI pod.
```

Check both claims and retrieve the assigned URL.

```bash
export NS='mistral-nemo-instruct-2407'
oc -n "$NS" get deployment/open-webui pvc/open-webui-data pvc/mistral-nemo-weights
oc -n "$NS" get svc/mistral-api svc/open-webui route/open-webui
oc -n "$NS" get route open-webui -o jsonpath='https://{.spec.host}{"\n"}'
```

Expect one available WebUI replica and two `Bound` claims. The lab reported 40 GiB RWX on `ocs-storagecluster-cephfs` for weights and 10 GiB RWO on `ocs-storagecluster-ceph-rbd` for WebUI. Use the **HTTPS Route** in your browser. The browser talks to WebUI. Its backend uses the internal model address `http://mistral-api.mistral-nemo-instruct-2407.svc.cluster.local:8080/v1`.

| Object in the Mistral project | Purpose |
|---|---|
| `open-webui` Deployment and service account | One non-root CPU pod, one worker, `Recreate` strategy and no mounted service account token |
| `open-webui-data` PVC | 10 GiB RWO filesystem at `/app/backend/data` for SQLite accounts, settings, uploads and chat history |
| `mistral-api-key` Secret | Shared application credential for the predictor and WebUI backend. It persists across pod restarts. |
| `open-webui-secrets` Secret | Independent signing key and initial administrator password |
| `mistral-api` Service | Internal TCP 8080 to the KServe predictor, selected by `serving.kserve.io/inferenceservice` |
| `open-webui` Service and Route | WebUI port 8080, edge TLS, HTTP redirect and 300-second router timeout |

The UI uses the explicit release tag `ghcr.io/open-webui/open-webui:v0.14.0` with `IfNotPresent`. The launcher checks the version reported by the application before creating the Route. The launcher uses OpenShift’s project UID and group, drops all capabilities and requests no GPU for WebUI.

### 10.2 Verify conversation history and native tool calling

Run these checks after the predictor is Ready. Both commands send synthetic requests directly to vLLM. They leave the running configuration unchanged and do not read saved chats.

```bash
python3 mistral-nemo.py test-roles --server "$R9700_SERVER"
python3 mistral-nemo.py test-tools --server "$R9700_SERVER"
```

**Successful output from the live R9700 deployment on 14 December 2026**

```text
PASS ordinary two turns
PASS consecutive users
PASS multiple system messages
PASS split assistant reply
PASS empty tool list
PASS user after a tool result
All six synthetic histories accepted.
PASS. Received a structured call for Paris.
PASS. Model read the simulated result and returned LYNX817.
```

The first test verifies that the predictor accepts each conversation layout. The second verifies that vLLM returns a structured call and the model uses the simulated response. No external tool runs. The generated template joins adjacent text from the same speaker, treats empty call lists as text and preserves the link between each call and its result. The tokenizer on the read-only model claim stays unchanged.

### 10.3 Sign in and verify browser chat

1. Open the Route and use **Sign in**. The initial username is **`admin@mistral.example.com`**. This local account does not require a mailbox.
2. In a private terminal, retrieve the generated initial password. Keep it out of logs, pasted diagnostics and screenshots.

```bash
oc -n "$NS" get secret open-webui-secrets \
  -o jsonpath='{.data.WEBUI_ADMIN_PASSWORD}' | base64 --decode
printf '\n'
```

3. Sign in and change the password in the account settings. The Secret supplies only the first password. Changing it later does not reset an existing database account. Keep the signing key stable and restrict read access to both Secrets and backups.
4. Start a new text chat, select `mistral-nemo-instruct-2407` and ask “What is the capital of France? Reply with the city only.” Expect “Paris” or a similar answer. Reload the page and verify that the chat remains available.
5. In the same chat, ask “Which country is that city in?” Confirm that the reply refers to France. Keep **Function Calling** on **Native** for tool use. If you have an approved read-only tool, try one request and a follow-up that uses its result.

### 10.4 Verify Yahoo web search

`deploy --open-webui` and `serve --open-webui` enable Web Search when creating the dedicated WebUI. No extra launcher flag is required. The five values below apply only to the WebUI container.

| Admin Panel → Settings → Web Search | Deployment variable | Value |
|---|---|---|
| Web Search enabled | `ENABLE_WEB_SEARCH` | `true` |
| Web Search Engine → DDGS | `WEB_SEARCH_ENGINE` | `duckduckgo` |
| DDGS Backend → Yahoo | `DDGS_BACKEND` | `yahoo` |
| Search Result Count | `WEB_SEARCH_RESULT_COUNT` | `3` |
| Concurrent Requests | `WEB_SEARCH_CONCURRENT_REQUESTS` | `1` |

Open WebUI uses `duckduckgo` as the internal name for DDGS. The separate `yahoo` value selects the provider. In the lab, Yahoo returned three usable links for the R9700 query. The other tested backends returned empty results, relative paths or a connection failure.

**Check the Deployment.** This prints only the five search settings, without exposing credentials.

```bash
oc -n "$NS" get deployment open-webui -o json |
  jq -r '.spec.template.spec.containers[] | select(.name=="open-webui") |
    .env[] | select(.name | test("^(ENABLE_WEB_SEARCH|WEB_SEARCH_ENGINE|DDGS_BACKEND|WEB_SEARCH_RESULT_COUNT|WEB_SEARCH_CONCURRENT_REQUESTS)$")) |
    "\(.name)=\(.value)"' | sort
```

**Check the effective settings.** In **Admin Panel → Settings → Web Search**, confirm the table above and save any changes. A retained `open-webui-data` PVC can contain administrator settings that override environment defaults. For an existing instance, set these values in the Admin Panel directly. There is no need to delete data, restart Mistral or download the model. An older Deployment can show no search variables even when its saved settings are correct.

**Enable search in the chat.** In **Admin Panel → Settings → Models**, edit `mistral-nemo-instruct-2407`. Keep **Function Calling** set to **Native** and check the **Web Search** capability and the Web Search category under **Builtin Tools**. To start new conversations with search switched on, select **Default Features → Web Search** and save. For a single conversation, enable **+ → Web Search** in the chat input. Users also need Web Search permission.

**Verify the complete path.** Open a new chat with Web Search on and send this prompt.

> Use search_web to search for “AMD Radeon AI PRO R9700 specifications”. Request three results and show only the titles and exact URLs returned by the tool. If the tool fails, report the error and stop.

Expand the `search_web` result. Look for relevant titles and full `https://` or `http://` URLs. Results can change over time. The lab’s direct query returned TechPowerUp, AMD and GPU Smith. If the tool returned an error, disregard any links generated afterward. The launcher's `test-tools` command checks a simulated function call separately.

To check page retrieval, ask the model to call `fetch_url` with the `url` argument set to a public link from the results. Confirm the tool output contains page text. A destination site can restrict page retrieval even when search succeeds.

**Installation complete.** Confirm that the API checks passed, the browser displays both turns after a refresh and the search tool returned usable results. The 24,576-token budget covers the system prompt, tool definitions, chat history, retrieved content and response. Requests share one sequence slot. For failures, see [WebUI troubleshooting](#webui-troubleshooting).

**Access boundary.** Anyone who can reach the application Route can reach its sign-in page. Restrict ingress to the intended audience. The router terminates TLS and the internal connections use HTTP. Review namespace network policies for router access to WebUI, DNS and WebUI-to-predictor traffic on port 8080. A ClusterIP alone does not restrict clients. The [vLLM API key](https://docs.vllm.ai/en/latest/usage/security/) protects only certain endpoints. Keep the model internal.

---

## Troubleshooting

Run these checks first. The script's `status` command shows pod and service state and recent logs. If the project was never created, inspect the failed installation step first.

```bash
python3 mistral-nemo.py status --server "$R9700_SERVER"
oc get events -n "$NS" --sort-by=.metadata.creationTimestamp | tail -25
```

| Symptom | Next check |
|---|---|
| Operator remains Installing | Check the operator namespace's subscription, InstallPlan, CSV conditions and events. Verify that KMM is running before diagnosing the AMD operator |
| AMD capacity or allocatable is zero | Inspect the R9700 node's device plugin, driver, power and [GPU health](#gpu-health). Check for another pod requesting the card |
| `ErrImageNeverPull` | Verify the image tag and assigned node. A waiting pod can reserve the GPU. Resolve that reservation before running the warm-up in step 7 |
| HIP binary cannot load `libamdhip64.so.7` | The supplied tests set `LD_LIBRARY_PATH` to include `/opt/rocm/lib`, `/opt/rocm/core/lib` and `/opt/rocm/lib64` before execution |
| `ModuleNotFoundError: torch` or `hipErrorInvalidImage` | Verify the selected interpreter and the RDNA image. See [runtime details](#runtime-details) |
| PVC remains Pending | Check `oc describe pvc mistral-nemo-weights -n "$NS"`, the class, quota, RWX capability and storage health |
| `Permission denied` at `/weights` | Check the [CephFS group configuration](#cephfs-group-configuration) |
| Hub transfer or shard verification fails | Check DNS, TLS, storage and Hub rate limits. After correcting the cause, retry step 8.2 if the service does not exist. The launcher reuses valid local files and verifies them again |
| Interrupted terminal session | Inspect status. Retry step 8.2 to reconnect to an active download. Retry `verify` for a verifier. If the service already exists, follow its logs and use `ask` when ready |
| Missing or mismatched `.verified`, index error or failed checksum | See [step 8.4](#84-verify-or-repair-the-model-files). A failed verifier blocks serving until a successful retry or repair |
| Project lacks `app=r9700-mistral-nemo` | Check project ownership and original PV status in [step 8.4](#84-verify-or-repair-the-model-files) |
| Predictor remains Pending | Inspect scheduler events for insufficient CPU, RAM or GPU and check the warm-up pod has terminated. Allocatable capacity does not subtract resources held by other pods |
| GPU memory error | Check the card, usable VRAM, BF16, one sequence and 0.92 memory budget. If the weights load but the KV cache cannot fit 24,576 tokens, inspect the startup log. Use a smaller explicit `--context` when starting the predictor with the retained weights |

### WebUI troubleshooting

If the model is Ready and the UI step failed, keep the model running. Inspect the following resources. Some may be absent if startup stopped early.

```bash
oc -n "$NS" get pods,pvc,svc,route -o wide
oc -n "$NS" get events --sort-by=.metadata.creationTimestamp | tail -30
oc -n "$NS" logs deployment/open-webui --tail=60
oc -n "$NS" get endpointslices.discovery.k8s.io \
  -l kubernetes.io/service-name=mistral-api
```

| Symptom | Action |
|---|---|
| `open-webui-data` Pending | Check RWO provisioning, capacity, quota, and pod scheduling. Verify the selected class supports a filesystem mount. |
| WebUI image pull fails | Check registry reachability and pull credentials for `ghcr.io`. Leave the working ROCm image and model PVC in place. |
| No administrator or registration still open | The launcher withholds the initial Route. Check the pinned image, database permissions, Secret references and startup logs. Do not enable anonymous access. |
| Model probe times out or returns 401 | Check KServe readiness, the `mistral-api` endpoints, network policies and the `mistral-api-key` Secret references on both workloads. |
| HTTP 400 about alternating roles | Repeat [step 10.2](#102-verify-conversation-history-and-native-tool-calling). If all six pass, start a new text-only chat without attachments or extra tools. Check for missing user turns or custom instructions in the affected chat. |
| Tool call rejected | Confirm you deployed with `--open-webui`, run `test-tools` and check the predictor logs. For browser-only failures, check Native mode and the selected tool permissions. |
| Web Search missing or `Tool "fetch_url" not found` | Check the instance, model, group permissions and chat toggle in [step 10.4](#104-verify-yahoo-web-search). Start a new chat after saving. |
| `No GOOGLE_PSE_API_KEY or GOOGLE_PSE_ENGINE_ID` | Check saved settings. Select DDGS and Yahoo, save and start a new chat. Yahoo requires no Google credentials. |
| `No results found` or relative `/go/v1/` paths | Verify the selected backend is Yahoo. Use the direct check below to isolate provider and connectivity issues. |
| Route admission pending | Inspect `oc -n "$NS" describe route open-webui` and the ingress controller. |
| Model works through `ask` but the browser cannot find it | Check **Admin Panel → Settings → Connections** against the internal address in step 10.1. Saved configuration can override environment defaults. |

**Test Yahoo directly from the WebUI pod.** The following optional command sends one public query using the installed DDGS package. It bypasses chat and saved WebUI settings. It does not change the deployment.

```bash
oc -n "$NS" exec -i deployment/open-webui -c open-webui -- python3 - <<'PYTHON'
from importlib.metadata import version
from urllib.parse import urlsplit
from ddgs import DDGS

print("DDGS", version("ddgs"), flush=True)
rows = list(DDGS(timeout=15).text("AMD Radeon AI PRO R9700 specifications",
                                  backend="yahoo", max_results=3))
usable = 0
for row in rows:
    url = row.get("href") or ""
    parsed = urlsplit(url)
    if parsed.scheme in ("https", "http") and parsed.hostname:
        print(row.get("title"), url)
        usable += 1
if not usable:
    raise SystemExit("No usable Yahoo links returned")
print("Usable links", usable)
PYTHON
```

If this works and chat fails, check saved provider settings, model tools, permissions and the chat toggle. If the direct check fails, inspect the error, DNS, HTTPS egress and provider availability before changing inference settings.

For an interrupted `--open-webui` installation, correct the cause and retry just the UI step. This checks the existing predictor, reuses matching resources, creates missing ones, and repeats the connection checks. It never stages weights, restarts Mistral or replaces unrelated objects.

```bash
python3 mistral-nemo.py webui --server "$R9700_SERVER"
```

If the first attempt stopped before creating the UI claim and you selected a different RWO class, also supply `--webui-storage-class "$WEBUI_SC"`. Once created, the launcher uses the claim’s class.

### CephFS group configuration

The lab's first staging attempt used the assigned UID but had only group 0. The verified fix sets the namespace-derived `fsGroup` on both pods. The downloader checks write access before Python setup, while the predictor reads the same claim read-only. Do not hardcode the lab UID, grant broader privileges or delete the PVC to address a permissions error.

```bash
NS=mistral-nemo-instruct-2407
oc logs -n "$NS" mistral-nemo-stage -c download | head -15
oc get pod -n "$NS" mistral-nemo-stage -o json | jq '{
  scc:.metadata.annotations["openshift.io/scc"],
  podSecurity:.spec.securityContext,
  weights:[.spec.containers[].volumeMounts[] | select(.mountPath=="/weights")]}'
oc get csidriver -o custom-columns='NAME:.metadata.name,POLICY:.spec.fsGroupPolicy'
```

If the group is present but the directory remains unwritable, check CSI group handling, actual mount mode, filesystem ACLs and SELinux denials. The default `ReadWriteOnceWithFSType` kubelet policy can skip ownership changes for an RWX volume. A driver can also manage the group itself. Avoid changing the cluster-wide CSI policy, granting broader SCCs or deleting the claim as a first response. See [OpenShift project group allocation](https://docs.redhat.com/en/documentation/openshift_container_platform/4.21/html/authentication_and_authorization/managing-pod-security-policies) and [CSI fsGroup behavior](https://kubernetes-csi.github.io/docs/support-fsgroup.html).

If the failed staging pod is still present and the service does not exist, the step 8.2 command replaces the failed staging pod and uses the same PVC. This was the successful recovery in the lab.

### GPU health

An earlier lab test enabled the metrics exporter. Exporter logs explicitly recorded `GPU_ECC_UNCORRECT_UMC` over threshold zero. Capacity remained 1 while allocatable dropped to 0 and `metricsexporter.amd.com.gpu.0.state` became `unhealthy`.

| Observation | Interpretation |
|---|---|
| `power/control=auto`, `runtime_status=suspended`, PCI D3hot | Both CE and UE rose by exactly 1,048,560 per read, even when read once per second |
| The exporter sampled roughly every 30 seconds | Kernel messages followed the polling interval |
| Temporary `power/control=on`, active D0 | Ten consecutive reads stayed at 29,359,680 for both CE and UE |
| No retired, pending or unreservable pages reported | Useful supporting evidence, with limited coverage |
| GECC enabled after the second boot | VRAM fell from 32 GiB to about 30 GiB. The same suspended counter increments continued |
| Exporter disabled, automatic suspension restored | GPU allocatable returned to 1. HIP, VRAM and chat tests passed |

The regular increments strongly suggest a power-state-dependent counter reporting problem. No specific upstream fix or hardware clearance is established by this test. Repeated reads of `ras/umc_err_count` while suspended can themselves produce the symptom. Avoid polling that path during routine checks. The host log and passive power state are better first checks.

Use the PCI address from step 3. Replace the example address if it differs.

```bash
GPU_BDF='0000:43:00.0'
oc debug "node/$GPU_NODE" -- chroot /host bash -c '
  GPU=/sys/bus/pci/devices/"$1"
  cat "$GPU/power/control" "$GPU/power/runtime_status" "$GPU/power_state"
  cat /sys/module/amdgpu/parameters/ras_enable
  numfmt --to=iec-i --suffix=B "$(cat "$GPU/mem_info_vram_total")"
  journalctl -k -b --no-pager | grep -Ei "GECC|GPU reset|GPU fault|uncorrectable hardware errors" | tail -20
' bash "$GPU_BDF"
```

If errors grow while active, pages retire, the device resets or calculations fail, stop using that GPU and investigate with the hardware and OS vendors. Do not clear health indicators merely to force scheduling. With the exporter off the AMD exporter metrics and its health reporting are unavailable. Retain kernel monitoring and periodic active-state validation. Reassess this workaround when a driver or exporter update addresses the symptom.

The final DeviceConfig in step 5 already disables the exporter. A stale health label can persist after the exporter is gone. Confirm device health and recovered allocatable capacity before removing stale metadata. Removing a label cannot repair hardware.

### Tokenizer warning

**Keep the validated tokenizer settings.** On 13 December 2026, a new project and PVC were created with the bundled launcher. The model passed all five shard checks, reached Ready and returned the expected answer to the Paris question. The staging pod still logged a Transformers 5.16.1 warning suggesting `fix_mistral_regex=True`.

The staging pod renders the chat template with `tokenize=False`. The vLLM predictor loads its tokenizer separately with `--tokenizer-mode hf`. Setting the flag in the staging process alone would leave the server unchanged.

The lab compared raw token IDs against the [official NeMo Tekken tokenizer](https://huggingface.co/mistralai/Mistral-Nemo-Instruct-2407) from the [same model revision](https://huggingface.co/mistralai/Mistral-Nemo-Instruct-2407/blob/04d8a90549d23fc6bd7f642064003592df51e9b3/tekken.json). The reference file passed SHA-256 verification. The test used no added special tokens.

| Source | Raw prompts matching Tekken | Mismatches |
|---|---:|---:|
| Running vLLM predictor, `/tokenize` | 19 of 19 | 0 |
| Local Transformers with flag off | 19 of 19 | 0 |
| Local Transformers with flag on | 19 of 19 | 0 |

The flag changed zero final token ID sequences. The original diagnostic used the word `INCONCLUSIVE` because the two settings could not be distinguished on this sample. The live comparison passed. These results cover the tested inputs. They do not establish equivalence for all text or full chat formatting.

**Optional check after model or runtime changes.** From the extracted bundle, run the following command with the ready predictor and the cluster variable from step 1. It requires permission to execute in the pod. The script uses the existing model files and downloads only the approximately 14.8 MB reference tokenizer into a temporary directory on the pod’s memory-backed volume. It does not write to the PVC or restart the service.

```bash
bash tests/mistral-nemo-tokenizer-check.sh
```

The updated diagnostic separates the live comparison from the effect of the flag. It also inspects the local regular expressions and compares the intermediate text splits. The lab confirmed that the PVC and both flag settings used the same regex text as pinned Tekken. The flag changed no pre-tokenizer splits across the 19 prompts. Different regex strings can still yield the same final token IDs. If live token IDs diverge from Tekken, test representative failing prompts and validate any correction in the serving process before rollout. A missing reference, unavailable predictor or failed API request gives no verdict. There is no need to rerun staging solely for this warning.

## Operations

### Context and performance

#### Baseline on 13 December 2026

The lab tested the 24,576-token configuration on one R9700 in `ocp115.localdomain`. The first two rows show the current default. The last two preserve the 4,096-token measurements for comparison.

| Context limit | Input tokens | Output tokens | Time to first text | Decode | Overall | Elapsed |
|---:|---:|---:|---:|---:|---:|---:|
| **24,576** | 45 | 128 | 62.4 ms | 22.96 tok/s | 22.88 tok/s | 5.59 s |
| **24,576** | 24,002 | 128 | 13,508.4 ms | 19.70 tok/s | 6.41 tok/s | 19.96 s |
| 4,096 | 44 | 128 | 62.4 ms | 20.62 tok/s | 20.58 tok/s | 6.22 s |
| 4,096 | 3,583 | 128 | 1,115.5 ms | 20.36 tok/s | 17.41 tok/s | 7.35 s |

Each row shows medians from three in-pod streaming requests after warm-up. Decode measures generation after the first text arrives. Overall throughput includes prompt processing. The 24K long test used 24,130 total tokens at the median, leaving 446 within the request limit. The long prompts differed in length between tests, so the timings do not isolate the effect of changing the limit.

The R9700 on `ocp115.localdomain` reported 29.859 GiB total, 27.631 GiB used before the 24K benchmark and **27.744 GiB at sampled peak**, leaving 2.115 GiB free. The earlier benchmark reached the same sampled peak. vLLM reported 22.84 GiB for model loading and 4.13 GiB for KV cache. Both startup logs and the block count (1,692 × 16) indicated **27,072 tokens** of cache capacity. The device-wide usage already includes this cache.

| Total context | BF16 cache payload | Headroom versus 27,072 | Use |
|---:|---:|---:|---|
| 4,096 | 0.625 GiB | 22,976 tokens | Smaller measured configuration |
| 16,384 | 2.500 GiB | 10,688 tokens | Smaller alternative |
| 23,552 | 3.594 GiB | 3,520 tokens | Benchmark planning estimate with a 10% margin, rounded down |
| **24,576** | **3.750 GiB** | **2,496 tokens** | **Validated default**, 9.2% cache headroom |
| 32,768 | 5.000 GiB | Short by 5,696 tokens | Exceeds the measured cache |

The 2,496 spare cache tokens are outside the request budget. The benchmark's 10% margin is a planning aid. The launcher accepts integer limits from 2,048 through 27,072, but vLLM profiles memory at each start and capacity can change. The validated configuration uses BF16, one sequence, 0.92 GPU memory utilization and chunked prefill of 1,024 tokens.

#### Optional long-context benchmark

Run this optional performance check during a quiet interval after the 24K predictor is Ready.

```bash
python3 mistral-nemo-bench.py --inspect --server "$R9700_SERVER"
python3 mistral-nemo-bench.py --long-prompt 24000 --tokens 128 --repeats 3 --server "$R9700_SERVER"
```

Confirm the LONG result actually reports around 24,000 input tokens. The default benchmark caps its synthetic long prompt at 8,192 unless overridden. Synthetic padding tests request length and speed. Check representative documents separately for retrieval quality.

### Optional power monitoring during inference

Use this after [step 9](#9-verify-inference) to see how the R9700’s power changes with Mistral loaded, during prompt processing and while generating tokens. Skip this section for normal deployment. The monitor uses one temporary node debug pod and requires permission to run `oc debug node`. It reads the host’s GPU sensors without changing power policy, enabling the metrics exporter, reading ECC counters or reserving another GPU. The predictor stays online.

**Terminal 1 — Monitor the R9700.** From the extracted directory, use the API URL from step 1. The examples below use the lab cluster.

```bash
export R9700_SERVER='https://api.ocp4.localdomain:6443'
bash tests/r9700-power.sh | tee r9700-power.log
```

The monitor locates the single Ready Mistral predictor requesting one AMD GPU, then selects the device with PCI ID `1002:7551` bound to `amdgpu` on its node. Check the printed node and PCI address against [step 3](#3-check-the-host-driver). In the lab these were `ocp115.localdomain` and `0000:43:00.0`. It does not assume a DRM card number. Restart the monitor if the predictor moves.

Samples appear about once per second. Press **Ctrl+C** to stop. For a single reading use `bash tests/r9700-power.sh --samples 1`. If several cards match, specify the address assigned to the predictor. The following example records 60 samples from the lab card.

```bash
bash tests/r9700-power.sh --bdf 0000:43:00.0 --samples 60
```

| Column | Meaning |
|---|---|
| `UTC` and `STATE` | Sample time and PCI runtime state. The script skips GPU sensor reads while suspended or transitioning. |
| `SOURCE` and `POWER_W` | The driver’s `power1_average` reading, falling back to `power1_input` for instantaneous power. The script divides microwatts by 1,000,000. |
| `CAP_W` | Configured power limit in watts. Compare this with the measured power in `POWER_W`. |
| `GPU_PCT` and `TEMP_C` | GPU activity percentage and the driver’s `temp1_input` temperature in °C. |

`N/A` indicates an unavailable reading. Exclude it from averages. These are GPU sensor readings for the device, shared by any clients using it. Use the BMC for whole-server measurements. One-second sampling can miss short peaks.

**Terminal 2 — Generate inference load.** Leave the model loaded with no requests for about 30 seconds to collect a baseline. In another terminal, use the same extracted directory and cluster. Run the inspection first and check that the active limit is at least 24,576 tokens.

```bash
export R9700_SERVER='https://api.ocp4.localdomain:6443'
python3 mistral-nemo-bench.py --inspect
```

During a quiet period, run the following workload. It uses the predictor’s single sequence slot and can delay interactive chats. For a smaller context, reduce `--long-prompt` to leave space for the response and tokenizer overhead.

```bash
date -u
python3 mistral-nemo-bench.py --long-prompt 24000 --tokens 512 --repeats 3
date -u
```

Watch the warm-ups, short prompts and long prompts in order. Allow another 30 seconds at idle before stopping the monitor. For a quick interactive test, send a long prompt through Open WebUI instead of running the benchmark.

| Phase | How to interpret the readings |
|---|---|
| Model loaded, no requests | Use the readings before and after the benchmark as the idle baseline for serving. |
| Prefill | Compare the start of each long request with the benchmark’s time to first text. This interval includes processing the prompt. |
| Decode | Observe sustained power as Mistral streams its response. Compare it with the reported decode tokens per second. |
| Predictor stopped, GPU suspended | For this separate baseline use the [whole-server idle test](#why-automatic-power-management-stayed-enabled) in a maintenance window. Stop the live monitor first. |

The earlier 22.5 W measurement was the difference in **whole-server idle power** between the awake and automatic power policies. It does not establish the R9700’s consumption during inference.

**Alternative — AMD SMI.** For GPU and memory clocks, utilization and VRAM usage, stop the first monitor and use this command in terminal 1. Replace the node and PCI address with the values for the running predictor. This method can pull the ROCm development image if it is absent. On the compact cluster, prefer the host monitor during a busy period and review [image pull precautions](#71-prepare-for-large-image-pulls) before using an uncached image.

```bash
GPU_NODE='ocp115.localdomain'
GPU_BDF='0000:43:00.0'
oc debug "node/$GPU_NODE" \
  --image=docker.io/rocm/dev-ubuntu-24.04:7.14.1-full \
  -- /opt/rocm/bin/amd-smi monitor \
    --gpu "$GPU_BDF" --power-usage --temperature \
    --gfx --mem --vram-usage --watch 1
```

Press **Ctrl+C** to finish. The explicit metric list omits ECC polling because of the [suspended-counter issue](#gpu-health). If either monitor reports missing readings, check the device address and power state before interpreting the data.

### Rebuild Mistral and Open WebUI using the existing weights

Use this procedure to repeat the application installation in the existing project. It preserves `mistral-nemo-weights`, the **40 GiB CephFS claim** with **22.813 GiB** of verified shards, and keeps the on-disk `.verified` marker. The launcher removes a matching completed staging pod left by an earlier installation. It leaves the namespace, GPU configuration, operators and snapshots alone. A rebuild interrupts inference and WebUI access. Use a maintenance window and avoid concurrent edits.

| Goal | Command | WebUI accounts, chats, files and credentials |
|---|---|---|
| Free the GPU temporarily | `stop` | Kept. WebUI stays online. |
| Recreate both applications with existing user data | `cleanup` | Kept. The original login still works after redeployment. |
| Test a first login with an empty WebUI database | `cleanup --reset-webui` | **Deleted.** Redeployment generates new credentials. |

**1. Preview the fresh installation test.** Use the updated launcher from the ZIP. Check the cluster URL and record the model PVC UID and volume for comparison. The examples use the lab values. Change the server and WebUI class if needed.

```bash
export R9700_SERVER='https://api.ocp4.localdomain:6443'
export NS='mistral-nemo-instruct-2407'
export WEBUI_SC='ocs-storagecluster-ceph-rbd'
oc whoami --show-server
oc -n "$NS" get pvc -o custom-columns='NAME:.metadata.name,UID:.metadata.uid,PV:.spec.volumeName,STATE:.status.phase'
python3 mistral-nemo.py cleanup --reset-webui --dry-run --server "$R9700_SERVER"
```

The preview performs read-only API checks. Confirm `KEEP` for `mistral-nemo-weights` and the project. The deletion plan includes the Mistral InferenceService, the WebUI Route, Deployment, service account and both Services (`open-webui` and `mistral-api`) when present. Cleanup targets only the named, launcher-labeled resources. KServe and Kubernetes remove their dependent workloads.

**2. Remove the applications.** The following command also deletes `open-webui-data`, `open-webui-secrets` and `mistral-api-key`. **Treat this as permanent loss of WebUI accounts, conversations, uploads, settings and credentials.** No backup is created. If you need this data, omit `--reset-webui` from both the preview and the actual cleanup.

```bash
python3 mistral-nemo.py cleanup --reset-webui --server "$R9700_SERVER"
```

Wait for `Cleanup complete`. When a predictor is Ready, the launcher checks the marker, index and five nonempty shards through that pod before deletion. It checks the model PVC UID and volume again after cleanup. If interrupted, inspect the remaining objects and rerun the preview with the same flags. Resolve any ownership, mount or storage errors before retrying. Never delete the project to clear an error.

**3. Redeploy from the retained PVC.** Confirm the claim is still `Bound` and has the original UID and volume. Normal deployment reuses the bound claim. Optionally append `--reuse-weights` to refuse any model download if storage is missing.

```bash
oc -n "$NS" get pvc mistral-nemo-weights \
  -o custom-columns='NAME:.metadata.name,UID:.metadata.uid,PV:.spec.volumeName,STATE:.status.phase'
python3 mistral-nemo.py deploy --open-webui \
  --server "$R9700_SERVER" --webui-storage-class "$WEBUI_SC"
```

The predictor checks the retained files on its read-only mount. No completed staging record is required. If checks fail, use [step 8.4](#84-verify-or-repair-the-model-files). Keep the RDNA image cached as in [step 7.3](#73-cache-the-rdna-vllm-image). The Python bootstrap and WebUI image may still need network access.

**4. Verify the rebuild.** Confirm both claims are `Bound`. After a reset the WebUI PVC should have a new UID. The model PVC should have the original UID. Run the conversation and tool tests.

```bash
oc -n "$NS" get pvc -o custom-columns='NAME:.metadata.name,UID:.metadata.uid,PV:.spec.volumeName,STATE:.status.phase'
python3 mistral-nemo.py test-roles --server "$R9700_SERVER"
python3 mistral-nemo.py test-tools --server "$R9700_SERVER"
```

Expect six accepted histories, a structured call for Paris and the simulated result `LYNX817`. Follow [step 10](#10-verify-the-dedicated-open-webui) for the Route and login. After `--reset-webui`, retrieve the **new** password for `admin@mistral.example.com` and verify that chat history starts empty. When retaining WebUI data, use your existing password.

### Stop and restart without downloading weights again

A new `serve` defaults to 24,576 tokens. If you chose another limit, pass the same `--context` value when restarting.

To free the GPU, remove the labeled Mistral InferenceService and retain the claim and its `.verified` marker. If deployed, WebUI stays online with its Route, accounts, chats, Secrets and data PVC. Model requests fail until you resume serving.

```bash
python3 mistral-nemo.py stop --server "$R9700_SERVER"
oc get pods -n "$NS"
```

Before resuming, confirm that the previous predictor has terminated and that the RDNA image is cached. No staging or full checksum pass is needed for an ordinary restart.

Choose the resume command matching your installation. **With the dedicated UI**, keep `--open-webui` so the predictor reuses the existing API key and the launcher checks the connection. The launcher reuses the WebUI claim and its storage class.

```bash
python3 mistral-nemo.py serve --open-webui --server "$R9700_SERVER"
```

**For a model-only installation**, use the following command.

```bash
python3 mistral-nemo.py serve --server "$R9700_SERVER"
```

### Add more R9700s

Keep the shared NFD instance, DeviceConfig and hardware profile. Add one host at a time. Repeat the host checks and validate AMD allocation on the new node. Cache the exact image on each eligible host before relying on `Never`. A warm-up pod requesting one AMD GPU might land on any free AMD card. Verify placement and, if necessary, constrain only the temporary warm-up pod to the intended host. The service still requests one GPU. Additional devices allow more independent workloads.

### GECC maintenance

This step changes the host configuration and is independent of disabling the exporter. Skip it if the desired setting is already active. The lab started with `ras_enable=-1`. The kernel command line later contained `amdgpu.ras_enable=1`. The pre-existing `amd_pstate=active` and `iommu=pt` arguments were left intact. The sample MachineConfig name is new. Check for a pre-existing equivalent before creating it.

```bash
oc get mc -o json | jq -r '.items[] |
  select(.metadata.name | startswith("rendered-") | not) |
  select(any(.spec.kernelArguments[]?; startswith("amdgpu."))) |
  [.metadata.name, (.spec.kernelArguments|join(" "))] | @tsv'
oc get mcp
oc get co etcd kube-apiserver machine-config
```

On this compact cluster the master pool covers all three nodes. Apply only during maintenance, with a healthy control plane and a current backup. For a different topology, change the role label in a reviewed copy to the pool that contains the GPU host and monitor that pool. Let the Machine Config Operator handle the rollout. Never restart multiple control-plane machines together.

```bash
oc apply --dry-run=server -f platform/optional-master-gecc.yaml
oc apply -f platform/optional-master-gecc.yaml
oc get mcp master -w
```

Watch the new configuration roll out. Wait for all 3 machines updated and ready with no degradation. Check `/proc/cmdline` and the host checks in step 3. The first boot reported that GECC would be enabled on the next boot. Only when a second boot is necessary, use the site-approved single-node maintenance procedure on the GPU host, after the pool has fully recovered. On the next boot the kernel reported GECC currently enabled even though `ras/features` still showed `0x0`. Check the kernel messages and usable memory together. Removing only the sample MachineConfig reverses its kernel argument and triggers another rollout. Verify GECC state after reboot.

Return to [step 4](#4-install-the-gpu-operators) once the cluster is healthy.

### Why automatic power management stayed enabled

For a running model, use [optional power monitoring during inference](#optional-power-monitoring-during-inference). The BMC measured **whole-server** idle power over three windows of 20 samples each after settling. Auto was 200 W, awake 222.5 W and auto again 200 W. The observed cost of keeping the card awake was roughly 22.5 W, about 197 kWh/year per continuously idle host or 591 kWh/year for three identical hosts. The readings moved in 25 W steps. This estimate is specific to that test and does not predict serving power.

The optional `tests/r9700-idle.sh` is hardcoded to the lab node and PCI address. With all GPU workloads stopped, confirm both and the BMC owner, then use `bash tests/r9700-idle.sh --bmc BMC_ADDRESS USERNAME` with local `ipmitool`. It prompts for the password and temporarily changes the PCI runtime policy. Verify `auto` after the test. No permanent keep-awake rule was used.

## Validated configuration

The lab used a three-node compact bare metal cluster. Each node also had an NVIDIA A40. The R9700 was on `ocp115.localdomain` with an AMD EPYC 9554, PCI ID `1002:7551` and 64 compute units. The other two nodes retained their NVIDIA allocations. The AMD-only path does not require NVIDIA software.

The table records observed versions. The OLM channels can move, the AMD image is referenced by tag, and the Python bootstrap resolves the 3.14 series. Capture the actual versions and image IDs on each installation.

| Component | Observed version or value | Role in this lab |
|---|---|---|
| OpenShift | 4.22.22 at initial inventory, RHCOS 9.8 | Kernel later changed. Recheck the current z-stream |
| Host kernel | `5.14.0-687.65.1.el9_8.x86_64` initially, then `5.14.0-687.69.1.el9_8.x86_64` | In-tree `amdgpu` and KFD |
| Node Feature Discovery | `nfd.4.22.0-202611210521`, `openshift-nfd` | Shared discovery, one `nfd-instance` |
| Kernel Module Management | `kernel-module-management.v2.8.0`, `openshift-kmm` | Installed for AMD operator integration, stable, automatic |
| AMD GPU Operator | `amd-gpu-operator.v1.5.2`, `openshift-amd-gpu` | Certified catalog, device plugin and labeller |
| NVIDIA GPU Operator | `gpu-operator-certified.v26.3.3`, `nvidia-gpu-operator` | Existing A40s only |
| cert-manager Operator | `cert-manager-operator.v1.21.0` | Certificate services for KServe |
| Red Hat OpenShift AI | `rhods-operator.3.5.6`, `redhat-ods-operator` | Dashboard and KServe |
| Red Hat Connectivity Link | `rhcl-operator.v1.4.3`, `openshift-operators` | Present for other use cases. No llm-d gateway in this recipe |
| ROCm development image | `docker.io/rocm/dev-ubuntu-24.04:7.14.1-full` | Diagnostics, HIP and VRAM tests |
| AMD RDNA image | `docker.io/rocm/vllm:rocm7.14.1_rdna_ubuntu24.04_py3.14_pytorch_2.11_vllm_0.23.0` | Working custom predictor |
| Actual Python stack | uv 0.12.8, CPython 3.14.7, Transformers 5.16.1 | Observed in the tested RDNA image environment |
| Actual inference stack | torch 2.11.0+rocm7.14.1, HIP 7.14.60850, vLLM `0.23.1.dev1+g9ddef7117.d20260901` | Runtime log differs from the image tag |
| Open WebUI | `ghcr.io/open-webui/open-webui:v0.14.0` | Dedicated authenticated UI with its own 10 GiB RWO data claim |
| Mistral chat | BF16, 24,576 tokens, one sequence, Mistral tool parser | Six live history checks and both stages of the simulated tool exchange passed |

### Runtime details

The OpenShift AI hardware profile and the GPU device plugin both worked. The runtime image determined whether PyTorch could launch kernels on the Radeon architecture.

| Runtime | Observed behavior |
|---|---|
| Red Hat standard ROCm, Python 3.12.9, vLLM 0.24.0+rhaiv.16 | Detected the GPU. Torch 2.11.0 with HIP 7.14.60850 listed only `gfx90a`, `gfx942` and `gfx950`. The GPU operation failed with `hipErrorInvalidImage` |
| Red Hat Fast-1, Python 3.12.14, vLLM 0.26.0+rhaiv.7 | Same compiled targets and kernel failure |
| Red Hat Fast-2 | Uncached with `Never`, so compatibility remains untested |
| AMD RDNA image | `gfx1201` present, matrix tests passed, Mistral NeMo 12B served through vLLM |

The OpenShift AI ROCm config annotation reported `0.11.0+rhai5`. Actual process logs gave different values. Record runtime output and immutable image IDs for each installation. The two tested Red Hat builds lack the required targets. A host driver swap cannot add missing kernels to those PyTorch builds.

### Non-root Python workaround

In the cached image, `/opt/python/bin/python` resolved into `/root/.local/share/uv/python/`. The project UID could read the third-party packages but could not traverse that private directory. The system Python 3.12.3 had no torch. Running as root was unnecessary.

The included scripts reproduce the following sequence inside the container.

1. Mount a memory-backed writable `/demo`, set HOME and Python, Triton and vLLM cache paths there. Mount memory-backed `/dev/shm`.
2. If the packaged interpreter is inaccessible, use uv to create `/demo/venv` with a matching CPython 3.14 ABI. The observed 3.14.7 download was 34.3 MiB. The scripts select the 3.14 series, so the patch version can change.
3. Place a `.pth` file in the new environment that calls `site.addsitedir('/opt/python/lib/python3.14/site-packages')`. This reuses the RDNA image packages across worker processes. Do not install a generic PyTorch wheel over them.
4. Verify `torch.version.hip`, the GPU model and `gfx1201`, then run a real matrix computation. The working flags included `VLLM_ROCM_USE_AITER=0`, `--enforce-eager` and `--attention-backend TRITON_ATTN`.

### Verified model files

During the original installation, the staging pod checked the following hashes against the Hub metadata for revision `04d8a90549d23fc6bd7f642064003592df51e9b3`. The total represents file size on disk. Runtime VRAM also includes the KV cache and execution buffers.

| Shard | SHA-256 observed on 12 December 2026 |
|---|---|
| 1 of 5 | `37597b50c825674e56ff1b058f0d148b57dcbc1c39727b641a87ffbf247886ec` |
| 2 of 5 | `cec7e36f1451270477569401d5c06af9df8f12da341ff446322796979a30d88b` |
| 3 of 5 | `fd68cdd7584ed9bdb5d891cd72fe05abbb50b6ad2860d147786d27a15f764aaa` |
| 4 of 5 | `02a05716064ca298c767b7accf9aed9153f9e090eff4605b871de005ce7ce3a9` |
| 5 of 5 | `f41f0dd6989345ad1f29d6ab341cbf965bec0954bd90884913ff4cb1b8cc8402` |

## References

- [Linux amdgpu temperature and power sensors](https://docs.kernel.org/gpu/amdgpu/thermal.html) and [AMD SMI monitor options for ROCm 7.14.1](https://rocm.docs.amd.com/projects/amdsmi/en/docs-7.14.1/how-to/amdsmi-cli-tool.html#amd-smi-monitor)

- [DDGS backend selection](https://docs.openwebui.com/features/chat-conversations/web-search/providers/ddgs/) and [Web Search in new chats](https://docs.openwebui.com/features/web-search/)
- [Open WebUI v0.14.0](https://github.com/open-webui/open-webui/releases/tag/v0.14.0) and [native tool settings](https://docs.openwebui.com/features/extensibility/plugin/tools/)
- [vLLM 0.23 Mistral parser](https://docs.vllm.ai/en/v0.23.0/api/vllm/tool_parsers/mistral_tool_parser/) and [pinned NeMo chat template](https://huggingface.co/mistralai/Mistral-Nemo-Instruct-2407/blob/04d8a90549d23fc6bd7f642064003592df51e9b3/tokenizer_config.json)
- [Open WebUI administrator provisioning and environment variables](https://docs.openwebui.com/reference/env-configuration/) and [authentication guidance](https://docs.openwebui.com/getting-started/advanced-topics/hardening/)
- [Open WebUI connection to vLLM](https://docs.openwebui.com/getting-started/quick-start/connect-a-provider/starting-with-vllm/)
- [Kubernetes Services](https://kubernetes.io/docs/concepts/services-networking/service/), [network policies](https://kubernetes.io/docs/concepts/services-networking/network-policies/) and [Secrets](https://kubernetes.io/docs/concepts/configuration/secret/)

- [Red Hat OpenShift AI 3.5 installation and component prerequisites](https://docs.redhat.com/en/documentation/red_hat_openshift_ai_self-managed/3.5/html-single/installing_and_uninstalling_openshift_ai_self-managed/index)
- [AMD GPU Operator on OpenShift with OLM](https://instinct.docs.amd.com/projects/gpu-operator/en/latest/installation/openshift-olm.html)
- [AMD GPU Operator release notes](https://instinct.docs.amd.com/projects/gpu-operator/en/latest/releasenotes.html)
- [ROCm vLLM inference images](https://rocm.docs.amd.com/projects/ai-ecosystem/en/latest/inference/vllm.html)
- [vLLM 0.23 engine arguments](https://docs.vllm.ai/en/v0.23.0/configuration/engine_args/)
- [Mistral NeMo model card](https://huggingface.co/mistralai/Mistral-Nemo-Instruct-2407) and [pinned repository](https://huggingface.co/mistralai/Mistral-Nemo-Instruct-2407/tree/04d8a90549d23fc6bd7f642064003592df51e9b3)
- [OpenShift Data Foundation 4.22 on bare metal](https://docs.redhat.com/en/documentation/red_hat_openshift_data_foundation/4.22/html/deploying_openshift_data_foundation_using_bare_metal_infrastructure/deploy-using-local-storage-devices-bm)
