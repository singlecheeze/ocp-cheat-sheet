#!/usr/bin/env python3
"""One R9700, one internal KServe service. Python 3.9+, oc and a logged-in administrator."""
import argparse
import json
import shlex
import subprocess
import sys
import time

NS = "mistral-nemo-instruct-2407"
NAME = NS
CLAIM = "mistral-nemo-weights"
STAGE = "mistral-nemo-stage"
FAMILY = "r9700-mistral-nemo"
ISVC = "inferenceservices.serving.kserve.io"
REV = "04d8a90549d23fc6bd7f642064003592df51e9b3"
SERVER = "https://api.ocp4.localdomain:6443"
QUESTION = "What is the capital of France? Answer in one sentence."
IMAGE = 'docker.io/rocm/vllm:rocm7.14.1_rdna_ubuntu24.04_py3.14_pytorch_2.11_vllm_0.23.0'
VOLUME_CHECK = r"""
set -eo pipefail
id
stat -c 'Weights mount %n uid=%u gid=%g mode=%a' /weights
if ! probe=$(mktemp -d /weights/.r9700-test.XXXXXXXX); then
  echo 'PVC write check failed at /weights. Check the admitted fsGroup, mount and CSI policy.' >&2
  exit 18
fi
rmdir -- "$probe"
echo "PVC write check passed"
"""
BOOT = r"""
set -eo pipefail
id
cd /demo
export HOME=/demo HF_HOME=/demo/hf XDG_CACHE_HOME=/demo/cache
export PYTHONUNBUFFERED=1 OMP_NUM_THREADS=2 HF_HUB_DISABLE_TELEMETRY=1 HF_HUB_DISABLE_XET=1
export VLLM_NO_USAGE_STATS=1 DO_NOT_TRACK=1 VLLM_WORKER_MULTIPROC_METHOD=spawn
export TORCHINDUCTOR_CACHE_DIR=/demo/inductor TRITON_CACHE_DIR=/demo/triton
export VLLM_CACHE_ROOT=/demo/vllm VLLM_ROCM_USE_AITER=0 TOKENIZERS_PARALLELISM=false
# /opt/python/bin/python may be a symlink into a build user's private home.
# Keep the image's ROCm paths. Give all helper processes the same ABI and site.
unset PYTHONHOME VIRTUAL_ENV UV_PYTHON UV_PROJECT_ENVIRONMENT UV_OFFLINE
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export UV_PYTHON_INSTALL_DIR=/demo/cpython UV_CACHE_DIR=/demo/uv-cache
export UV_PYTHON_DOWNLOADS=automatic UV_NO_PROGRESS=1
export UV_HTTP_TIMEOUT=90 HF_HUB_DOWNLOAD_TIMEOUT=120
site=/opt/python/lib/python3.14/site-packages
for m in torch transformers huggingface_hub; do
  if [[ ! -r "$site/$m/__init__.py" ]]; then
    echo "Missing or unreadable image package: $site/$m/__init__.py" >&2
    ls -ld "$site" "$site/$m" || true
    exit 11
  fi
done
echo "Image Python link: $(readlink /opt/python/bin/python || true)"
py=/opt/python/bin/python
if [[ ! -x "$py" ]]; then
  echo "Preparing a non-root CPython 3.14 environment in /demo"
  export VIRTUAL_ENV=/demo/venv
  if [[ ! -x "$VIRTUAL_ENV/bin/python" ]]; then
    unset VIRTUAL_ENV
    uvbin=$(command -v uv || true)
    for candidate in "$uvbin" /opt/python/bin/uv /usr/local/bin/uv /usr/bin/uv /opt/uv/uv /demo/uv; do
      if [[ -x "$candidate" && -f "$candidate" ]] && "$candidate" --version; then
        uvbin=$candidate
        break
      fi
    done
    if [[ -z "$uvbin" || ! -x "$uvbin" ]] || ! "$uvbin" --version >/dev/null 2>&1; then
      echo "Obtaining pinned uv 0.13.13 from PyPI for Linux x86_64"
      /usr/bin/python3 -I - <<'INSTALL'
import hashlib, io, json, pathlib, urllib.request, zipfile
name="uv-0.13.13-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.whl"
expected="282acd989aab172885143c209d8ecf3b5cce1d38a8756f243567853039f26dde"
with urllib.request.urlopen("https://pypi.org/pypi/uv/0.13.13/json",timeout=60) as r:
    meta=json.load(r)
entry=next(x for x in meta["urls"] if x["filename"]==name)
if not entry["url"].startswith("https://files.pythonhosted.org/") or entry["digests"]["sha256"]!=expected:
    raise SystemExit("Unexpected uv metadata")
with urllib.request.urlopen(entry["url"],timeout=90) as r:
    data=r.read(25000000)
if hashlib.sha256(data).hexdigest()!=expected:
    raise SystemExit("uv wheel checksum mismatch")
with zipfile.ZipFile(io.BytesIO(data)) as z:
    binary,=[p for p in z.namelist() if p.endswith(".data/scripts/uv") or p=="uv/uv"]
    path=pathlib.Path("/demo/uv")
    path.write_bytes(z.read(binary))
    path.chmod(0o700)
INSTALL
      uvbin=/demo/uv
    fi
    "$uvbin" --no-config venv --no-project --managed-python --python 3.14 /demo/venv
    export VIRTUAL_ENV=/demo/venv
  fi
  py=$VIRTUAL_ENV/bin/python
  # addsitedir also processes the original image's .pth files on worker startup.
  printf '%s\n' "import site; site.addsitedir('$site')" > "$VIRTUAL_ENV/lib/python3.14/site-packages/rocm-image.pth"
else
  export VIRTUAL_ENV=/opt/python
fi
export PATH="$VIRTUAL_ENV/bin:$PATH"
echo "Selected $py"
export PATH="${py%/*}:$PATH"
printf '%s\n' "$py" > /demo/python
"""
PROBE = r"""
"$py" - <<'PROBE' || exit 12
import os, sys
print("Interpreter",sys.executable,sys.version.split()[0])
if sys.version_info[:2]!=(3,14): raise SystemExit("Expected CPython 3.14")
import torch, transformers
print("torch path", torch.__file__, "Transformers",transformers.__version__)
print("torch",torch.__version__,"HIP",torch.version.hip)
if not torch.version.hip or not torch.cuda.is_available(): raise SystemExit("No ROCm device")
p=torch.cuda.get_device_properties(0)
print(p.name,p.gcnArchName,torch.cuda.get_arch_list())
if 'gfx1201' not in p.gcnArchName or 'R9700' not in p.name: raise SystemExit("Unexpected GPU")
x=torch.ones((256,256),dtype=getattr(torch, os.environ["MODEL_DTYPE"]),device="cuda:0")
if not ((x@x).cpu()==256).all().item(): raise SystemExit("GPU check failed")
print("R9700 matrix check passed")
PROBE
"""
FETCH = r"""
"$py" - <<'STAGEFILES'
import hashlib, json, os, pathlib
from huggingface_hub import HfApi, hf_hub_download
from transformers import AutoConfig, AutoTokenizer
repo = 'mistralai/Mistral-Nemo-Instruct-2407'
rev = os.environ["MODEL_REV"]
dest = pathlib.Path("/weights") / rev
dest.mkdir(exist_ok=True)
mark = dest / ".verified"
mark.unlink(missing_ok=True)
info = HfApi().model_info(repo, revision=rev, files_metadata=True)
if info.sha != rev:
    raise SystemExit("Hub revision mismatch")
files = {f.rfilename:f for f in info.siblings}
def fetch(name, force=False):
    print("Fetching", name, flush=True)
    path = pathlib.Path(hf_hub_download(repo, name, revision=rev,
        local_dir=str(dest), force_download=force))
    if path.stat().st_size != files[name].size:
        path.unlink()
        raise SystemExit("Size mismatch for " + name)
    return path
for name in ["config.json", "generation_config.json", "tokenizer_config.json",
             "tokenizer.json", "special_tokens_map.json", "vocab.json", "merges.txt",
             "model.safetensors.index.json"]:
    fetch(name, True)
idx = json.loads((dest / "model.safetensors.index.json").read_text())
shards = sorted(set(idx["weight_map"].values()))
if shards != [f"model-{i:05}-of-00005.safetensors" for i in range(1,6)]:
    raise SystemExit("Unexpected shard list")
cfg = AutoConfig.from_pretrained(str(dest), local_files_only=True)
if cfg.model_type != "mistral":
    raise SystemExit("Unexpected model architecture")
tok = AutoTokenizer.from_pretrained(str(dest), local_files_only=True)
ids = tok.apply_chat_template([dict(role="user",content="Hello")], tokenize=False,
                               add_generation_prompt=True)
if not ids:
    raise SystemExit("Empty chat template")
print("Chat template ready", tok.__class__.__name__, "layers", cfg.num_hidden_layers)
total = 0
for name in shards:
    expected = files[name].lfs.sha256
    path = fetch(name)
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda:fh.read(8*1024**2), b""):
            h.update(block)
    if h.hexdigest() != expected:
        path.unlink()
        raise SystemExit("SHA256 mismatch, removed failed shard. Retry stage.")
    total += path.stat().st_size
    print("Verified", name, h.hexdigest())
if sorted(p.name for p in dest.glob("*.safetensors")) != shards:
    raise SystemExit("Extra weights detected on claim")
mark.write_text(rev + "\n")
print("PASS", len(shards), "verified shards,", round(total/1024**3, 3), "GiB", rev)
STAGEFILES
"""
SERVE = r"""
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
model="/weights/$MODEL_REV"
test "$(cat "$model/.verified")" = "$MODEL_REV" || { echo "Missing model verification"; exit 17; }
umask 077
"$py" -c 'import secrets;print(secrets.token_hex(32))' > /demo/key
VLLM_API_KEY=$(cat /demo/key)
test -n "$VLLM_API_KEY"
export VLLM_API_KEY
exec "$py" -m vllm.entrypoints.openai.api_server --model "$model" \
  --served-model-name mistral-nemo-instruct-2407 --host 0.0.0.0 --port 8080 \
  --dtype "$MODEL_DTYPE" --load-format safetensors --tokenizer-mode hf \
  --max-model-len "$MODEL_CONTEXT" --max-num-seqs 1 --gpu-memory-utilization 0.92 \
  --enable-chunked-prefill --max-num-batched-tokens 1024 \
  --enforce-eager --attention-backend TRITON_ATTN
"""
CLIENT = r"""
import json, sys, urllib.request
body = {"model":"mistral-nemo-instruct-2407","messages":[{"role":"user","content":sys.stdin.read()}],
        "temperature":0, "max_tokens":256}
req = urllib.request.Request("http://127.0.0.1:8080/v1/chat/completions",
    data=json.dumps(body).encode(),headers={"Content-Type":"application/json",
    "Authorization":"Bearer "+open("/demo/key").read().strip()})
with urllib.request.urlopen(req,timeout=180) as r:
    result = json.load(r)
text = result["choices"][0]["message"]["content"]
if not text or not text.strip():
    raise SystemExit("No answer received")
print(text)
print("Model",result.get("model"),"Usage",result.get("usage"))
"""

