# Deploy Mistral NeMo Instruct 12B on a Radeon AI PRO R9700

**OpenShift AI 3.5.6 · Bare metal · KServe Standard · Model validated 12–13 December 2026**

Start with a newly installed, healthy OpenShift cluster and one physically installed R9700. This guide covers storage, GPU discovery, OpenShift AI, a non-root ROCm runtime, and the first chat request. It assumes no GPU operators, AI components, projects, model files or preloaded ROCm images.

The lab served [Mistral NeMo Instruct 2407](https://huggingface.co/mistralai/Mistral-Nemo-Instruct-2407) in BF16 on one card. It verified five weight shards totaling **22.813 GiB**, reached KServe Ready and returned a completion from `mistral-nemo-instruct-2407`. The deployment used a custom AMD image and a cluster-local API. The fresh-install steps reconstruct that environment from the recorded settings and vendor installation procedures. A complete rebuild on a second empty cluster has not been tested.

**The default context is 24,576 tokens (24K)** for one sequence, including input and output. The lab verified the limit on a running service and completed three requests with about 24,000 input tokens and 128 generated tokens each. If your service already reports `max_model_len = 24576`, skip the resize procedure.

**Optional Open WebUI.** At step 8, use `python3 mistral-nemo.py deploy --open-webui` to create the model and its own authenticated WebUI in the same new project. Plain `deploy` remains model-only. New UI deployments use Open WebUI v0.14.0 and the vLLM Mistral tool parser. Existing installations can [enable tools](#104-enable-and-test-native-tool-calling) and [upgrade WebUI](#105-upgrade-an-existing-webui-to-v0140) independently. The lab confirmed the upgrade and tool smoke tests. The [revised role handling](#106-troubleshoot-the-http-400-about-alternating-roles) has been tested locally and needs a live browser check.

## Installation sequence

Follow the numbered steps in order. Check each result before moving on. **Do not apply the entire `platform/` directory.** It contains an optional host configuration that can reboot every control-plane node.

| Step | Task | Continue when |
|---|---|---|
| [1](#1-prepare-the-cluster) | Prepare the cluster | API and machine pools are healthy, target host identified |
| [2](#2-provision-model-storage) | Provision model storage | A dynamic RWX filesystem can supply 40 GiB |
| [3](#3-check-the-host-driver) | Check the host driver | The R9700 is bound to `amdgpu` and KFD is available |
| [4](#4-install-the-gpu-operators) | Install NFD, KMM and AMD GPU Operator | All three operators have succeeded |
| [5](#5-register-the-r9700) | Apply the AMD DeviceConfig | The host advertises one allocatable AMD GPU |
| [6](#6-install-openshift-ai) | Install cert-manager, OpenShift AI, KServe and the hardware profile | Dashboard and KServe are ready |
| [7](#7-validate-rocm-and-cache-the-image) | Validate the GPU and cache the RDNA image | GPU tests pass and the runtime is present |
| [8](#8-deploy-mistral-nemo) | Deploy Mistral NeMo | Five shards verify and the predictor becomes ready |
| [9](#9-verify-inference) | Verify inference | A chat request returns text and a model ID |
| [10](#10-sign-in-to-the-dedicated-open-webui) | Optional · Sign in to the dedicated Open WebUI | The browser returns a Mistral response and saves the chat |

After installation, use [troubleshooting](#troubleshooting), [operations](#operations) and the [validated configuration](#validated-configuration) as needed.

## 1. Prepare the cluster

### Requirements

- A connected x86-64 OpenShift cluster with administrator access, available Red Hat and certified operator catalogs, and the subscriptions needed for OpenShift AI and your storage provider.
- One schedulable node with a 32 GiB Radeon AI PRO R9700. The predictor requests 4 CPUs and 32 GiB of host RAM, with limits of 8 CPUs and 48 GiB. Reserve additional capacity for the platform, storage and other workloads. The separate staging pod requests 1 CPU and 4 GiB and has limits of 3 CPUs and 12 GiB.
- DNS and trusted HTTPS from the cluster to operator and container registries, Docker Hub, Hugging Face and its download redirects, and the Python distribution hosts used by `uv`. Its fallback uses PyPI. New pods can need network access for Python even after the model is on disk.
- For `--open-webui` only, provide a working OpenShift ingress controller, an application DNS wildcard, access to `ghcr.io` and 10 GiB of additional RWO storage. Allow 500 millicores and 1 GiB of RAM for the WebUI request, with limits of 2 CPUs and 4 GiB. Pick a cluster whose application Routes are accessible only to the intended audience. The flag creates a browser-facing HTTPS Route.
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

The launcher creates a **40 GiB ReadWriteMany filesystem PVC** named `mistral-nemo-weights` in step 8. Prepare its storage class now. The lab used OpenShift Data Foundation (ODF) CephFS. If you already have a suitable dynamic filesystem, skip directly to the storage class check.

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

Updating the script leaves a running service unchanged. To bring an older service up to 24K using its existing weights, follow [Increase context on an existing service](#increase-context-on-an-existing-service).

Keep the Bash variables from steps 1 and 2. Check the expected cluster and storage class, then start one deployment. Allow the command to finish. The launcher creates the dedicated project, so leave that project name unused on the first run.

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
2. **Admission and storage.** It submits a server dry run of the InferenceService, then creates the 40 GiB RWX claim. The dry run checks admission. The real service is created after the weights pass verification.
3. **Download.** The CPU-only `mistral-nemo-stage` pod runs on a node advertising AMD capacity to use the cached image. It tests write access under `/weights`, prepares a Python 3.14 environment, verifies the chat template and downloads five sharded safetensors files. It skips the duplicate consolidated weights, avoiding about 24.5 GB of extra transfers.
4. **Integrity.** It checks the index, file sizes and SHA-256 hashes against the pinned revision, then records a marker on the PVC. Leave the completed staging pod in place. Its annotations identify the revision and PVC used by `serve`.
5. **Inference.** KServe mounts the model read-only. The predictor checks for an R9700 with `gfx1201` and verifies a BF16 matrix multiplication before launching vLLM. It requests one AMD GPU and has no hostname constraint. The launcher waits up to 25 minutes for Ready and sends a chat request.
6. **Optional WebUI.** With `--open-webui`, the launcher checks the additional storage class before staging and creates a stable model API key before serving. Once chat works, it starts WebUI with a separate data volume and administrator credentials. It verifies the presence of an admin account, login enforcement, closed registration and a working authenticated model request from the WebUI pod before creating the browser Service and HTTPS Route. This stage can pull the WebUI image independently of the model’s image policy.

### 8.3 Follow progress

In a second terminal, sign in to the same cluster and use the extracted directory. These checks can be repeated while the deployment runs.

```bash
NS=mistral-nemo-instruct-2407
oc get pod,pvc,inferenceservices.serving.kserve.io -n "$NS" -o wide
oc logs -f -n "$NS" mistral-nemo-stage -c download
```

`ContainerCreating` can appear before logs are available. Retry once the container starts. The last line of a successful staging run is

```text
PASS 5 verified shards, 22.813 GiB 04d8a90549d23fc6bd7f642064003592df51e9b3
```

**Check** for a Bound PVC, a Completed staging pod and creation of the actual InferenceService. A tokenizer warning appeared during the validated run. See [tokenizer warning](#tokenizer-warning) for the optional comparison. If deployment stalls, inspect the current resources before submitting anything again.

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

**Installation complete** when the Ready condition is true, the predictor requests one `amd.com/gpu` on the expected host, and the API returns a nonempty completion under the expected model name. Exact wording and token counts can vary. For a default deployment, confirm `active limit 24,576 total tokens` in the inspection output. If you set `--context`, check for that value instead. The [optional long-context benchmark](#optional-long-context-benchmark) exercises the 24K setting beyond the short chat test.

The client uses `oc exec` in the ready predictor and calls `http://127.0.0.1:8080/v1/chat/completions` with a pod-local API key. The user running `ask` needs permission to execute in the pod. Model-only deployments rotate the key whenever the predictor starts. With `--open-webui`, the predictor reads the persistent key from `mistral-api-key` and keeps the same local client interface. External model Routes and dashboard Playground integration remain outside this procedure.

---

## 10. Sign in to the dedicated Open WebUI

Skip this step for a model-only deployment. With `--open-webui`, the launcher builds an independent instance in `mistral-nemo-instruct-2407`. It preconfigures the model connection, creates the first administrator on an empty database and disables public signup. No manual API key entry or existing WebUI is required.

### 10.1 Check the resources and get the URL

Use the `$NS` value from step 1. Wait for `PASS` and an `Open WebUI: https://…` line from the launcher. To retrieve the URL again, run the following.

```bash
export NS='mistral-nemo-instruct-2407'
oc -n "$NS" get deployment/open-webui pvc/open-webui-data
oc -n "$NS" get svc/mistral-api svc/open-webui route/open-webui
oc -n "$NS" get route open-webui -o jsonpath='https://{.spec.host}{"\n"}'
```

Expect one available WebUI replica and a Bound data claim. Use the **HTTPS Route** in your browser. The browser talks to WebUI. Its backend uses the internal model address `http://mistral-api.mistral-nemo-instruct-2407.svc.cluster.local:8080/v1`.

| Object in the Mistral project | Purpose |
|---|---|
| `open-webui` Deployment and service account | One non-root CPU pod, one worker, `Recreate` strategy and no mounted service account token |
| `open-webui-data` PVC | 10 GiB RWO filesystem at `/app/backend/data` for SQLite accounts, settings, uploads and chat history |
| `mistral-api-key` Secret | Shared application credential for the predictor and WebUI backend. Resizing keeps this credential. |
| `open-webui-secrets` Secret | Independent signing key and initial administrator password |
| `mistral-api` Service | Internal TCP 8080 to the KServe predictor, selected by `serving.kserve.io/inferenceservice` |
| `open-webui` Service and Route | WebUI port 8080, edge TLS, HTTP redirect and 300-second router timeout |

The UI uses the explicit release tag `ghcr.io/open-webui/open-webui:v0.14.0` with `IfNotPresent`. The launcher checks the version reported by the application before creating the Route. The launcher uses OpenShift’s project UID and group, drops all capabilities and requests no GPU for WebUI.

### 10.2 Sign in and verify chat

1. Open the Route and use **Sign in**. The initial username is **`admin@mistral.example.com`**. This local account does not require a mailbox.
2. In a private terminal, retrieve the generated initial password. Keep it out of logs, pasted diagnostics and screenshots.

```bash
oc -n "$NS" get secret open-webui-secrets \
  -o jsonpath='{.data.WEBUI_ADMIN_PASSWORD}' | base64 --decode
printf '\n'
```

3. Sign in and change the password in the account settings. The Secret supplies only the first password. Changing it later does not reset an existing database account. Keep the signing key stable and restrict read access to both Secrets and backups.
4. Start a new text chat, select `mistral-nemo-instruct-2407` and ask “What is the capital of France? Reply with the city only.” Expect “Paris” or a similar answer. Reload the page and verify that the chat remains available.
5. For a plain-chat baseline, set **Function Calling** to **Legacy** in the model’s advanced parameters and start a new chat. See step 10.4 to test Native mode. The 24,576-token budget includes the system prompt, history, retrieved content and response. Concurrent requests share one sequence slot.

**Access boundary.** Anyone who can reach the application Route can reach its sign-in page. Restrict ingress to the intended audience. The router terminates TLS and the internal connections use HTTP. Review namespace network policies for router access to WebUI, DNS and WebUI-to-predictor traffic on port 8080. A ClusterIP alone does not restrict clients. The [vLLM API key](https://docs.vllm.ai/en/latest/usage/security/) protects only certain endpoints. Keep the model internal.

### 10.3 Recover an interrupted UI installation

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
| Route admission pending | Inspect `oc -n "$NS" describe route open-webui` and the ingress controller. |
| Model works through `ask` but the browser cannot find it | Check **Admin Panel → Settings → Connections** against the internal address in step 10.1. Saved configuration can override environment defaults. |

After correcting the cause, retry just the UI step. This checks the existing predictor, reuses matching resources, creates missing ones, and repeats the connection checks. It never stages weights, restarts Mistral or replaces unrelated objects.

```bash
python3 mistral-nemo.py webui --server "$R9700_SERVER"
```

If the first attempt stopped before creating the UI claim and you selected a different RWO class, also supply `--webui-storage-class "$WEBUI_SC"`. Once created, the launcher uses the claim’s class.

The `webui` command requires a predictor started with `--open-webui`. To enable the UI after a model-only deployment, use [stop and restart](#stop-and-restart-without-downloading-weights-again) with `serve --open-webui` during a maintenance window. This briefly interrupts the model and retains its verified weights.

### 10.4 Enable and test native tool calling

The error `"auto" tool choice requires --enable-auto-tool-choice and --tool-call-parser to be set` comes from the running vLLM process. Open WebUI can send native tool definitions even for a simple prompt. Changing the UI image alone leaves the predictor command unchanged.

**Immediate workaround with no restart.** In **Admin Panel → Settings → Models**, edit `mistral-nemo-instruct-2407`, open **Advanced Params** and set **Function Calling** to **Legacy**. Older builds may call the non-native mode **Default**. Save, clear any per-chat Native override, and start a new chat. Disable **Builtin Tools** and deselect attached tools for a plain text test if needed.

**Fresh deployment.** With `deploy --open-webui` or `serve --open-webui`, the launcher starts vLLM with `--enable-auto-tool-choice --tool-call-parser mistral`. Model-only deployments keep the previous plain-chat settings. For a new UI deployment, go directly to the test below.

**Existing deployment.** From the updated bundle, set the API target from step 1. Finish active requests before applying the change. The preview renders four short histories with the revised template from the mounted model and validates the KServe patch on the API server.

```bash
export NS='mistral-nemo-instruct-2407'
export R9700_SERVER='https://api.ocp4.localdomain:6443'
python3 mistral-nemo.py enable-tools --dry-run --server "$R9700_SERVER"
```

After the preview passes, apply the patch. It uses `Recreate`, interrupts Mistral once and keeps the current context, GPU settings, credentials and read-only model claim. It starts no download job. The new pod may still download its small Python interpreter during startup.

```bash
python3 mistral-nemo.py enable-tools --server "$R9700_SERVER"
```

**Test.** The apply command checks the replacement predictor, sends a text chat and runs the following diagnostic automatically. Use the same diagnostic independently after a fresh deployment or to retry a failed test.

```bash
python3 mistral-nemo.py test-tools --server "$R9700_SERVER"
```

Look for a structured `lookup_code` call for Paris and the simulated result `LYNX817`. The test makes two non-streaming requests and runs no external tool. Run `python3 mistral-nemo.py test-roles --server "$R9700_SERVER"` for the additional conversation checks in step 10.6. A failure after the predictor has restarted leaves the patch applied. If the API accepts the request but the model does not return the expected call, inspect the model output and template before adding real tools.

Once both checks pass, switch **Function Calling** to **Native**, save and open a new chat. Test a plain question and then one permitted, read-only tool. Confirm the tool result appears in the response. This browser test covers WebUI’s streaming behavior. Keep tool permissions narrow and disable unused built-in categories. Tool schemas count against the 24,576-token budget.

**Template compatibility.** The pinned NeMo tokenizer expects nine-character IDs in tool history. The launcher derives `/demo/nemo-tools.jinja` from the staged tokenizer configuration at startup. Both the call and its result use the last nine characters when replaying longer IDs, following the [vLLM Mistral guidance](https://docs.vllm.ai/en/v0.23.0/features/tool_calling/). It preserves `--tokenizer-mode hf`, leaves the original PVC untouched and rejects unexpected template layouts. Avoid IDs with identical nine-character suffixes in the same conversation.

**Rollback.** If the predictor fails to start, or you prefer the old chat mode, switch the UI to Legacy and run the following. This removes the extra flags and local template generation, restarts the predictor and retains its memory and storage settings. A future `serve --open-webui` enables native tools again.

```bash
python3 mistral-nemo.py disable-tools --server "$R9700_SERVER"
```

### 10.5 Upgrade an existing WebUI to v0.14.0

Already on v0.14.0? For failures in multi-turn chats, see [role handling](#106-troubleshoot-the-http-400-about-alternating-roles). For cleanup after validation, see [snapshot removal](#107-remove-a-webui-upgrade-snapshot).

Skip this section for a fresh install using the current launcher. The previous launcher used a fixed image digest. A notification in the browser cannot change the OpenShift Deployment. Check the image and **running application version** first.

```bash
export NS='mistral-nemo-instruct-2407'
export R9700_SERVER='https://api.ocp4.localdomain:6443'
oc -n "$NS" get deployment open-webui -o jsonpath='{.spec.template.spec.containers[0].image}{"\n"}'
oc -n "$NS" exec deployment/open-webui -c open-webui -- python3 -c \
  'import json,urllib.request; print(json.load(urllib.request.urlopen("http://127.0.0.1:8080/api/version"))["version"])'
oc get volumesnapshotclass -o custom-columns='NAME:.metadata.name,DRIVER:.driver'
```

The [v0.14.0 release](https://github.com/open-webui/open-webui/releases/tag/v0.14.0) changes the database schema. Schedule downtime for WebUI. Keep an independent backup of the WebUI data and protect the signing and API Secrets using your normal backup process. The launcher also takes a CSI snapshot of `open-webui-data`. A storage snapshot does not back up Secrets or protect against loss of the storage cluster.

```bash
python3 mistral-nemo.py upgrade-webui --dry-run --server "$R9700_SERVER"
```

The preview checks the original image, single-replica Deployment, `Recreate` strategy, UI claim and snapshot class. If the driver has several classes, append `--snapshot-class NAME` with the matching RBD snapshot class to both commands. If there is no compatible class, resolve snapshot support before upgrading. A successful preview cannot guarantee the actual snapshot, image pull or migration will succeed.

```bash
python3 mistral-nemo.py upgrade-webui --server "$R9700_SERVER"
```

The launcher stops the single SQLite writer, waits for its pod to leave, creates a snapshot, waits for `readyToUse` and changes just the WebUI image and replica count. Record the snapshot name printed by the command. It retains both PVCs, Secrets, the Route and the running Mistral predictor. It can pull the WebUI image. It never fetches model weights.

Verify `WebUI version 0.14.0`, then refresh your browser, sign in and check an existing chat and a new response. The post-upgrade check also needs Mistral Ready. If the image is already updated, `python3 mistral-nemo.py webui --server "$R9700_SERVER"` retries the UI checks.

**If the update stops**, inspect the Deployment, events and snapshot before acting.

```bash
oc -n "$NS" get deployment,pods -l app.kubernetes.io/component=open-webui
oc -n "$NS" get volumesnapshot
oc -n "$NS" get events --sort-by=.metadata.creationTimestamp | tail -25
```

If the snapshot fails before the image change, the launcher attempts to resume the old UI. If the new image has started, avoid an image-only downgrade against a migrated database. For recovery, stop WebUI, restore the recorded snapshot to a separate compatible RWO claim, and use that restored volume with the original image and signing key. Keep the migrated claim intact until recovery is verified.

### 10.6 Troubleshoot the HTTP 400 about alternating roles

The lab verified that Open WebUI reached 0.14.0, the predictor retained 24,576 tokens, the template handled a long tool ID, and a simulated tool call returned `LYNX817`. The browser later received `After the optional system message, conversation roles must alternate user/assistant/user/assistant/...`. This exception originates in the [pinned NeMo template](https://huggingface.co/mistralai/Mistral-Nemo-Instruct-2407/blob/04d8a90549d23fc6bd7f642064003592df51e9b3/tokenizer_config.json). The log does not identify the offending sequence. Snapshot deletion has no effect on prompt rendering.

**First isolate the history.** Keep the failing chat for comparison. Start a new text-only chat with no attachments, extra tools or custom instructions. Ask “What is the capital of France?” and then “What country is that in?” If only the old thread fails, continue in a fresh thread while testing. If the error appears after a tool call, retry with one permitted tool and a follow-up. There is no need to clear the WebUI database.

**Existing installations with native tools enabled.** Use the revised launcher. Run the diagnostic separately before and after the change. A failure on the old template is expected. The command sends six short, synthetic, non-streaming requests directly to vLLM and prints labels and outcomes. It does not read WebUI chats, log prompts or execute tools. A nonzero exit means one or more checks failed.

```bash
export R9700_SERVER='https://api.ocp4.localdomain:6443'
python3 mistral-nemo.py test-roles --server "$R9700_SERVER"
```

| Synthetic history | Previous template, local rendering | Revised template, local rendering |
|---|---|---|
| Ordinary two-turn conversation | Accepted | Accepted |
| Consecutive user messages | Rejected | Accepted |
| Two system messages | Rejected | Accepted |
| Adjacent assistant text fragments | Rejected | Accepted |
| Assistant text with `tool_calls: []` followed by a user | Rejected | Accepted |
| New user after a tool result without a final assistant reply | Rejected | Accepted |

If the tests report role alternation, update the predictor during a quiet interval. Use the same `enable-tools` command as step 10.4. The revised launcher recognizes the older template even when both tool flags are already present. Preview first.

```bash
python3 mistral-nemo.py enable-tools --dry-run --server "$R9700_SERVER"
```

After a successful preview, apply the change and retest. Expect one predictor replacement. WebUI, its data, credentials and the model PVC stay in place. No weight download or WebUI upgrade is involved.

```bash
python3 mistral-nemo.py enable-tools --server "$R9700_SERVER"
python3 mistral-nemo.py test-roles --server "$R9700_SERVER"
```

The revised template joins adjacent text from the same speaker, treats empty call lists as plain replies and combines system text in order at the latest user instruction. It preserves the call/result boundaries and nine-character tool ID mapping. It requires a user turn first after system messages are collected. It rejects unsupported roles and nontext user content. It is generated in `/demo` and leaves the original tokenizer files unchanged.

Verify the same conversation in the browser, including a follow-up after a tool result. These synthetic tests measure request acceptance. They cannot establish the precise cause of a particular browser request. If it still fails, record which step fails, whether the thread is new, active tools and the message role order if available. Avoid sharing private chat contents, headers or keys.

To restore the previous strict template while keeping native tools, run the following. This restarts only the predictor. A later `serve --open-webui` uses the revised default again.

```bash
python3 mistral-nemo.py enable-tools --previous-template --server "$R9700_SERVER"
```

### 10.7 Remove a WebUI upgrade snapshot

Keep the pre-upgrade recovery point until you are comfortable with the migrated accounts and chat history or have another verified backup. Removing a snapshot does not stop the service or delete either live PVC. It removes a rollback option. Use the name from the actual `Retain snapshot … for recovery` line. A preview marked `server dry run` creates no stored snapshot.

List candidates. The real snapshot in the lab was `open-webui-before-0140-2d3016c8`. Use your own exact name for a different upgrade.

```bash
export NS='mistral-nemo-instruct-2407'
export R9700_SERVER='https://api.ocp4.localdomain:6443'
oc -n "$NS" get volumesnapshot \
  -o custom-columns='NAME:.metadata.name,SOURCE:.spec.source.persistentVolumeClaimName,READY:.status.readyToUse,CONTENT:.status.boundVolumeSnapshotContentName'
export SNAP='open-webui-before-0140-2d3016c8'
```

Check that the source is `open-webui-data`. The block below checks the cluster URL, source, snapshot name and binding. It proceeds only when the bound content has `Delete` policy. Run it **only when ready to permanently remove this recovery point**.

```bash
(
  set -euo pipefail
  [[ "$(oc whoami --show-server)" == "$R9700_SERVER" ]]
  [[ "$NS" == mistral-nemo-instruct-2407 && "$SNAP" =~ ^open-webui-before-0140-[0-9a-f]{8}$ ]]
  source_json=$(oc -n "$NS" get volumesnapshot "$SNAP" -o json)
  content=$(jq -er 'select(.spec.source.persistentVolumeClaimName=="open-webui-data")
                    | .status.boundVolumeSnapshotContentName | select(length>0)' <<<"$source_json")
  uid=$(jq -er '.metadata.uid' <<<"$source_json")
  policy=$(oc get volumesnapshotcontent "$content" -o json |
    jq -er --arg uid "$uid" --arg ns "$NS" --arg snap "$SNAP" '
      select(.spec.volumeSnapshotRef.uid==$uid and
             .spec.volumeSnapshotRef.namespace==$ns and .spec.volumeSnapshotRef.name==$snap)
      | .spec.deletionPolicy')
  printf 'Content %s, deletion policy %s\n' "$content" "$policy"
  if [[ "$policy" != Delete ]]; then
    echo 'Stopped. Review the retention policy with your storage administrator.'
    exit 1
  fi
  oc -n "$NS" delete volumesnapshot "$SNAP" --wait=true --timeout=2m
  oc wait --for=delete "volumesnapshotcontent/$content" --timeout=2m
  oc -n "$NS" get pvc open-webui-data mistral-nemo-weights
)
```

With `Delete`, the CSI controller removes the bound content and its storage snapshot. With `Retain`, deleting only the namespaced object leaves the storage snapshot and content behind. The block stops before unlinking them. If deletion is slow, inspect the named content and CSI events. Leave finalizers and the shared snapshot class intact. See [Kubernetes snapshot deletion](https://kubernetes.io/docs/concepts/storage/volume-snapshots/#delete).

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
| Interrupted terminal session | Inspect status. If only staging exists, retry step 8.2 to reconnect. If the service already exists, follow its logs and use `ask` when ready |
| Predictor remains Pending | Inspect scheduler events for insufficient CPU, RAM or GPU and check the warm-up pod has terminated. Allocatable capacity does not subtract resources held by other pods |
| GPU memory error | Check the card, usable VRAM, BF16, one sequence and 0.92 memory budget. If the weights load but the KV cache cannot fit 24,576 tokens, [recover at 4,096](#roll-back-or-recover) and inspect capacity |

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

### Increase context on an existing service

**Skip resizing if the live limit is already 24,576.** Check with `python3 mistral-nemo-bench.py --inspect --server "$R9700_SERVER"`. An older service can adopt the new default with an explicit `resize --context 24576`. The launcher always requires a target for `resize`.

#### Baseline on 13 December 2026

The lab resized the existing service from 4,096 to **24,576** using the same read-only PVC. The replacement predictor reported `max_model_len = 24576` through `/v1/models` and passed a chat smoke test. The following measurements came from that live resize and the earlier 4,096-token baseline.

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
| 4,096 | 0.625 GiB | 22,976 tokens | Original limit and rollback target |
| 16,384 | 2.500 GiB | 10,688 tokens | Smaller alternative |
| 23,552 | 3.594 GiB | 3,520 tokens | Benchmark planning estimate with a 10% margin, rounded down |
| **24,576** | **3.750 GiB** | **2,496 tokens** | **Validated default**, 9.2% cache headroom |
| 32,768 | 5.000 GiB | Short by 5,696 tokens | Exceeds the measured cache |

The 2,496 spare cache tokens are outside the request budget. The benchmark's 10% margin is a planning aid. The launcher accepts integer limits from 2,048 through 27,072, but vLLM profiles memory at each start and capacity can change. The validated configuration uses BF16, one sequence, 0.92 GPU memory utilization and chunked prefill of 1,024 tokens.

#### Change the running predictor

**Plan for downtime.** Finish active requests first. The [KServe Recreate strategy](https://kserve.github.io/website/docs/0.16/reference/crd-api) releases the old predictor's GPU before starting its replacement. The optional WebUI stays up, but chats pause until the replacement predictor is ready. Its Secret-backed API key survives the resize. A model-only deployment rotates its local API key.

Run from the updated bundle with the expected API variable from step 1. For the original lab API, the launcher and benchmark also accept their default server. The preview verifies the PVC, checks the mounted marker, index and five nonempty shard files, and asks the API server to validate the patch. It does not rehash or redownload the weights.

```bash
python3 mistral-nemo.py resize --context 24576 --server "$R9700_SERVER" --dry-run
```

After the preview succeeds, apply the change once.

```bash
python3 mistral-nemo.py resize --context 24576 --server "$R9700_SERVER"
```

The script changes only `MODEL_CONTEXT` and the predictor deployment strategy. It keeps the read-only claim `mistral-nemo-weights` and `imagePullPolicy: Never`. The new process reads the model from CephFS into GPU memory. Python setup in the fresh pod may still fetch about 34 MiB via uv. No model download is needed, even if the completed staging pod has expired. The command waits for the matching Ready pod, checks its reported `max_model_len` through `/v1/models` and runs a short chat test. An admission dry run alone cannot verify GPU memory fit.

Look for `Verified /v1/models max_model_len = 24576` and a nonempty response. The resize is complete once both checks pass.

#### Optional long-context benchmark

Run this during a quiet interval on a ready 24K service. It works after a fresh deployment or a resize.

```bash
python3 mistral-nemo-bench.py --inspect --server "$R9700_SERVER"
python3 mistral-nemo-bench.py --long-prompt 24000 --tokens 128 --repeats 3 --server "$R9700_SERVER"
```

Confirm the LONG result actually reports around 24,000 input tokens. The default benchmark caps its synthetic long prompt at 8,192 unless overridden. Synthetic padding tests request length and speed. Check representative documents separately for retrieval quality.

#### Roll back or recover

If the new engine fails to start, inspect the status. You can interrupt the local wait with Ctrl+C after the patch has been accepted. This leaves the cluster rollout in progress. Run the following from the same directory to restore the original limit. The smaller-limit recovery can proceed without a Ready pod. It keeps the single-GPU Recreate strategy.

```bash
python3 mistral-nemo.py status --server "$R9700_SERVER"
python3 mistral-nemo.py resize --context 4096 --server "$R9700_SERVER"
```

A missing runtime image requires restoring the image cache from step 7. A lower context does not resolve a missing image. If an older KServe installation rejects the Recreate field during the preview, the existing service is untouched. With the completed, successful stage record and original PVC still present, the stop and serve procedure below is an alternative.


### Stop and restart without downloading weights again

Use this route to release the GPU completely. A new `serve` defaults to 24,576 tokens. To keep a smaller limit after a rollback, pass it again when recreating the service, for example `serve --context 4096`.

To free the GPU, remove the labeled Mistral InferenceService and retain the claim and stage record. If deployed, WebUI stays online with its Route, accounts, chats, Secrets and data PVC. Model requests fail until you resume serving.

```bash
python3 mistral-nemo.py stop --server "$R9700_SERVER"
oc get pods -n "$NS"
```

When you want to resume, confirm the previous predictor has terminated. If the completed staging pod has been garbage collected, run `python3 mistral-nemo.py stage --server "$R9700_SERVER" --storage-class "$MODEL_SC"` first to reverify the retained files. Confirm the image is still cached on the GPU node.

Choose the resume command matching your installation. **With the dedicated UI**, keep `--open-webui` so the predictor reuses the existing API key and the launcher checks the connection. The same command can add WebUI for the first time. If you chose another RWO class and there is no existing UI claim, append `--webui-storage-class "$WEBUI_SC"`.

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

The BMC measured **whole-server** idle power over three windows of 20 samples each after settling. Auto was 200 W, awake 222.5 W and auto again 200 W. The observed cost of keeping the card awake was roughly 22.5 W, about 197 kWh/year per continuously idle host or 591 kWh/year for three identical hosts. The readings moved in 25 W steps. This estimate is specific to that test and does not predict serving power.

The optional `tests/r9700-idle.sh` is hardcoded to the lab node and PCI address. With all GPU workloads stopped, confirm both and the BMC owner, then use `bash tests/r9700-idle.sh --bmc BMC_ADDRESS USERNAME` with local `ipmitool`. It prompts for the password and temporarily changes the PCI runtime policy. Verify `auto` after the test. No permanent keep-awake rule was used.

## Validated configuration

The 12 December 2026 lab used a three-node compact bare metal cluster. Each node also had an NVIDIA A40. The R9700 was on `ocp115.localdomain` with an AMD EPYC 9554, PCI ID `1002:7551` and 64 compute units. The other two nodes retained their NVIDIA allocations. The AMD-only path does not require NVIDIA software.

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

### Runtime details

The OpenShift AI hardware profile and the GPU device plugin both worked. The runtime image determined whether PyTorch could launch kernels on the Radeon architecture.

| Runtime | Observed behavior |
|---|---|
| Red Hat standard ROCm, Python 3.12.9, vLLM 0.24.0+rhaiv.16 | Detected the GPU. Torch 2.11.0 with HIP 7.14.60850 listed only `gfx90a`, `gfx942` and `gfx950`. The GPU operation failed with `hipErrorInvalidImage` |
| Red Hat Fast-1, Python 3.12.14, vLLM 0.26.0+rhaiv.7 | Same compiled targets and kernel failure |
| Red Hat Fast-2 | Uncached with `Never`, so compatibility remains untested |
| AMD RDNA image | `gfx1201` present, matrix tests passed, Mistral NeMo 12B served through vLLM |

The OpenShift AI ROCm config annotation reported `0.11.0+rhai5`. Actual process logs gave different values. Record runtime output and immutable image IDs when assessing future upgrades. The two tested Red Hat builds lack the required targets. A host driver swap cannot add missing kernels to those PyTorch builds.

### Non-root Python workaround

In the cached image, `/opt/python/bin/python` resolved into `/root/.local/share/uv/python/`. The project UID could read the third-party packages but could not traverse that private directory. The system Python 3.12.3 had no torch. Running as root was unnecessary.

The included scripts reproduce the following sequence inside the container.

1. Mount a memory-backed writable `/demo`, set HOME and Python, Triton and vLLM cache paths there. Mount memory-backed `/dev/shm`.
2. If the packaged interpreter is inaccessible, use uv to create `/demo/venv` with a matching CPython 3.14 ABI. The observed 3.14.7 download was 34.3 MiB. The scripts select the 3.14 series, so the patch version can change.
3. Place a `.pth` file in the new environment that calls `site.addsitedir('/opt/python/lib/python3.14/site-packages')`. This reuses the RDNA image packages across worker processes. Do not install a generic PyTorch wheel over them.
4. Verify `torch.version.hip`, the GPU model and `gfx1201`, then run a real matrix computation. The working flags included `VLLM_ROCM_USE_AITER=0`, `--enforce-eager` and `--attention-backend TRITON_ATTN`.

### Verified model files

The staging pod checked the following hashes against the Hub metadata for revision `04d8a90549d23fc6bd7f642064003592df51e9b3`. The total represents file size on disk. Runtime VRAM also includes the KV cache and execution buffers.

| Shard | SHA-256 observed on 12 December 2026 |
|---|---|
| 1 of 5 | `37597b50c825674e56ff1b058f0d148b57dcbc1c39727b641a87ffbf247886ec` |
| 2 of 5 | `cec7e36f1451270477569401d5c06af9df8f12da341ff446322796979a30d88b` |
| 3 of 5 | `fd68cdd7584ed9bdb5d891cd72fe05abbb50b6ad2860d147786d27a15f764aaa` |
| 4 of 5 | `02a05716064ca298c767b7accf9aed9153f9e090eff4605b871de005ce7ce3a9` |
| 5 of 5 | `f41f0dd6989345ad1f29d6ab341cbf965bec0954bd90884913ff4cb1b8cc8402` |

## References

- [Open WebUI v0.14.0 upgrade notes](https://github.com/open-webui/open-webui/releases/tag/v0.14.0), [updating](https://docs.openwebui.com/getting-started/updating/) and [native tool settings](https://docs.openwebui.com/features/extensibility/plugin/tools/)
- [vLLM 0.23 Mistral parser](https://docs.vllm.ai/en/v0.23.0/api/vllm/tool_parsers/mistral_tool_parser/) and [pinned NeMo chat template](https://huggingface.co/mistralai/Mistral-Nemo-Instruct-2407/blob/04d8a90549d23fc6bd7f642064003592df51e9b3/tokenizer_config.json)
- [Kubernetes CSI volume snapshots](https://kubernetes.io/docs/concepts/storage/volume-snapshots/)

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
