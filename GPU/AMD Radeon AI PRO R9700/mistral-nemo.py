#!/usr/bin/env python3
"""One R9700, one internal KServe service. Python 3.9+, oc and a logged-in administrator."""
import argparse
import json
import secrets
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
if [[ -v MISTRAL_API_KEY ]]; then
  test -n "$MISTRAL_API_KEY"
  printf '%s\n' "$MISTRAL_API_KEY" > /demo/key
  unset MISTRAL_API_KEY
else
  "$py" -c 'import secrets;print(secrets.token_hex(32))' > /demo/key
fi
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

# The opt-in UI owns its data and credentials in this model's namespace.
UI = "open-webui"
UI_PVC = UI+"-data"
UI_SECRET = UI+"-secrets"
API_SECRET = "mistral-api-key"
API_SERVICE = "mistral-api"
UI_SC = "ocs-storagecluster-ceph-rbd"
UI_IMAGE = "ghcr.io/open-webui/open-webui:v0.14.0"
OLD_UI_IMAGE = "ghcr.io/open-webui/open-webui@sha256:ef11a68f38457d831e23168486858c25b9d9c4399094c9e72c0d4d8767ac09de"
UI_URL = f"http://{API_SERVICE}.{NS}.svc.cluster.local:8080/v1"
UI_ADMIN = "admin@mistral.example.com"
UI_LABEL = "app.kubernetes.io/component"

def secret_env(name, secret, key):
    return dict(name=name,valueFrom=dict(secretKeyRef=dict(name=secret,key=key)))

def ui_meta(name):
    obj = meta(name)
    obj["labels"][UI_LABEL] = UI
    return obj

def ui_get(kind, name):
    obj = get(kind,name)
    if obj:
        info = check(obj)["metadata"]
        if info["labels"].get(UI_LABEL)!=UI or info.get("deletionTimestamp"):
            raise RuntimeError(f"Unrelated or terminating {kind}/{name}. Refusing to reuse it.")
    return obj

def ui_class(requested):
    claim = ui_get("pvc",UI_PVC)
    current = claim.get("spec",{}).get("storageClassName")
    sc = requested or current or UI_SC
    if current and sc!=current:
        raise RuntimeError(f"{UI_PVC} already uses {current}")
    if not get("storageclass",sc):
        raise RuntimeError(f"Missing WebUI class {sc}. Choose a filesystem RWO class with --webui-storage-class.")
    return sc

def ensure_secret(name, keys, allow_new=True):
    obj = ui_get("secret",name)
    if obj:
        if obj.get("type")!="Opaque" or any(not obj.get("data",{}).get(k) for k in keys):
            raise RuntimeError("Incomplete Secret "+name)
        return
    if not allow_new:
        raise RuntimeError("Missing Secret "+name+". Restore it before reusing an existing WebUI.")
    values = {k:secrets.token_hex(32) for k in keys}
    # Pass credentials over stdin, never as options or through oc apply annotations.
    create(dict(apiVersion="v1",kind="Secret",metadata=ui_meta(name),type="Opaque",stringData=values))