def oc(*args, data=None, timeout=245):
    cmd = ["oc", "--context", ctx, "-n", NS, *args]
    result = subprocess.run(cmd, input=data, text=True, capture_output=True, timeout=timeout)
    if result.stderr.strip():
        print(result.stderr.strip(),file=sys.stderr)
    if result.returncode:
        raise RuntimeError("oc failed: " + " ".join(args[:4]))
    return result.stdout.strip()

def get(kind, name):
    return json.loads(oc("get",kind,name,"--ignore-not-found","-o","json") or "{}")

def listing(kind, *opts):
    return json.loads(oc("get",kind,*opts,"-o","json"))["items"]

def create(obj, dry=False):
    opts = ["--dry-run=server"] if dry else []
    print(oc("create",*opts,"-f","-",data=json.dumps(obj)),flush=True)

def check(obj):
    if obj.get("metadata",{}).get("labels",{}).get("app") != FAMILY:
        raise RuntimeError("Missing or unrelated object: "+str(obj.get("metadata",{}).get("name","check namespace and stage")))
    return obj

def meta(name):
    return {"name":name,"namespace":NS,"labels":{"app":FAMILY}}

def service(uid, gid, dtype, context):
    predictor = podspec(uid, gid, True)
    c = predictor["containers"][0]
    c["env"] += [dict(name="MODEL_DTYPE",value=dtype),dict(name="MODEL_CONTEXT",value=str(context))]
    c.update(ports=[dict(containerPort=8080,protocol="TCP")],
             readinessProbe=dict(httpGet=dict(path="/health",port=8080),periodSeconds=10,timeoutSeconds=5))
    predictor.update(minReplicas=1,maxReplicas=1)
    m = meta(NAME)
    m["labels"].update({"networking.kserve.io/visibility":"cluster-local",
                        "networking.knative.dev/visibility":"cluster-local","opendatahub.io/dashboard":"true"})
    m["annotations"] = {"serving.kserve.io/deploymentMode":"Standard",
                        "opendatahub.io/display-name":"Mistral NeMo Instruct 12B on R9700"}
    return dict(apiVersion="serving.kserve.io/v1beta1",kind="InferenceService",metadata=m,
                spec=dict(predictor=predictor))

