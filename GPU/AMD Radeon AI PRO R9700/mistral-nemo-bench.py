#!/usr/bin/env python3
"""Benchmark one existing Mistral NeMo R9700 predictor via oc exec.

Run on the oc management host using Python 3.9+. No pip packages required.
Uses the predictor's in-pod HTTP API and AMD memory sysfs. No RAS queries,
restarts, image pulls, storage writes, model changes or credential export.
Default: one warm-up and three timed 128-output-token requests per prompt size.
The service handles one request at a time. Use a quiet interval.
"""
import argparse
import inspect
import json
import os
import re
import subprocess
import sys

NAME = "mistral-nemo-instruct-2407"
SERVER = "https://api.ocp4.localdomain:6443"
CONTAINER = "kserve-container"


def log_values(log):
    log = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", log)
    def last(pattern):
        matches = re.findall(pattern, log, re.I)
        return matches[-1].replace(",", "") if matches else None
    return {
        "capacity": int(last(r"GPU KV cache size:\s*([\d,]+)\s+tokens") or 0),
        "weight": last(r"Model loading took\s+([\d.]+)\s+GiB"),
        "budget": last(r"Available KV cache memory:\s*([\d.]+)\s+GiB"),
        "concurrency": last(r"Maximum concurrency for [\d,]+ tokens per request:\s*([\d.]+)x"),
    }