def webui_objects(uid,gid,sc):
    selector = {"app":FAMILY,UI_LABEL:UI}
    def cluster_service(name,labels):
        return dict(apiVersion="v1",kind="Service",metadata=ui_meta(name),
                    spec=dict(type="ClusterIP",selector=labels,
                              ports=[dict(name="http",port=8080,targetPort=8080,protocol="TCP")]))
    api = cluster_service(API_SERVICE,{"serving.kserve.io/inferenceservice":NAME})
    sa = dict(apiVersion="v1",kind="ServiceAccount",metadata=ui_meta(UI),automountServiceAccountToken=False)
    pvc = dict(apiVersion="v1",kind="PersistentVolumeClaim",metadata=ui_meta(UI_PVC),
               spec=dict(accessModes=["ReadWriteOnce"],volumeMode="Filesystem",storageClassName=sc,
                         resources=dict(requests=dict(storage="10Gi"))))
    config = dict(PORT="8080",HOME="/tmp",DATA_DIR="/app/backend/data",UVICORN_WORKERS="1",
                  WEBUI_AUTH="true",ENABLE_SIGNUP="false",DEFAULT_USER_ROLE="pending",
                  WEBUI_ADMIN_EMAIL=UI_ADMIN,WEBUI_SESSION_COOKIE_SECURE="true",
                  ENABLE_OPENAI_API="true",ENABLE_OLLAMA_API="false",OPENAI_API_BASE_URL=UI_URL)
    env = [dict(name=k,value=v) for k,v in config.items()]
    env += [secret_env(k,UI_SECRET,k) for k in ("WEBUI_SECRET_KEY","WEBUI_ADMIN_PASSWORD")]
    env.append(secret_env("OPENAI_API_KEY",API_SECRET,"api-key"))
    def probe(path,period,failures):
        return dict(httpGet=dict(path=path,port="http"),periodSeconds=period,timeoutSeconds=5,
                    failureThreshold=failures)
    container = dict(name=UI,image=UI_IMAGE,imagePullPolicy="IfNotPresent",env=env,
                     ports=[dict(name="http",containerPort=8080)],
                     securityContext=dict(allowPrivilegeEscalation=False,capabilities={"drop":["ALL"]}),
                     resources=dict(requests=dict(cpu="500m",memory="1Gi"),limits=dict(cpu="2",memory="4Gi")),
                     volumeMounts=[dict(name="data",mountPath=config["DATA_DIR"])],
                     startupProbe=probe("/health",10,90), readinessProbe=probe("/health/db",10,3),
                     livenessProbe=probe("/health",30,5))
    pod = dict(serviceAccountName=UI,automountServiceAccountToken=False,
               nodeSelector={"kubernetes.io/arch":"amd64"},
               securityContext=dict(runAsNonRoot=True,runAsUser=uid,fsGroup=gid,
                                    seccompProfile={"type":"RuntimeDefault"}),
               containers=[container],volumes=[dict(name="data",persistentVolumeClaim=dict(claimName=UI_PVC))])
    deploy = dict(apiVersion="apps/v1",kind="Deployment",metadata=ui_meta(UI),
                  spec=dict(replicas=1,strategy=dict(type="Recreate"),selector=dict(matchLabels=selector),
                            template=dict(metadata=dict(labels=selector),spec=pod)))
    route = dict(apiVersion="route.openshift.io/v1",kind="Route",metadata=ui_meta(UI),
                 spec=dict(to=dict(kind="Service",name=UI),port=dict(targetPort="http"),
                           tls=dict(termination="edge",insecureEdgeTerminationPolicy="Redirect")))
    route["metadata"]["annotations"]={"haproxy.router.openshift.io/timeout":"300s"}
    return [api,sa,pvc,deploy,cluster_service(UI,selector),route]

# Probe the running WebUI container before publishing its Route. No password
# is used for this check, so it still works after the first password change.
UI_CHECK = r"""
import os, json, sqlite3, urllib.request, urllib.error
db = sqlite3.connect("file:"+os.environ["DATA_DIR"]+"/webui.db?mode=ro",uri=True)
if not db.execute("SELECT 1 FROM user WHERE role='admin' LIMIT 1").fetchone():
    raise SystemExit("No administrator was created. Check WebUI startup logs.")
db.close()
class Direct(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args):
        return None
http=urllib.request.build_opener(urllib.request.ProxyHandler({}),Direct())
with http.open("http://127.0.0.1:8080/api/config",timeout=20) as resp:
    cfg=json.load(resp)
    flags=cfg["features"]
version=cfg.get("version","")
print("WebUI version",version)
if version.lstrip("v")!="0.14.0":
    raise SystemExit("Unexpected WebUI version. Check the running image.")
if flags.get("auth") is not True or flags.get("enable_signup") is not False:
    raise SystemExit("Check WebUI auth and signup before publishing.")
url=os.environ["OPENAI_API_BASE_URL"]
try:
    with http.open(url+"/models",timeout=15):
        raise SystemExit("Model API accepts anonymous model discovery. Check authentication.")
except urllib.error.HTTPError as e:
    if e.code!=401:
        raise
def call(path,body=None):
    req=urllib.request.Request(url+path,data=json.dumps(body).encode() if body else None,
        headers={"Authorization":"Bearer "+os.environ["OPENAI_API_KEY"],"Content-Type":"application/json"})
    with http.open(req,timeout=120) as resp:
        return json.load(resp)
model="mistral-nemo-instruct-2407"
if model not in [entry["id"] for entry in call("/models")["data"]]:
    raise SystemExit("Expected Mistral model missing")
reply=call("/chat/completions",dict(model=model,temperature=0,max_tokens=32,
    messages=[dict(role="user",content="What is the capital of France? Reply with the city only.")]))
if reply.get("model")!=model or not reply["choices"][0]["message"]["content"].strip():
    raise SystemExit("Empty chat reply or wrong model")
print("PASS. Admin present, registration closed, model listed and chat answered from the WebUI pod.")
"""