def podspec(uid, gid, serving=False, pull=False):
    need = dict(cpu="4",memory="32Gi",**{"amd.com/gpu":"1"}) if serving else dict(cpu="1",memory="4Gi")
    limit = dict(need,cpu="8",memory="48Gi") if serving else dict(cpu="3",memory="12Gi")
    c = dict(name="kserve-container" if serving else "download", image=IMAGE,
             imagePullPolicy="IfNotPresent" if pull else "Never",
             command=["/bin/bash","-c", (BOOT + PROBE + SERVE) if serving else (VOLUME_CHECK + BOOT + FETCH)],
             env=[dict(name="MODEL_REV",value=REV)],
             securityContext=dict(allowPrivilegeEscalation=False,capabilities={"drop":["ALL"]}),
             resources=dict(requests=need,limits=limit),
             volumeMounts=[dict(name="work",mountPath="/demo"),dict(name="shm",mountPath="/dev/shm"),
                           dict(name="weights",mountPath="/weights",readOnly=serving)])
    return dict(containers=[c],automountServiceAccountToken=False,
             securityContext=dict(runAsNonRoot=True,runAsUser=uid,fsGroup=gid,seccompProfile={"type":"RuntimeDefault"}),
             volumes=[dict(name="work",emptyDir=dict(medium="Memory",sizeLimit="4Gi")),
                      dict(name="shm",emptyDir=dict(medium="Memory",sizeLimit="2Gi")),
                      dict(name="weights",persistentVolumeClaim=dict(claimName=CLAIM,readOnly=serving))])

