#!/usr/bin/env bash
# Run on the oc management host. Requires pods/exec on the running predictor.
# Does not apply any resources or modify the PVC. Downloads only the pinned
# tekken.json (~14.8 MB) inside a temporary directory on the pod's /demo tmpfs.
set -euo pipefail
namespace=mistral-nemo-instruct-2407
context=$(oc config current-context)
expected=${R9700_SERVER:-https://api.ocp4.localdomain:6443}
actual=$(oc --context "$context" whoami --show-server)
if [[ "$actual" != "$expected" ]]; then
  echo "Check current cluster. Expected $expected, found $actual" >&2
  exit 1
fi
pod=$(oc --context "$context" get pods -n "$namespace" \
  -l "serving.kserve.io/inferenceservice=$namespace" -o json |
  jq -er '[.items[] | select(.metadata.deletionTimestamp==null)
          | select(any(.status.conditions[]?; .type=="Ready" and .status=="True"))
          | select(any(.spec.containers[]?; .name=="kserve-container"))]
          | if length==1 then .[0].metadata.name else error("Expected one ready Mistral predictor") end')
echo "Checking $namespace / $pod on $actual"
oc --context "$context" exec -i -n "$namespace" "$pod" -c kserve-container -- /bin/bash -ec '
  cd /demo
  export HOME=/demo HF_HOME=/demo/hf HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
  export PYTHONDONTWRITEBYTECODE=1 HF_HUB_DISABLE_TELEMETRY=1 TOKENIZERS_PARALLELISM=false OMP_NUM_THREADS=1
  exec "$(cat /demo/python)" -u -
' <<'CHECK'
import hashlib, json, os, tempfile, urllib.request, urllib.error, urllib.parse
from pathlib import Path
rev = "04d8a90549d23fc6bd7f642064003592df51e9b3"
sha = "eccd1665d2e477697c33cb7f0daa6f6dfefc57a0a6bceb66d4be52952f827516"
model = "mistral-nemo-instruct-2407"
dest = Path("/weights") / rev
if os.environ.get("MODEL_REV") != rev or (dest/".verified").read_text().strip() != rev:
    raise SystemExit("INCONCLUSIVE. Predictor revision does not match the pinned NeMo model.")
try:
    import transformers
    from transformers import AutoTokenizer
    from mistral_common.tokens.tokenizers.mistral import MistralTokenizer
except ImportError as exc:
    raise SystemExit(f"INCONCLUSIVE. Predictor lacks the required tokenizer dependency: {exc}")
samples = [
    "What is the capital of France? Answer in one sentence.",
    "'The'", "We're testing GPT-4.", "HelloWorld", "XMLHttpRequest",
    "R9700 GPUQueueDepth=1234567890", "OpenShiftAI", "ABCdefXYZ", "12345678901234567890",
    "2026-12-13 09:34:59", "v1beta1", "don't I'll wasn't", "Café et e\u0301cole",
    "foo\n\n  bar\tqux", "cluster.local/\n", "kubectl get pods -A",
    "def getGPUCount(nodeID):\n    return 1234\n", "HTTPServer42", "GPU: 30 GiB  🚀"
]
def split_patterns(node):
    # Inspect only Split pre-tokenizers, not unrelated regexes in decoders or normalizers.
    if isinstance(node, dict):
        if node.get("type") == "Split":
            pattern = node.get("pattern")
            if isinstance(pattern,dict) and isinstance(pattern.get("Regex"),str):
                yield pattern["Regex"]
        for child in node.values():
            yield from split_patterns(child)
    elif isinstance(node,list):
        for child in node:
            yield from split_patterns(child)

def pattern_report(official, raw, variants):
    for label, state in zip(("PVC tokenizer.json","flag_off","flag_on"), (raw,*variants)):
        patterns = list(split_patterns(state))
        if len(patterns)!=1 or not isinstance(official,str) or not official:
            print(label, "single regex comparison unavailable.")
        else:
            print(label, "regex text equals pinned Tekken:", patterns[0]==official)
    print("These are local patterns. Live token IDs are compared separately.")

def compare(rows):
    live_bad = sum(live != ref for _,ref,live,_,_ in rows)
    off_bad = sum(off != ref for _,ref,_,off,_ in rows)
    on_bad = sum(on != ref for _,ref,_,_,on in rows)
    changed = sum(off != on for _,_,_,off,on in rows)
    print(f"Raw prompts checked: {len(rows)}. Flag changed {changed}.")
    print(f"Mismatch counts versus official Tekken: live={live_bad} flag_off={off_bad} flag_on={on_bad}")
    for s, ref, live, off, on in [r for r in rows if r[1]!=r[2] or r[3]!=r[4]][:4]:
        print(repr(s), "matches reference:", "live",live==ref,"off",off==ref,"on",on==ref)
    if not changed and not live_bad:
        print("PASS. The live server matched official Tekken on all tested raw prompts.")
        print("KEEP. The flag changed no final token IDs on this sample. No serving change indicated.")
    elif not live_bad:
        print("KEEP. The live server matches Tekken on every sample. Leave serving unchanged.")
    elif not on_bad and off_bad and all(live==off for _,_,live,off,_ in rows):
        print("FIX CANDIDATE. The live server matches flag-off. Flag-on matches Tekken. Test the correction in the serving path before rollout.")
    else:
        print("INVESTIGATE. The results do not isolate the regex as the cause. Leave serving unchanged.")
def main():
    print("Transformers", transformers.__version__, "revision", rev)
    url = f"https://huggingface.co/mistralai/Mistral-Nemo-Instruct-2407/resolve/{rev}/tekken.json"
    with tempfile.TemporaryDirectory(prefix="nemo-check-",dir="/demo") as tmp:
        with urllib.request.urlopen(url,timeout=90) as response:
            data = response.read(20000001)
        if hashlib.sha256(data).hexdigest() != sha:
            raise ValueError("Reference SHA-256 mismatch. No comparison performed.")
        official = json.loads(data).get("config",{}).get("pattern")
        filename = Path(tmp)/"tekken.json"
        filename.write_bytes(data)
        del data
        reference = MistralTokenizer.from_file(str(filename)).instruct_tokenizer.tokenizer
        expected = [reference.encode(s, bos=False, eos=False) for s in samples]
        del reference
    print("Verified pinned reference tokenizer.")
    variants = []
    states, splits = [], []
    raw = json.loads((dest / "tokenizer.json").read_bytes()).get("pre_tokenizer")
    for flag in (False, True):
        tok = AutoTokenizer.from_pretrained(str(dest),local_files_only=True,fix_mistral_regex=flag)
        variants.append([tok.encode(s,add_special_tokens=False) for s in samples])
        try:
            backend = tok.backend_tokenizer
            state = json.loads(backend.to_str()).get("pre_tokenizer")
            pieces = [backend.pre_tokenizer.pre_tokenize_str(txt) for txt in samples]
        except Exception as exc:
            print("Optional local split inspection unavailable:",type(exc).__name__)
            state, pieces = None, None
        states.append(state)
        splits.append(pieces)
        del tok
    pattern_report(official,raw,states)
    if all(x is not None for x in splits):
        print("Raw prompts with different local pre-tokenizer splits:",sum(a!=b for a,b in zip(*splits)))
    key = Path("/demo/key").read_text().strip()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    rows = []
    for i, s in enumerate(samples):
        request = urllib.request.Request("http://127.0.0.1:8080/tokenize",
            data=json.dumps({"model":model,"prompt":s,"add_special_tokens":False}).encode(),
            headers={"Content-Type":"application/json","Authorization":"Bearer "+key})
        with opener.open(request, timeout=30) as response:
            live = json.load(response)["tokens"]
        if not isinstance(live,list) or not live or any(type(x)!=int for x in live):
            raise ValueError("Unexpected /tokenize response format")
        rows.append((s,expected[i],live,variants[0][i],variants[1][i]))
    compare(rows)
try:
    main()
except urllib.error.HTTPError as exc:
    raise SystemExit(f"INCONCLUSIVE. HTTP {exc.code} from {urllib.parse.urlsplit(exc.url).hostname}.")
except Exception as exc:
    raise SystemExit(f"INCONCLUSIVE. {type(exc).__name__}: {str(exc).split('?')[0][:240]}")
CHECK