def ensure_ui_object(obj):
    kind = obj["kind"].lower()
    name = obj["metadata"]["name"]
    live = ui_get(kind,name)
    if not live:
        create(obj)
        return
    # Compare the fields supplied here, allowing additional API defaults.
    def matches(want,actual):
        if isinstance(want,dict):
            return isinstance(actual,dict) and all(matches(v,actual.get(k)) for k,v in want.items())
        if isinstance(want,list):
            return isinstance(actual,list) and len(want)==len(actual) and all(map(matches,want,actual))
        return want==actual
    if not matches(obj,live):
        raise RuntimeError(f"Existing {kind}/{name} differs from the requested configuration. Inspect it first.")

def install_webui(args):
    svc = get(ISVC,NAME)
    _,_,c,_ = verify_spec(svc,get("pvc",CLAIM))
    if secret_env("MISTRAL_API_KEY",API_SECRET,"api-key") not in c["env"]:
        raise RuntimeError("Predictor was created without --open-webui. See runbook step 10.")
    if not ready(svc):
        raise RuntimeError("Wait for KServe Ready, then retry the webui command.")
    uid,gid = project_ids()
    sc = ui_class(args.webui_storage_class)
    ensure_secret(API_SECRET,["api-key"],allow_new=False)
    ensure_secret(UI_SECRET,["WEBUI_SECRET_KEY","WEBUI_ADMIN_PASSWORD"],
                  allow_new=not ui_get("pvc",UI_PVC) and not ui_get("deployment",UI))
    api,sa,pvc,deployment,service_obj,route = webui_objects(uid,gid,sc)
    for obj in (api,sa,pvc,deployment):
        ensure_ui_object(obj)
    print("Waiting for the dedicated Open WebUI. Retry with the webui command after any failure.",flush=True)
    print(oc("rollout","status","deployment/"+UI,"--timeout=25m",timeout=1560))
    print(oc("exec","-i","deployment/"+UI,"-c",UI,"--","python3","-",data=UI_CHECK,timeout=210))
    ensure_ui_object(service_obj)
    ensure_ui_object(route)
    for _ in range(60):
        info = ui_get("route",UI)
        for ingress in info.get("status",{}).get("ingress",[]):
            if any(c["type"]=="Admitted" and c["status"]=="True" for c in ingress.get("conditions",[])):
                print("Open WebUI: https://"+ingress["host"])
                print("Initial administrator:",UI_ADMIN,"(see step 10 for password retrieval)")
                return
        time.sleep(2)
    raise RuntimeError("Route admission is pending. Inspect oc describe route open-webui in "+NS)