def stagepod(uid,gid,nodes,pvc_id,pull):
    spec = podspec(uid,gid,pull=pull)
    # Only the CPU downloader needs help finding the pre-cached image.
    req = dict(nodeSelectorTerms=[dict(matchFields=[dict(key="metadata.name",operator="In",values=[n])]) for n in nodes])
    spec.update(restartPolicy="Never",activeDeadlineSeconds=10800,
                affinity=dict(nodeAffinity=dict(requiredDuringSchedulingIgnoredDuringExecution=req)))
    m = meta(STAGE)
    m["annotations"] = {"r9700.lab/revision":REV,"r9700.lab/pvc-uid":pvc_id}
    return dict(apiVersion="v1",kind="Pod",metadata=m,spec=spec)

def first_id(value):
    # OpenShift ranges can be start/count or start-end, with several group blocks.
    block = value.split(",")[0].strip()
    number = int(block.split("/")[0].split("-")[0])
    if number <= 0:
        raise RuntimeError("Expected a positive project identity in " + value)
    return number

def project_ids():
    for _ in range(30):
        ns = check(get("namespace",NS))
        ann = ns["metadata"].get("annotations",{})
        users = ann.get("openshift.io/sa.scc.uid-range")
        if users:
            uid = first_id(users)
            gid = first_id(ann.get("openshift.io/sa.scc.supplemental-groups") or users)
            print("Project UID",uid,"fsGroup",gid,flush=True)
            return uid, gid
        time.sleep(2)
    raise RuntimeError("OpenShift has not assigned a namespace UID range")

def show_mount_info(p):
    s = p["spec"]
    print("Admitted SCC",p["metadata"].get("annotations",{}).get("openshift.io/scc","unknown"),
          "UID",s.get("securityContext",{}).get("runAsUser"),
          "fsGroup",s.get("securityContext",{}).get("fsGroup"))
    try:
        claim = get("pvc",CLAIM)
        volume = claim["spec"].get("volumeName")
        if not volume:
            print("The PVC has no bound volume.")
            return
        driver = get("pv",volume)["spec"].get("csi",{}).get("driver")
        if driver:
            policy = get("csidriver",driver).get("spec",{}).get("fsGroupPolicy","unspecified")
            print("CSI driver",driver,"fsGroupPolicy",policy)
    except (KeyError,RuntimeError,ValueError,subprocess.SubprocessError):
        print("Unable to inspect PV or CSI policy with this account.")