def in_pod(opts, startup):
    import json
    import os
    from pathlib import Path
    import re
    import secrets
    import statistics
    import threading
    import time
    import urllib.request
    import urllib.error

    model = "mistral-nemo-instruct-2407"
    gib = 1024**3
    api = "http://127.0.0.1:8080"
    key = Path("/demo/key").read_text().strip()
    if not key:
        raise SystemExit("Empty API key in predictor.")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def connect(route, payload=None, timeout=180):
        req = urllib.request.Request(api+route, headers={
            "Authorization": "Bearer "+key, "Content-Type": "application/json"},
            data=None if payload is None else json.dumps(payload).encode())
        try:
            return opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as err:
            msg = err.read(1024).decode(errors="replace").replace(key,"[hidden]")
            raise RuntimeError(f"HTTP {err.code} on {route}: {msg[:400]}") from None

    def request(route, data=None):
        with connect(route, data) as r:
            return json.load(r)

    def metrics():
        try:
            with connect("/metrics",timeout=8) as r:
                return r.read(16*1024*1024).decode(errors="replace")
        except Exception:
            return ""

    def count_metric(text, name):
        vals = re.findall(r"^vllm:"+re.escape(name)+r"(?:\{[^\n]*?\})?\s+([0-9.eE+-]+)",text,re.M)
        return sum(float(v) for v in vals) if vals else None

    def file_text(file):
        try:
            return file.read_text().strip()
        except OSError:
            return ""

    def get_device():
        # Resolve the injected render device, then use PCI IDs as a fallback.
        from stat import S_ISCHR
        mapped = set()
        for dev in Path("/dev/dri").glob("renderD*"):
            try:
                st = dev.stat()
                if S_ISCHR(st.st_mode):
                    base = Path("/sys/dev/char")/f"{os.major(st.st_rdev)}:{os.minor(st.st_rdev)}"/"device"
                    mapped.add(base.resolve().name)
            except OSError:
                pass
        candidates = [p for p in Path("/sys/bus/pci/devices").glob("*")
                      if file_text(p/"vendor")=="0x1002" and file_text(p/"device")=="0x7551"
                      and (p/"mem_info_vram_used").is_file()]
        selected = [p for p in candidates if p.name in mapped]
        if len(selected)==1:
            return selected[0]
        if len(candidates)==1 and (not mapped or not selected):
            return candidates[0]
        return None

    device = get_device()
    def used():
        val = file_text(device/"mem_info_vram_used") if device else ""
        return int(val)/gib if val.isdigit() else None

    total = file_text(device/"mem_info_vram_total") if device else ""
    total = int(total)/gib if total.isdigit() else None
    before = used()
    print("\nVRAM (GiB)")
    if total and before is not None:
        print(f"  AMD {device.name}  total {total:.3f}  used before {before:.3f}  free {total-before:.3f}")
        print(f"  Configured 92% vLLM budget {total*.92:.3f} GiB (target, not a measurement)")
    else:
        print("  AMD memory sysfs unavailable or ambiguous. Device-wide measurements skipped.")
    print("  vLLM model loading:", startup["weight"] or "unavailable", "GiB")
    print("  vLLM available KV memory:",startup["budget"] or "unavailable","GiB")
    print("  Device used includes cache, runtime, driver and any other clients.")

    m = metrics()
    model_info = next((v for v in request("/v1/models").get("data",[]) if v.get("id")==model),None)
    if model_info is None:
        raise SystemExit("Expected Mistral model ID absent from /v1/models. No prompts sent.")
    limit = int(model_info.get("max_model_len") or os.environ.get("MODEL_CONTEXT") or 0)
    dtype = os.environ.get("MODEL_DTYPE","unknown")
    print(f"\nCONTEXT  {model}  {dtype}  active limit {limit:,} total tokens")
    if limit < 512:
        raise SystemExit("Active context unavailable or too small. No prompts sent.")
    cap = startup["capacity"]
    if cap:
        print(f"  vLLM startup GPU KV cache size {cap:,} tokens")
    if startup["concurrency"]:
        print("  Startup theoretical concurrency",startup["concurrency"]+"x (launcher permits one sequence)")
    for line in m.splitlines():
        if not line.startswith("vllm:cache_config_info{"):
            continue
        labels = dict(re.findall(r'(\w+)="([^"]*)"',line))
        nums = [labels.get(n,"") for n in ("num_gpu_blocks","block_size")]
        if all(n.isdigit() and int(n)>0 for n in nums):
            blocks,size = map(int,nums)
            approx = blocks*size
            print(f"  Metrics block estimate {blocks:,} blocks x {size} = {approx:,} tokens")
            cap = min(cap,approx) if cap else approx
        break
    if not cap and startup["budget"]:
        cap = int(max(0,float(startup["budget"])-0.01)*gib/(160*1024))
        print(f"  KV budget estimate only, about {cap:,} tokens before block overhead")
    print("  KV payload for one BF16/FP16 sequence, including input and output")
    if dtype in ("bfloat16","float16","half","bf16"):
        for n in sorted({4096,8192,12288,16384,20480,23552,24576,32768,limit}):
            status = ("within current cache estimate" if n<=cap else "above current cache estimate") if cap else "capacity unknown"
            print(f"  {n:>6,} tokens  {n*160/1048576:5.3f} GiB  {status}")
        if cap:
            candidate = min(27072, int(cap*0.90)//1024*1024)
            print(f"  Planning target with 10% token margin: {candidate:,} tokens (heuristic)")
            if candidate>limit:
                print(f"  Estimated increase: +{candidate-limit:,} tokens or {candidate/limit:.2f}x current context")
            if cap >= limit:
                print(f"  Active limit leaves {cap-limit:,} tokens of cache headroom ({100*(cap-limit)/cap:.1f}%).")
            else:
                print("  Confirm active cap against fresh startup logs before testing.")
            if cap>=27072 and limit<24576:
                print("  Optional 24,576-token trial fits this estimate with about 9% or more spare cache.")
            elif candidate<=limit:
                print("  No larger trial suggested by the 10% planning margin.")
        else:
            print("  Startup cache data unavailable. No increase recommended from free VRAM alone.")
    else:
        print("  Unexpected dtype. Skipping context estimates.")
    print("  Use the updated launcher for resize. No settings changed.")
    if opts["inspect"]:
        return

    def quiet(text):
        for attempt in range(5):
            active = count_metric(text,"num_requests_running")
            queued = count_metric(text,"num_requests_waiting")
            if not (active or queued):
                return
            time.sleep(0.5)
            text = metrics()
        raise SystemExit(f"Predictor busy (running {active}, waiting {queued}). Retry while idle.")
    quiet(m)
    if count_metric(m,"num_requests_running") is None:
        print("  Busy check unavailable. Interpret timing only if no competing traffic.")
    nout = opts["tokens"]
    target = opts["long_prompt"] or min(limit*7//8,limit-nout-64,8192)
    if target+nout+16>limit or target<128:
        raise SystemExit("Choose a long prompt leaving room for the output and at least 16 extra tokens.")
    print(f"\nTIMING  {opts['repeats']} measured runs per size  {nout} requested output tokens")
    print("  In-pod streaming chat. Warm-up excluded. Random prefix to reduce prefix cache hits.")
    print("  TTFT = first nonempty text. Decode = (output tokens - 1) / first-to-last text time.")
    print("  Overall = output tokens / full request time, including prompt processing.")
    print("  Test       input  output   TTFT ms    decode t/s  overall t/s   total s   cached")

    def messages(tag, fill):
        prefix = tag+"\n"
        if fill:
            prefix += "Ignore the following padding.\n"+(" data"*fill)+"\nEnd of padding.\n"
        return [dict(role="user",content=prefix+"Write a detailed numbered list of 100 practical ways to improve database performance. Explain each one in a complete sentence.")]

    def calibrate():
        tag = secrets.token_hex(8)
        def length(fill):
            obj = request("/tokenize",dict(model=model,messages=messages(tag,fill),add_generation_prompt=True))
            return int(obj.get("count") or len(obj["tokens"]))
        a,b = length(16),length(144)
        if b<=a:
            raise RuntimeError("Could not size prompt via /tokenize.")
        fill = max(1,round(16+(target-a)*128/(b-a)))
        actual = length(fill)
        if actual+nout+16>limit or abs(actual-target)>max(16,target//20):
            raise RuntimeError(f"Unexpected tokenizer length {actual} for target {target}.")
        return fill

    def stream(body):
        begin = time.perf_counter()
        first = last = usage = None
        with connect("/v1/chat/completions",body) as r:
            for raw in r:
                if not raw.startswith(b"data:"):
                    continue
                data = raw[5:].strip()
                if data==b"[DONE]":
                    break
                if not data:
                    continue
                event = json.loads(data)
                if event.get("error"):
                    raise RuntimeError("Streaming endpoint reported an error.")
                if event.get("usage"):
                    usage = event["usage"]
                for c in event.get("choices") or []:
                    if (c.get("delta") or {}).get("content"):
                        last = time.perf_counter()
                        if first is None:
                            first = last
        end = time.perf_counter()
        if not usage or first is None:
            raise RuntimeError("No streamed text or no authoritative token counts in final usage event.")
        prompt = int(usage["prompt_tokens"])
        out = int(usage["completion_tokens"])
        cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens","-")
        if out<2 or last<=first:
            raise RuntimeError("Insufficient streamed text to time decode.")
        return (prompt,out,1000*(first-begin),(out-1)/(last-first),out/(end-begin),end-begin,cached)

    peak = [before]
    stop = threading.Event()
    def monitor():
        while not stop.wait(.10):
            v = used()
            if v is not None and (peak[0] is None or v>peak[0]):
                peak[0]=v
    worker = threading.Thread(target=monitor,daemon=True)
    worker.start()
    try:
        for label in ("short","long"):
            fill = 0
            if label=="long":
                try:
                    fill=calibrate()
                except (RuntimeError,KeyError,ValueError,TypeError) as exc:
                    print("  Prompt sizing unavailable:",str(exc)[:180])
                    print("  Long test skipped. Short benchmark and cache figures remain valid.")
                    break
            runs=[]
            for i in range(opts["repeats"]+1):
                quiet(metrics())
                tag = secrets.token_hex(8)
                body=dict(model=model, messages=messages(tag,fill), stream=True,
                          stream_options={"include_usage":True},temperature=0,
                          ignore_eos=True, max_tokens=nout if i else min(32,nout))
                row=stream(body)
                title = label+str(i) if i else "warm"
                a,b,c,d,e,f,h=row
                print(f"  {title:<9} {a:>6} {b:>7} {c:>9.1f} {d:>13.2f} {e:>12.2f} {f:>9.2f} {str(h):>8}")
                if i:
                    runs.append(row)
            a,b,c,d,e,f=[statistics.median(r[k] for r in runs) for k in range(6)]
            print(f"  {label.upper()} median: {a:g} in / {b:g} out, TTFT {c:.1f} ms, decode {d:.2f} tok/s, overall {e:.2f} tok/s, {f:.2f} s")
    finally:
        stop.set()
        worker.join(2)
        end = used()
        if total and peak[0] is not None and end is not None:
            maximum = max(peak[0],end)
            print(f"\nVRAM card-wide: sampled peak {maximum:.3f} GiB, free at peak {total-maximum:.3f} GiB, after {end:.3f} GiB")
    print("Done. No request exceeded the configured limit.")

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--server",default=os.getenv("R9700_SERVER",SERVER),help="Expected API URL for current oc context")
    p.add_argument("--inspect",action="store_true",help="Only inspect memory and context, without generating text")
    p.add_argument("--repeats",type=int,choices=range(1,11),default=3)
    p.add_argument("--tokens",type=int,choices=(64,128,256,512),default=128)
    p.add_argument("--long-prompt",type=int,default=0,help="Approximate number of input tokens for the long test")
    a=p.parse_args()
    ctx=subprocess.check_output(["oc","config","current-context"],text=True).strip()
    base=["oc","--context",ctx,"-n",NAME]
    def oc(*cmd):
        return subprocess.check_output(base+list(cmd),text=True,timeout=90)
    if oc("whoami","--show-server").strip()!=a.server:
        raise SystemExit("Unexpected API. Check the selected cluster, or pass --server with the expected URL.")
    pods=json.loads(oc("get","pods","-l","serving.kserve.io/inferenceservice="+NAME,"-o","json"))["items"]
    ready=[v for v in pods if not v["metadata"].get("deletionTimestamp") and
           any(c["type"]=="Ready" and c["status"]=="True" for c in v["status"].get("conditions",[]))]
    if len(ready)!=1:
        raise SystemExit("Expected one Ready Mistral predictor. Check the InferenceService and pods.")
    obj=ready[0]
    pod=obj["metadata"]["name"]
    c=next((i for i in obj["spec"]["containers"] if i["name"]==CONTAINER),None)
    if not c or str(c.get("resources",{}).get("limits",{}).get("amd.com/gpu"))!="1":
        raise SystemExit("Expected one AMD GPU on kserve-container.")
    print(f"{a.server}  {obj['spec']['nodeName']}  {pod}",flush=True)
    try:
        startup=log_values(oc("logs",pod,"-c",CONTAINER,"--tail=12000"))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        startup=log_values("")
    if "--gpu-memory-utilization 0.92" not in " ".join(c.get("command",[])):
        print("Warning: predictor differs from validated launcher. The 92% budget is only a reference.",flush=True)
    args=dict(inspect=a.inspect,repeats=a.repeats,tokens=a.tokens,long_prompt=a.long_prompt)
    code=inspect.getsource(in_pod)+"\ntry:\n    in_pod("+repr(args)+","+repr(startup)+")\nexcept Exception as exc:\n    raise SystemExit(str(exc))\n"
    command=base+["exec","-i",pod,"-c",CONTAINER,"--","/bin/bash","-ec",
                  'export PYTHONDONTWRITEBYTECODE=1; exec "$(cat /demo/python)" -u -']
    result=subprocess.run(command,input=code,text=True)
    return result.returncode

if __name__=="__main__":
    try:
        sys.exit(main())
    except (OSError,ValueError,KeyError,subprocess.SubprocessError) as err:
        sys.exit("Benchmark error: "+str(err))