# Reuse the pinned HF template with vLLM's nine-character history convention.
# Only the per-pod RAM disk changes. The model PVC remains read-only.
TOOL_TEMPLATE = r"""
"$py" - "$model/tokenizer_config.json" <<'TOOLJINJA'
import json, pathlib, sys
template = json.loads(pathlib.Path(sys.argv[1]).read_text())["chat_template"]
if "[TOOL_CALLS]" not in template or "[AVAILABLE_TOOLS]" not in template:
    raise SystemExit("Model lacks the expected Mistral tool template")
for ref in ("tool_call.id","message.tool_call_id"):
    check = ref+"|length != 9"
    emit = " + "+ref+" + "
    if template.count(check)!=1 or template.count(emit)!=1:
        raise SystemExit("Unexpected pinned template. Inspect tool ID handling before serving.")
    template = template.replace(check,ref+"|length < 9").replace(emit," + "+ref+"[-9:] + ")
pathlib.Path("/demo/nemo-tools.jinja").write_text(template)
TOOLJINJA
"""
TOOL_FLAGS = "--enable-auto-tool-choice --tool-call-parser mistral --chat-template /demo/nemo-tools.jinja"
def with_tools(cmd):
    start = 'exec "$py" -m vllm.entrypoints.openai.api_server'
    end = "--enforce-eager --attention-backend TRITON_ATTN"
    if cmd.count(start)!=1 or cmd.count(end)!=1 or any(x in cmd for x in
            ("--tool-call-parser","--enable-auto-tool-choice","--chat-template")):
        raise RuntimeError("Unexpected vLLM startup command. No patch.")
    return cmd.replace(start,TOOL_TEMPLATE+start).replace(end,TOOL_FLAGS+" "+end)

TOOL_TEST = r"""
import json, urllib.request, urllib.error
from pathlib import Path
model = "mistral-nemo-instruct-2407"
tools = [{"type":"function","function":{"name":"lookup_code",
    "description":"Look up the current opaque test code for a city.",
    "parameters":{"type":"object","properties":{"city":{"type":"string","enum":["Paris"]}},
                  "required":["city"]}}}]
messages = [{"role":"user","content":"Call lookup_code once for Paris. After the tool returns, answer with its code only."}]
def turn():
    req=urllib.request.Request("http://127.0.0.1:8080/v1/chat/completions",
        headers={"Authorization":"Bearer "+Path("/demo/key").read_text().strip(),"Content-Type":"application/json"},
        data=json.dumps(dict(model=model,tools=tools,tool_choice="auto",messages=messages,
                             stream=False,temperature=0,max_tokens=192)).encode())
    try:
        with urllib.request.urlopen(req,timeout=120) as res:
            return json.load(res)["choices"][0]["message"]
    except urllib.error.HTTPError as err:
        raise SystemExit(f"HTTP {err.code}: "+err.read(600).decode(errors="replace"))
msg=turn()
calls=msg.get("tool_calls") or []
if len(calls)!=1 or not calls[0].get("id") or calls[0]["function"]["name"]!="lookup_code":
    raise SystemExit("Request accepted, but no single lookup_code call returned. Check the model output and parser.")
call=calls[0]
if json.loads(call["function"]["arguments"]).get("city")!="Paris":
    raise SystemExit("Unexpected tool arguments.")
print("PASS. Received a structured call for Paris.")
# Exercise a long OpenAI-style ID on history replay. No external tool runs.
replay_id="call_test_"+call["id"]
messages += [{"role":"assistant","content":msg.get("content") or "",
              "tool_calls":[{"type":"function","id":replay_id,"function":call["function"]}]},
             {"role":"tool","tool_call_id":replay_id,"content":json.dumps({"code":"LYNX817"})}]
answer=turn()
if answer.get("tool_calls") or "LYNX817" not in (answer.get("content") or ""):
    raise SystemExit("History accepted but the model did not return the simulated result.")
print("PASS. Model read the simulated result and returned LYNX817.")
"""

def test_tools():
    pods = live_pods()
    if len(pods)!=1 or not ready(pods[0]):
        raise RuntimeError("Expected one Ready predictor.")
    print(oc("exec","-i",pods[0]["metadata"]["name"],"-c","kserve-container","--",
             "/bin/bash","-ec",'exec "$(cat /demo/python)" -',data=TOOL_TEST,timeout=280))