def prepare(args):
    nodes = [n["metadata"]["name"] for n in listing("nodes")
             if int(n["status"].get("allocatable",{}).get("amd.com/gpu","0")) > 0
             and not n.get("spec",{}).get("unschedulable") and ready(n)]
    if not nodes:
        raise RuntimeError("No Ready schedulable node advertising amd.com/gpu")
    print("AMD nodes", nodes)
    ns = get("namespace",NS)
    if ns:
        check(ns)
    old = get("pvc",CLAIM) if ns else {}
    if old:
        sc = check(old)["spec"]["storageClassName"]
        if args.storage_class and sc != args.storage_class:
            raise RuntimeError("Existing claim uses "+sc)
    else:
        classes = listing("storageclasses")
        choices = [s["metadata"]["name"] for s in classes if s["provisioner"].endswith("cephfs.csi.ceph.com")]
        sc = args.storage_class or (choices[0] if len(choices)==1 else None)
        if not sc or sc not in [s["metadata"]["name"] for s in classes]:
            raise RuntimeError("Choose an RWX filesystem with --storage-class NAME. See oc get sc")
    print("Storage class", sc)
    if not ns:
        create(dict(apiVersion="v1",kind="Namespace",metadata=dict(name=NS,
               labels={"app":FAMILY,"opendatahub.io/dashboard":"true","modelmesh-enabled":"false"},
               annotations={"openshift.io/display-name":"Mistral NeMo Instruct 2407"})))
    uid,gid = project_ids()
    if get(ISVC,NAME):
        raise RuntimeError("Service exists. Use ask or status.")
    create(service(uid,gid,args.dtype,args.context), True)
    if not old:
        create(dict(apiVersion="v1",kind="PersistentVolumeClaim",metadata=meta(CLAIM),
                    spec=dict(accessModes=["ReadWriteMany"],volumeMode="Filesystem",storageClassName=sc,
                              resources=dict(requests=dict(storage="40Gi")))))
    pvc_id = check(get("pvc",CLAIM))["metadata"]["uid"]
    p = get("pod",STAGE)
    if p:
        check(p)
        if p["status"]["phase"]=="Failed" or (args.allow_image_pull and
             wait_reason(p)=="ErrImageNeverPull"):
            print(oc("delete","pod",STAGE,"--timeout=90s"))
            p = {}
    if not p:
        create(stagepod(uid,gid,nodes,pvc_id,args.allow_image_pull))
    for tick in range(1120):
        p = check(get("pod",STAGE))
        state = p["status"]["phase"]
        why = wait_reason(p)
        if state in ("Succeeded","Failed"):
            print(oc("logs",STAGE,"-c","download","--tail=18"))
            if state=="Failed":
                show_mount_info(p)
                raise RuntimeError("Staging failed. Review logs above, then retry stage.")
            verified(p,pvc_id)
            print("Model staged. The predictor can now start.")
            return
        if state=="Running" and tick%6==0:
            print(oc("logs",STAGE,"-c","download","--tail=2"),flush=True)
        if tick%6==0:
            print(STAGE,p["spec"].get("nodeName",""),state,why,flush=True)
        if why in ("ErrImageNeverPull","ImagePullBackOff","CreateContainerConfigError","CreateContainerError"):
            raise RuntimeError(why+" on staging pod. See runbook before permitting any pull.")
        if tick>=12 and state=="Pending" and any(c.get("reason")=="Unschedulable" for c in p["status"].get("conditions",[])):
            raise RuntimeError("Staging pod unschedulable. Check PVC and oc describe pod "+STAGE)
        time.sleep(10)
    raise RuntimeError("Check stage status before retrying")

def wait_reason(p):
    return (p["status"].get("containerStatuses") or [{}])[0].get("state",{}).get("waiting",{}).get("reason","")

def verified(p,pvc_id):
    ann = check(p)["metadata"].get("annotations",{})
    if (p["status"]["phase"]!="Succeeded" or ann.get("r9700.lab/pvc-uid")!=pvc_id
        or ann.get("r9700.lab/revision")!=REV):
        raise RuntimeError("No matching successful staging pod. Check PVC and run stage first.")

def ready(obj):
    return any(c["type"]=="Ready" and c["status"]=="True" for c in obj.get("status",{}).get("conditions",[]))

def predictors():
    return listing("pods","-l","serving.kserve.io/inferenceservice="+NAME)

def ask(prompt):
    check(get(ISVC, NAME))
    for p in predictors():
        if ready(p) and not p["metadata"].get("deletionTimestamp"):
            print(oc("exec","-i",p["metadata"]["name"],"-c","kserve-container","--",
                     "/bin/bash","-c",'exec "$(cat /demo/python)" -c '+shlex.quote(CLIENT),data=prompt))
            return
    raise RuntimeError("No ready predictor. Run status.")

def serve(args):
    uid,gid = project_ids()
    if get(ISVC,NAME):
        raise RuntimeError("Service already exists. Use status or ask.")
    verified(get("pod",STAGE),check(get("pvc",CLAIM))["metadata"]["uid"])
    obj = service(uid,gid,args.dtype,args.context)
    create(obj,True)
    create(obj)
    print("Waiting for readiness. Run status in another terminal.",flush=True)
    oc("wait","--for=condition=Ready","--timeout=25m",ISVC+"/"+NAME,timeout=1560)
    ask(QUESTION)

# The upper bound is the lab's measured BF16 single-sequence capacity.
# Actual capacity is reprofiled on each startup and can change.
DEFAULT_CONTEXT = 24576
LAB_CAP = 27072
def context_size(text):
    n = int(text)
    if not 2048 <= n <= LAB_CAP:
        raise argparse.ArgumentTypeError(f"Use 2048..{LAB_CAP} total tokens for this R9700 profile.")
    return n

VERIFY_LIMIT = r"""
import json, os, urllib.request, sys
wanted = int(sys.argv[1])
if int(os.environ["MODEL_CONTEXT"]) != wanted:
    raise SystemExit("Container environment still has the old limit.")
req = urllib.request.Request("http://127.0.0.1:8080/v1/models",
    headers={"Authorization":"Bearer "+open("/demo/key").read().strip()})
with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30) as r:
    models = json.load(r)["data"]
found = next((m for m in models if m.get("id")=="mistral-nemo-instruct-2407"),None)
if not found or int(found.get("max_model_len") or 0)!=wanted:
    raise SystemExit("Could not verify the requested max_model_len via /v1/models. Check status and startup logs.")
print("Verified /v1/models max_model_len =",wanted)
"""

def context_slot(spec):
    """Resolve named fields dynamically to tolerate injected containers or variables."""
    items = [(i,c) for i,c in enumerate(spec.get("containers",[])) if c["name"]=="kserve-container"]
    if len(items)!=1:
        raise RuntimeError("Expected a single kserve-container")
    i,c = items[0]
    values = [(j,e) for j,e in enumerate(c.get("env",[])) if e["name"]=="MODEL_CONTEXT"]
    if len(values)!=1 or not str(values[0][1].get("value","")).isdigit():
        raise RuntimeError("Expected an explicit MODEL_CONTEXT value")
    j,e = values[0]
    return i,j,c,int(e["value"])

def verify_spec(svc, claim):
    check(svc)
    check(claim)
    if svc["metadata"].get("deletionTimestamp") or claim["metadata"].get("deletionTimestamp"):
        raise RuntimeError("Cannot resize a terminating service or claim.")
    if claim.get("status",{}).get("phase")!="Bound":
        raise RuntimeError("Model PVC is not Bound.")
    pred = svc["spec"]["predictor"]
    i,j,c,old = context_slot(pred)
    mounts = [m["name"] for m in c.get("volumeMounts",[]) if m.get("mountPath")=="/weights" and m.get("readOnly")]
    if not any(v["name"] in mounts and v.get("persistentVolumeClaim",{}).get("claimName")==CLAIM
               for v in pred.get("volumes",[])):
        raise RuntimeError("Unexpected read-only model PVC mapping.")
    env = {e["name"]:e.get("value") for e in c["env"]}
    if (env.get("MODEL_REV")!=REV or c.get("image")!=IMAGE or c.get("imagePullPolicy")!="Never"
        or '--max-model-len "$MODEL_CONTEXT"' not in " ".join(c.get("command",[]))
        or str(c.get("resources",{}).get("limits",{}).get("amd.com/gpu"))!="1"
        or pred.get("maxReplicas",1)!=1):
        raise RuntimeError("Service differs from the cached, single-R9700 launcher. Check its spec.")
    return i,j,c,old