def tool_mode(args):
    svc,claim=get(ISVC,NAME),get("pvc",CLAIM)
    i,_,c,limit=verify_spec(svc,claim)
    if args.command=="test-tools":
        test_tools()
        return
    enable=args.command=="enable-tools"
    if c["command"][:2]!=["/bin/bash","-c"] or len(c["command"])!=3:
        raise RuntimeError("Unrecognized predictor command.")
    current=c["command"][2]
    if not current.endswith(SERVE) and not current.endswith(with_tools(SERVE)):
        raise RuntimeError("The serving script differs from this launcher's supported versions. No patch.")
    base=current[:-len(SERVE)] if current.endswith(SERVE) else current[:-len(with_tools(SERVE))]
    desired=base+(with_tools(SERVE) if enable else SERVE)
    print("Model context",limit,"tokens. Reusing the cached image and read-only model PVC.")
    if current==desired:
        print("Tool mode already set. No patch.")
        if enable and not args.dry_run:
            test_tools()
        return
    if enable:
        pods=live_pods()
        if len(pods)!=1 or not ready(pods[0]):
            raise RuntimeError("Wait for one Ready predictor before enabling tools.")
        # Validate the bundled transformation against the mounted tokenizer in memory.
        probe=TOOL_TEMPLATE.split("'TOOLJINJA'\n",1)[1].split("\nTOOLJINJA")[0]
        probe=probe.replace('pathlib.Path("/demo/nemo-tools.jinja").write_text(template)',
                            'from jinja2 import Environment\nEnvironment().parse(template)\nprint("Tool template parsed.")')
        print(oc("exec","-i",pods[0]["metadata"]["name"],"-c","kserve-container","--",
                 "/bin/bash","-ec",'exec "$(cat /demo/python)" - "/weights/$MODEL_REV/tokenizer_config.json"',data=probe))
    ops=[
        dict(op="test",path="/metadata/uid",value=svc["metadata"]["uid"]),
        dict(op="test",path="/metadata/generation",value=svc["metadata"]["generation"]),
        dict(op="test",path=f"/spec/predictor/containers/{i}/name",value="kserve-container"),
        dict(op="add",path="/spec/predictor/deploymentStrategy",value={"type":"Recreate"}),
        dict(op="replace",path=f"/spec/predictor/containers/{i}/command/2",value=desired)]
    for preview in (True,False):
        updated=json.loads(oc("patch",ISVC,NAME,"--type=json","--patch-file=/dev/stdin",
                              "-o","json",*(["--dry-run=server"] if preview else []),data=json.dumps(ops)))
        _,_,new,goal=verify_spec(updated,claim)
        if (new["command"][2]!=desired or goal!=limit or
                updated["spec"]["predictor"]["deploymentStrategy"]["type"]!="Recreate"):
            raise RuntimeError("Admission changed the predictor. Inspect the InferenceService.")
        if preview:
            print("Server preview passed. One predictor restart required.")
            if args.dry_run:
                return
    print("Waiting for the new predictor. To revert, use", "disable-tools" if enable else "enable-tools",flush=True)
    verify_running(limit,svc["metadata"]["uid"],claim["metadata"]["uid"],desired)
    if enable:
        test_tools()