def live_pods():
    return [p for p in predictors() if not p["metadata"].get("deletionTimestamp")
            and p.get("status",{}).get("phase") not in ("Succeeded","Failed")]

def verify_running(wanted, svc_uid, pvc_uid):
    """A Ready condition can still describe the old revision during a rollout."""
    previous = None
    for _ in range(300):
        svc = check(get(ISVC,NAME))
        if (svc["metadata"]["uid"]!=svc_uid or
                context_slot(svc["spec"]["predictor"])[3]!=wanted):
            raise RuntimeError("Service changed while waiting. Inspect status.")
        pods = live_pods()
        state = []
        targets = []
        for p in pods:
            name = p["metadata"]["name"]
            limit = context_slot(p["spec"])[3]
            state.append(f"{name} limit={limit} {wait_reason(p) or p['status'].get('phase','Pending')}")
            if limit==wanted:
                if wait_reason(p) in ("ErrImageNeverPull","ImagePullBackOff","CreateContainerConfigError"):
                    raise RuntimeError("Predictor blocked: "+wait_reason(p)+". Check status and the node image cache.")
                if ready(p):
                    targets.append(p)
        if state!=previous:
            print(" | ".join(state) or "Waiting for the replacement predictor...",flush=True)
            previous = state
        if len(targets)==1 and len(pods)==1 and ready(svc):
            name = targets[0]["metadata"]["name"]
            claim = check(get("pvc",CLAIM))
            if claim["metadata"]["uid"]!=pvc_uid:
                raise RuntimeError("PVC identity changed during rollout.")
            print(oc("exec",name,"-c","kserve-container","--","/bin/bash","-ec",
                     'exec "$(cat /demo/python)" -c '+shlex.quote(VERIFY_LIMIT)+" "+str(wanted)))
            print("Chat smoke test:",flush=True)
            print(oc("exec","-i",name,"-c","kserve-container","--","/bin/bash","-ec",
                     'exec "$(cat /demo/python)" -c '+shlex.quote(CLIENT),data=QUESTION))
            return
        time.sleep(5)
    raise RuntimeError("Timed out waiting for the requested predictor. Inspect status or resize back.")

def resize(args):
    svc = get(ISVC,NAME)
    claim = get("pvc",CLAIM)
    i,j,c,old = verify_spec(svc,claim)
    goal = args.context
    print(f"Context {old:,} -> {goal:,}. Reuse {CLAIM} read-only. No staging or weight download.",flush=True)
    if old==goal:
        print("Requested limit is already set. No patch.")
        if not args.dry_run:
            verify_running(goal,svc["metadata"]["uid"],claim["metadata"]["uid"])
        return
    # Read the verification marker from the live pod where possible. A reduction
    # can also recover a failed high-context startup with no Ready replica.
    running = [p for p in live_pods() if ready(p)]
    if len(running)==1:
        verify_files = ('d="/weights/$MODEL_REV"; test "$(cat "$d/.verified")" = "$MODEL_REV"; '
                        'test -r "$d/model.safetensors.index.json"; '
                        'for f in "$d"/model-0000{1..5}-of-00005.safetensors; do test -r "$f" && test -s "$f" || exit 1; done')
        oc("exec",running[0]["metadata"]["name"],"-c","kserve-container","--","/bin/bash","-ec",verify_files)
        print("Verified current PVC marker, index and presence of five nonempty shards.")
    elif goal>old or len(running)>1:
        raise RuntimeError("Expected one Ready predictor before increasing context. Run status.")
    else:
        print("No Ready predictor. Allowing rollback to a smaller limit on the bound PVC.")
    prefix = f"/spec/predictor/containers/{i}"
    slot = prefix+f"/env/{j}"
    ops = [
        {"op":"test","path":"/metadata/uid","value":svc["metadata"]["uid"]},
        {"op":"test","path":"/metadata/generation","value":svc["metadata"]["generation"]},
        {"op":"test","path":prefix+"/name","value":c["name"]},
        {"op":"test","path":slot+"/name","value":"MODEL_CONTEXT"},
        {"op":"test","path":slot+"/value","value":str(old)},
        {"op":"add","path":"/spec/predictor/deploymentStrategy","value":{"type":"Recreate"}},
        {"op":"replace","path":slot+"/value","value":str(goal)}
    ]
    def patch(dry):
        extras = ["--dry-run=server"] if dry else []
        updated = json.loads(oc("patch",ISVC,NAME,"--type=json","-p",json.dumps(ops),*extras,"-o","json"))
        if (verify_spec(updated,claim)[3]!=goal or
            updated["spec"]["predictor"].get("deploymentStrategy",{}).get("type")!="Recreate"):
            raise RuntimeError("KServe did not retain Recreate and the requested context. Inspect service.")
    patch(True)
    print("Server dry run passed. Recreate will interrupt serving on the single GPU.",flush=True)
    if args.dry_run:
        print("Dry run only. No resources changed.")
        return
    print(f"To restore the previous limit: python3 mistral-nemo.py resize --context {old} --server {args.server}",flush=True)
    patch(False)
    print("Updated InferenceService. Waiting for a ready predictor at the requested context.",flush=True)
    verify_running(goal,svc["metadata"]["uid"],claim["metadata"]["uid"])