def upgrade_ui(args):
    # Quiesce the single SQLite writer and snapshot its PVC before schema migration.
    dep=ui_get("deployment",UI)
    pvc=ui_get("pvc",UI_PVC)
    if not dep or not pvc or pvc.get("status",{}).get("phase")!="Bound":
        raise RuntimeError("Expected the dedicated deployment and Bound UI claim.")
    spec=dep["spec"]
    pod=spec["template"]["spec"]
    containers=pod["containers"]
    if (spec.get("replicas")!=1 or spec["strategy"]["type"]!="Recreate"
        or len(containers)!=1 or containers[0]["name"]!=UI
        or not any(v.get("persistentVolumeClaim",{}).get("claimName")==UI_PVC
                   and v["name"]=="data" for v in pod["volumes"])):
        raise RuntimeError("Expected the original one-replica UI, Recreate and open-webui-data.")
    old=containers[0]["image"]
    print("Open WebUI:",old,"->",UI_IMAGE)
    if old==UI_IMAGE:
        print("Already using the requested image. No patch.")
        if not args.dry_run:
            install_webui(args)
        return
    if old!=OLD_UI_IMAGE:
        raise RuntimeError("Unknown starting image. Refusing to overwrite a custom or newer release.")
    pv=get("pv",pvc["spec"]["volumeName"])
    driver=pv.get("spec",{}).get("csi",{}).get("driver")
    classes=[x["metadata"]["name"] for x in listing("volumesnapshotclasses.snapshot.storage.k8s.io")
             if driver and x.get("driver")==driver]
    sc=args.snapshot_class or (classes[0] if len(classes)==1 else None)
    if not sc or sc not in classes:
        raise RuntimeError(f"Specify --snapshot-class NAME matching {driver}. Choices: {classes}")
    snap=UI+"-before-0140-"+secrets.token_hex(4)
    obj=dict(apiVersion="snapshot.storage.k8s.io/v1",kind="VolumeSnapshot",metadata=ui_meta(snap),
             spec=dict(volumeSnapshotClassName=sc,source=dict(persistentVolumeClaimName=UI_PVC)))
    print("Snapshot class:",sc,"for",UI_PVC)
    create(obj,True)
    def change(replicas,new,preview=False):
        latest=ui_get("deployment",UI)
        if latest["metadata"]["uid"]!=dep["metadata"]["uid"]:
            raise RuntimeError("WebUI deployment changed identity.")
        ops=[dict(op="test",path="/metadata/uid",value=dep["metadata"]["uid"]),
             dict(op="test",path="/metadata/generation",value=latest["metadata"]["generation"]),
             dict(op="test",path="/spec/replicas",value=1 if preview or replicas==0 else 0),
             dict(op="test",path="/spec/template/spec/containers/0/image",value=old),
             dict(op="replace",path="/spec/replicas",value=replicas)]
        if new:
            ops.append(dict(op="replace",path="/spec/template/spec/containers/0/image",value=UI_IMAGE))
        print(oc("patch","deployment",UI,"--type=json","-p",json.dumps(ops),
                 *(["--dry-run=server"] if preview else [])))
    change(1,True,True)
    print("Server preview passed. Only WebUI will stop during the snapshot and update.")
    if args.dry_run:
        return
    change(0,False)
    try:
        for _ in range(120):
            if not any(v.get("persistentVolumeClaim",{}).get("claimName")==UI_PVC
                       for p in listing("pods") for v in p["spec"].get("volumes",[])):
                break
            time.sleep(2)
        else:
            raise RuntimeError("WebUI data still mounted by a pod.")
        create(obj)
        print("Retain snapshot",snap,"for recovery.",flush=True)
        for _ in range(180):
            status=get("volumesnapshot.snapshot.storage.k8s.io",snap).get("status",{})
            if status.get("readyToUse") is True and status.get("boundVolumeSnapshotContentName"):
                break
            if status.get("error"):
                raise RuntimeError("Snapshot error: "+str(status["error"]))
            time.sleep(5)
        else:
            raise RuntimeError("Snapshot timed out.")
        if ui_get("pvc",UI_PVC)["metadata"]["uid"]!=pvc["metadata"]["uid"]:
            raise RuntimeError("UI claim was replaced. Check the deployment.")
        print("Snapshot Ready. Starting WebUI v0.14.0.",flush=True)
        change(1,True)
    except (Exception,KeyboardInterrupt):
        # Only resume an unchanged, scaled-down old image. Never downgrade a migrated DB.
        live=ui_get("deployment",UI)
        if (live and live["spec"]["replicas"]==0 and
                ui_get("pvc",UI_PVC)["metadata"]["uid"]==pvc["metadata"]["uid"]):
            change(1,False)
        raise
    print(oc("rollout","status","deployment/"+UI,"--timeout=25m",timeout=1560))
    print(oc("exec","-i","deployment/"+UI,"-c",UI,"--","python3","-",data=UI_CHECK,timeout=210))


def service(uid, gid, dtype, context, open_webui=False):
    predictor = podspec(uid, gid, True)
    c = predictor["containers"][0]
    c["env"] += [dict(name="MODEL_DTYPE",value=dtype),dict(name="MODEL_CONTEXT",value=str(context))]
    if open_webui:
        c["command"][2]=with_tools(c["command"][2])
        c["env"].append(secret_env("MISTRAL_API_KEY",API_SECRET,"api-key"))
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
    if args.open_webui:
        print("WebUI storage class",ui_class(args.webui_storage_class))
    create(service(uid,gid,args.dtype,args.context,args.open_webui), True)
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
    if args.open_webui:
        ui_class(args.webui_storage_class)
        ensure_secret(API_SECRET,["api-key"],allow_new=not ui_get("pvc",UI_PVC)
                      and not ui_get("deployment",UI))
    elif ui_get("deployment",UI):
        raise RuntimeError("Dedicated WebUI exists. Use serve --open-webui to keep its API key.")
    obj = service(uid,gid,args.dtype,args.context,args.open_webui)
    create(obj,True)
    create(obj)
    print("Waiting for readiness. Run status in another terminal.",flush=True)
    oc("wait","--for=condition=Ready","--timeout=25m",ISVC+"/"+NAME,timeout=1560)
    ask(QUESTION)
    if args.open_webui:
        install_webui(args)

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