def main():
    global ctx
    parser = argparse.ArgumentParser(description=__doc__,allow_abbrev=False)
    parser.add_argument("command",choices=["stage","serve","deploy","resize","status","ask","stop"])
    parser.add_argument("question",nargs="?",default=QUESTION)
    parser.add_argument("--server",default=SERVER,help="Expected URL of already logged-in cluster")
    parser.add_argument("--storage-class",help="RWX filesystem, default is the sole CephFS class")
    parser.add_argument("--allow-image-pull",action="store_true",help="IfNotPresent on downloader only")
    parser.add_argument("--dtype",choices=["bfloat16","float16"])
    parser.add_argument(
        "--context", type=context_size,
        help=f"Total input and output tokens, 2048..{LAB_CAP}. "
             f"Default {DEFAULT_CONTEXT} for deploy and serve. Required for resize.",
    )
    parser.add_argument("--dry-run",action="store_true",help="Validate resize against the server without changing it")
    args = parser.parse_args()
    if args.command=="resize":
        if args.question!=QUESTION:
            parser.error("Use resize --context NUMBER")
        if args.context is None:
            parser.error(f"resize requires an explicit --context, e.g. resize --context {DEFAULT_CONTEXT}")
        if args.storage_class or args.allow_image_pull or args.dtype is not None:
            parser.error("resize preserves the existing storage, dtype and image")
    elif args.dry_run:
        parser.error("--dry-run applies to resize only")
    elif args.context is None:
        args.context = DEFAULT_CONTEXT
    if args.dtype is None:
        args.dtype="bfloat16"
    ctx = subprocess.check_output(["oc","config","current-context"],text=True).strip()
    actual = oc("whoami","--show-server")
    if actual != args.server:
        raise RuntimeError("Active API is "+actual+", expected "+args.server)
    print(actual, NS, args.command,flush=True)
    if args.command=="resize":
        resize(args)
        return
    if args.command in ("deploy","stage"):
        prepare(args)
    if args.command in ("deploy","serve"):
        serve(args)
    elif args.command=="ask":
        ask(args.question)
    elif args.command=="status":
        print(oc("get","pvc,pod,"+ISVC,"-o","wide"))
        for p in [get("pod",STAGE)]+predictors():
            if p and p["status"]["phase"] in ("Running","Succeeded","Failed"):
                name = p["metadata"]["name"]
                print(name,oc("logs",name,"-c","download" if name==STAGE else "kserve-container","--tail=22"))
    elif args.command=="stop":
        svc = get(ISVC,NAME)
        if svc:
            check(svc)
            print(oc("delete",ISVC,NAME,"--timeout=120s"))
        print("Weights and staging record retained.")
if __name__=="__main__":
    try:
        main()
    except (OSError,RuntimeError,KeyError,ValueError,subprocess.SubprocessError) as e:
        sys.exit("Error: "+str(e))