def verify_running(wanted, svc_uid, pvc_uid, expected_command=None):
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
            _,_,container,limit = context_slot(p["spec"])
            state.append(f"{name} limit={limit} {wait_reason(p) or p['status'].get('phase','Pending')}")
            if limit==wanted and (expected_command is None or container["command"][2]==expected_command):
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
    changes=("enable-tools","disable-tools","upgrade-webui")
    parser.add_argument("command",choices=["stage","serve","deploy","resize","status","ask","stop","webui",
                                            "test-tools",*changes])
    parser.add_argument("--snapshot-class",help="VolumeSnapshotClass for upgrade-webui with multiple CSI choices")
    parser.add_argument("question",nargs="?",default=QUESTION)
    parser.add_argument("--server",default=SERVER,help="Expected URL of already logged-in cluster")
    parser.add_argument("--storage-class",help="RWX filesystem, default is the sole CephFS class")
    parser.add_argument("--open-webui",action="store_true",
                        help="With deploy or serve, also create a dedicated Open WebUI and HTTPS Route")
    parser.add_argument("--webui-storage-class",help=f"RWO filesystem class for WebUI data (default {UI_SC})")
    parser.add_argument("--allow-image-pull",action="store_true",help="IfNotPresent on downloader only")
    parser.add_argument("--dtype",choices=["bfloat16","float16"])
    parser.add_argument(
        "--context", type=context_size,
        help=f"Total input and output tokens, 2048..{LAB_CAP}. "
             f"Default {DEFAULT_CONTEXT} for deploy and serve. Required for resize.",
    )
    parser.add_argument("--dry-run",action="store_true",help="Server preview for resize, enable-tools, disable-tools or upgrade-webui")
    args = parser.parse_args()
    if args.snapshot_class and args.command!="upgrade-webui":
        parser.error("--snapshot-class applies only to upgrade-webui")
    if args.command in (*changes,"test-tools") and (args.question!=QUESTION or args.context is not None
            or args.allow_image_pull or args.dtype or args.storage_class):
        parser.error("This command preserves model settings and storage.")
    if args.open_webui and args.command not in ("deploy","serve"):
        parser.error("--open-webui applies to deploy or serve only")
    if args.webui_storage_class and not (args.open_webui or args.command=="webui"):
        parser.error("--webui-storage-class requires --open-webui or the webui command")
    if args.command=="webui" and (args.question!=QUESTION or args.context is not None or
            args.allow_image_pull or args.dtype or args.storage_class):
        parser.error("webui retries only the UI step. Use --server and optionally --webui-storage-class.")
    if args.command=="resize":
        if args.question!=QUESTION:
            parser.error("Use resize --context NUMBER")
        if args.context is None:
            parser.error(f"resize requires an explicit --context, e.g. resize --context {DEFAULT_CONTEXT}")
        if args.storage_class or args.allow_image_pull or args.dtype is not None:
            parser.error("resize preserves the existing storage, dtype and image")
    elif args.dry_run and args.command not in changes:
        parser.error("--dry-run requires resize, enable-tools, disable-tools or upgrade-webui")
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
    if args.command=="upgrade-webui":
        upgrade_ui(args)
        return
    if args.command in ("enable-tools","disable-tools","test-tools"):
        tool_mode(args)
        return
    if args.command=="webui":
        install_webui(args)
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
        print("Weights and staging record retained. Any dedicated WebUI remains deployed.")
if __name__=="__main__":
    try:
        main()
    except (OSError,RuntimeError,KeyError,ValueError,subprocess.SubprocessError) as e:
        sys.exit("Error: "+str(e))
