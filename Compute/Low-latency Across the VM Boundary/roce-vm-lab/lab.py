#!/usr/bin/env python3
"""Render a two-VM lab, inspect its prerequisites, and collect a bounded proof."""
import argparse
import hashlib
import base64
import io
import ipaddress
import json
from pathlib import Path
import re
import shlex
import subprocess as sp
import sys
import tarfile
import tempfile
import time

ROOT = Path(__file__).resolve().parent
NS = "roce-vm-poc"
VMS = ("roce-client", "roce-server")
NAD = "network-attachment-definitions.k8s.cni.cncf.io"

GUEST_FILES = (
    ("src/stream_bench.hpp", "stream_bench.hpp"),
    ("src/rdma_write_demo.cpp", "rdma_write_demo.cpp"),
    ("src/ch13/rdma_pattern.hpp", "ch13/rdma_pattern.hpp"),
    ("guest-setup.sh", "setup.sh"),
)

def oc(*args):
    return json.loads(sp.check_output(["oc", *args, "-o", "json"], text=True))

def configuration(path):
    c = json.loads(Path(path).read_text())
    nodes = c["nodes"]
    if len(nodes) != 2 or nodes[0] == nodes[1]:
        raise ValueError("choose two distinct nodes")
    for name in [*nodes, c["nad_namespace"], c["nad"]]:
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", name):
            raise ValueError("invalid Kubernetes name: " + name)
    ips = [ipaddress.IPv4Interface(a) for a in c["addresses"]]
    if len(ips) != 2 or ips[0].network != ips[1].network or ips[0].ip == ips[1].ip:
        raise ValueError("supply two distinct reserved guest addresses in the same IPv4 subnet")
    for ip in ips:
        if ip.ip in (ip.network.network_address, ip.network.broadcast_address) or ip.ip.is_multicast:
            raise ValueError("use a unicast host address: " + str(ip))
    return c

def live(c):
    nad = oc("get", NAD, c["nad"], "-n", c["nad_namespace"])
    plugin = json.loads(nad["spec"]["config"])
    plugins = plugin.get("plugins", [plugin])
    sriov = [p for p in plugins if p.get("type") == "sriov"]
    if len(sriov) != 1 or any(p.get("ipam") for p in plugins):
        raise ValueError("expected an SR-IOV NAD with empty IPAM for guest-managed IPs")
    resource = nad["metadata"].get("annotations", {}).get("k8s.v1.cni.cncf.io/resourceName")
    if not resource or "/" not in resource:
        raise ValueError("NAD is missing its qualified SR-IOV resource annotation")
    print("NAD", c["nad_namespace"] + "/" + c["nad"], "resource", resource,
          "VLAN", sriov[0].get("vlan", 0))
    for name in c["nodes"]:
        node = oc("get", "node", name)
        capacity = int(node["status"]["allocatable"].get(resource, 0))
        if node["metadata"]["labels"].get("kubernetes.io/hostname") != name:
            raise ValueError("this kit expects the hostname label to equal the node name: " + name)
        if node["metadata"]["labels"].get("kubernetes.io/arch") != "amd64" or capacity < 1:
            raise ValueError(f"{name}: need amd64 and a positive capacity for {resource}")
        print(name, "allocatable VF capacity", capacity, "(includes VFs already allocated)")
    return resource

def meta(name):
    return {"name": name, "namespace": NS, "labels": {"app.kubernetes.io/part-of": NS}}

def manifests(c):
    public = Path(c["public_key"]).expanduser().read_text().strip()
    if len(public.splitlines()) != 1 or not public.startswith(("ssh-", "ecdsa-", "sk-")):
        raise ValueError("supply one OpenSSH public key")
    files = []
    for local, guest in GUEST_FILES:
        files.append({"path": "/opt/roce/" + guest, "permissions": "0755" if guest.endswith(".sh") else "0644",
                      "encoding": "b64", "content": base64.b64encode((ROOT/local).read_bytes()).decode()})
    cloud = "#cloud-config\n" + json.dumps({"users": ["default"], "ssh_authorized_keys": [public],
             "ssh_pwauth": False, "disable_root": True, "write_files": files})
    for name, node in zip(VMS, c["nodes"]):
        yield {"apiVersion": "v1", "kind": "Secret", "metadata": meta(name+"-seed"),
               "stringData": {"userdata": cloud}}
        devices = {"disks": [{"name": d, "disk": {"bus":"virtio"}} for d in ("os","seed")],
                   "interfaces": [{"name": "mgmt", "masquerade": {}}, {"name": "fabric", "sriov": {}}]}
        yield {"apiVersion":"kubevirt.io/v1", "kind":"VirtualMachine", "metadata":meta(name), "spec":{
               "runStrategy":"Manual", "template":{"metadata":{"labels":{"app.kubernetes.io/part-of":NS}},
               "spec":{"nodeSelector":{"kubernetes.io/hostname":node}, "architecture":"amd64",
                       "domain":{"cpu":{"cores":2},"resources":{"requests":{"memory":"2Gi"}},"devices":devices},
                       "networks":[{"name":"mgmt","pod":{}},{"name":"fabric","multus":{
                                   "networkName":c["nad_namespace"]+"/"+c["nad"]}}],
                       "volumes":[{"name":"os","containerDisk":{"image":c["image"]}},
                                  {"name":"seed","cloudInitNoCloud":{"secretRef":{"name":name+"-seed"}}}]}}}}

def ssh(vm, key, command):
    return ["ssh", "-T", "-o","BatchMode=yes","-o","IdentitiesOnly=yes",
            "-o","StrictHostKeyChecking=accept-new","-o","ConnectTimeout=15",
            "-o","ServerAliveInterval=10","-o","ServerAliveCountMax=2",
            "-o",f"HostKeyAlias={NS}-{vm}", "-o",f"UserKnownHostsFile={Path.cwd()/'lab_known_hosts'}",
            "-o",f"ProxyCommand=virtctl port-forward --stdio=true vmi/{vm}/{NS} 22",
            "-i",str(Path(key).expanduser()), "fedora@"+vm, command]

def validate_vms(c, resource):
    for vm, node in zip(VMS,c["nodes"]):
        vmi = oc("get","vmi",vm,"-n",NS)
        status = vmi["status"]
        if status.get("phase") != "Running" or status.get("nodeName") != node:
            raise ValueError(f"{vm} must be running on {node}")
        launchers = oc("get", "pod", "-n", NS, "-l", "kubevirt.io=virt-launcher")["items"]
        vmi_uid = vmi["metadata"]["uid"]
        pods = [
            pod for pod in launchers
            if not pod["metadata"].get("deletionTimestamp")
            and pod["status"].get("phase") == "Running"
            and pod["spec"].get("nodeName") == node
            and any(owner["uid"] == vmi_uid and owner["kind"] == "VirtualMachineInstance"
                    for owner in pod["metadata"].get("ownerReferences", []))
        ]
        if not any(int(ct.get("resources",{}).get("limits",{}).get(resource,0)) > 0
                   for p in pods for ct in p["spec"]["containers"] if ct["name"]=="compute"):
            raise ValueError(f"{vm}: could not confirm {resource} on its launcher")
        print(vm, "on", node, "using", resource)

def management_ssh_error(vm, key):
    """Return the last SSH error if the guest never becomes reachable."""
    deadline = time.monotonic() + 90
    print(f"Waiting for management SSH on {vm} (up to 90s)", flush=True)
    error = "SSH probe timed out"
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        try:
            result = sp.run(ssh(vm, key, "true"), capture_output=True, text=True,
                            timeout=max(0.1, min(18, remaining)))
            if result.returncode == 0:
                print(f"{vm}: management SSH ready", flush=True)
                return None
            error = result.stderr.strip() or f"SSH exited {result.returncode}"
            if "Host key verification failed" in error or "REMOTE HOST IDENTIFICATION HAS CHANGED" in error:
                return error
        except sp.TimeoutExpired:
            error = "SSH probe timed out"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return error
        time.sleep(min(3, remaining))
    return error

def setup(c, key):
    errors = []
    for vm in VMS:
        error = management_ssh_error(vm, key)
        if error:
            errors.append(f"{vm}: {error}")
    if errors:
        raise RuntimeError("Management SSH failed before guest setup:\n" + "\n".join(errors))
    # Refresh the cloud-init build inputs when the VMs predate this kit revision.
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w:gz") as archive:
        for local, guest in GUEST_FILES:
            archive.add(ROOT / local, arcname=guest, recursive=False)
    for i,vm in enumerate(VMS):
        peer = c["addresses"][1-i].split("/")[0]
        args = shlex.join(["sudo","-n","bash","/opt/roce/setup.sh",c["addresses"][i],peer])
        prepare = ("(sudo -n cloud-init status --wait --long </dev/null || test $? -eq 2) && "
                   "sudo -n tar --no-same-owner -xzf - -C /opt/roce && ")
        sp.run(ssh(vm, key, prepare + args), input=payload.getvalue(), check=True, timeout=1200)

def require_path(log):
    iface = re.search(r"^EXPECTED_IF=(\S+)$", log, re.M)
    path = re.search(r"^PATH hca=\S+ provider=mlx5 port=\d+ sgid_index=\d+ type=RoCEv2 netdev=(\S+)$",log,re.M)
    if not iface or not path or iface[1] != path[1]:
        raise ValueError("live QP did not confirm the configured mlx5 VF interface")

def benchmark_binary(key):
    # Build against each running guest's libraries and keep its smoke-test executable.
    payload = io.BytesIO()
    digest = hashlib.sha256()
    with tarfile.open(fileobj=payload, mode="w:gz") as archive:
        for local, guest in GUEST_FILES:
            if local.startswith("src/"):
                source = ROOT / local
                digest.update(guest.encode() + b"\0" + source.read_bytes())
                archive.add(source, arcname=guest, recursive=False)
    binary = "/opt/roce/rdma-bench-" + digest.hexdigest()[:16]
    build = f"""set -eu
test -s /run/roce-poc-netdev || {{ echo 'Run lab.py setup first' >&2; exit 1; }}
if test -x {binary}; then cat >/dev/null; exit 0; fi
dir=$(mktemp -d /opt/roce/.bench-build.XXXXXXXX)
trap 'rm -rf -- "$dir"' EXIT
cd "$dir"
tar --no-same-owner -xzf -
g++ -std=c++23 -O2 -Wall -Wextra -I. rdma_write_demo.cpp -o bench -libverbs -lrdmacm -lmlx5
mv -f bench {binary}
"""
    for vm in VMS:
        print(f"Preparing benchmark on {vm}", flush=True)
        sp.run(ssh(vm, key, "sudo -n bash -c " + shlex.quote(build)),
               input=payload.getvalue(), check=True, timeout=300)
    return binary

def byte_size(value):
    units = {"": 1, "B": 1, **{p + "B": 1000**i for i, p in enumerate("KMGT", 1)},
             **{p + "IB": 1024**i for i, p in enumerate("KMGT", 1)}}
    match = re.fullmatch(r"(\d+)([A-Za-z]*)", value)
    if not match or match[2].upper() not in units:
        raise argparse.ArgumentTypeError("use whole bytes or an integer with KB, KiB, MB, MiB, GB, GiB, TB or TiB")
    size = int(match[1]) * units[match[2].upper()]
    if not 1 <= size <= 2**64 - 1:
        raise argparse.ArgumentTypeError("byte count must be between 1 and 2^64-1")
    return size

def save_benchmark(directory, client, server, options):
    line = re.search(r"^BENCH bytes=(\d+) writes=(\d+) chunk_bytes=(\d+) depth=(\d+) peak=(\d+) "
                     r"p50_us=([\d.]+) p99_us=([\d.]+) p99_9_us=([\d.]+) active_ns=(\d+) elapsed_ns=(\d+)$",
                     client, re.M)
    if not line:
        raise ValueError("missing client benchmark metrics")
    size, count, chunk, depth, peak = map(int, line.groups()[:5])
    p50, p99, p999 = map(float, line.groups()[5:8])
    active_ns, elapsed_ns = map(int, line.groups()[8:])
    if ((size, chunk, depth) != options or count != (size + chunk - 1) // chunk
            or not 1 <= peak <= min(depth, count) or not 0 < active_ns <= elapsed_ns
            or not 0 <= p50 <= p99 <= p999
            or f"RDMA WRITE verified: {size} bytes matched" not in server.splitlines()):
        raise ValueError("invalid metrics or incomplete receiver verification")
    active_rate = size * 8 / active_ns
    verified_rate = size * 8 / elapsed_ns
    summary = {"verified_payload_bytes": size, "samples": count, "chunk_bytes": chunk,
               "last_write_bytes": (size - 1) % chunk + 1, "queue_depth": depth, "outstanding_writes": peak,
               "client_post_to_completion_us": {"p50": p50, "p99": p99, "p99.9": p999},
               "write_active_seconds": active_ns / 1e9, "write_active_Gbps": active_rate,
               "elapsed_seconds": elapsed_ns / 1e9, "verified_payload_Gbps": verified_rate}
    (directory / "benchmark.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(f"PASS: {size:,} bytes verified | {count:,} writes | p50 {p50:.3f} µs | p99 {p99:.3f} µs | p99.9 {p999:.3f} µs")
    print(f"Throughput: {active_rate:.3f} Gbit/s during writes | {verified_rate:.3f} Gbit/s including verification")
    print("Results:", directory / "benchmark.json")

def proof(c, key, benchmark=False, options=(5_000_000_000, 4096, 1), timeout=600):
    logdir = Path(tempfile.mkdtemp(prefix="roce-proof-",dir=".")).resolve()
    print("Evidence:", logdir, flush=True)
    ip = c["addresses"][1].split("/")[0]
    limit = timeout if benchmark else 70
    def cmd(role):
        return ('set -e; printf "EXPECTED_IF="; cat /run/roce-poc-netdev; '
                + shlex.join(["sudo", "-n", "timeout", str(limit), binary, role, ip]
                             + (["--benchmark", *map(str, options)] if benchmark else [])))
    srv,cli = logdir/"server.log",logdir/"client.log"
    resource = live(c)
    validate_vms(c,resource)
    binary = benchmark_binary(key) if benchmark else "/opt/roce/rdma-write"
    (logdir/"placement.json").write_text(json.dumps({"nodes":c["nodes"],"vfResource":resource,
         "addresses":c["addresses"],"nad":c["nad_namespace"]+"/"+c["nad"],
         "cluster":sp.check_output(["oc","whoami","--show-server"],text=True).strip(),
         "openshift":oc("get","clusterversion","version")["status"]["desired"]["version"]},indent=2))
    with srv.open("w") as stream:
        server = sp.Popen(ssh(VMS[1],key,cmd("server")),stdout=stream,stderr=sp.STDOUT)
        try:
            deadline=time.monotonic()+35
            while f"server: listening on {ip}:7471" not in srv.read_text(errors="replace"):
                if server.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("server failed to listen; inspect "+str(srv))
                time.sleep(.25)
            with cli.open("w") as out:
                sp.run(ssh(VMS[0],key,cmd("client")),check=True,stdout=out,stderr=sp.STDOUT,timeout=limit+15)
            if server.wait(timeout=limit+15) != 0:
                raise RuntimeError("server failed; inspect "+str(srv))
        except (RuntimeError, sp.SubprocessError):
            for log in (cli, srv):
                if log.exists():
                    print(f"{log.name}\n{log.read_text(errors='replace')}", file=sys.stderr, flush=True)
            raise
        finally:
            if server.poll() is None:
                server.kill()
                server.wait()
    client,server = cli.read_text(),srv.read_text()
    print(client,server,sep="\n")
    for log in (client,server):
        require_path(log)
    if benchmark:
        save_benchmark(logdir, client, server, options)
        return
    if "client: RDMA_WRITE completed locally" not in client or "RDMA WRITE verified: 4096 bytes matched" not in server.splitlines():
        raise ValueError("receiver validation or client completion missing")
    print("PASS: cross-node hardware RoCEv2 WRITE, 4096 bytes verified by receiver.")

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=["check","render","setup","run","benchmark","throughput"])
    p.add_argument("--config", default="lab.json")
    p.add_argument("--key", default="~/.ssh/id_ed25519",help="private key matching the configured public key")
    p.add_argument("--payload", "--payload-bytes", type=byte_size, help="total payload, e.g. 5GB (default)")
    p.add_argument("--chunk-bytes", "--chunk", type=byte_size, help="bytes per RDMA write, default 4096")
    p.add_argument("--queue-depth", type=int, help="outstanding writes, 1–256; benchmark defaults to 1, throughput to 32")
    p.add_argument("--timeout", type=int, help="benchmark deadline in seconds, default 600")
    a=p.parse_args()
    measuring = a.action in ("benchmark", "throughput")
    if not measuring and any(v is not None for v in (a.payload, a.chunk_bytes, a.queue_depth, a.timeout)):
        p.error("measurement options require the benchmark or throughput action")
    depth = (32 if a.action == "throughput" else 1) if a.queue_depth is None else a.queue_depth
    chunk = a.chunk_bytes or 4096
    if not 1 <= depth <= 256 or chunk > 64 * 1024**2:
        p.error("queue depth must be 1–256 and chunk size at most 64 MiB")
    if a.timeout is not None and a.timeout < 1:
        p.error("timeout must be a positive number of seconds")
    c=configuration(a.config)
    if a.action=="render":
        print(json.dumps({"apiVersion":"v1","kind":"List","items":list(manifests(c))},indent=2))
    elif a.action == "run" or measuring:
        proof(c, a.key, measuring, (a.payload or 5_000_000_000, chunk, depth), a.timeout or 600)
    else:
        resource=live(c)
        if a.action=="setup":
            validate_vms(c,resource)
            setup(c,a.key)

if __name__=="__main__":
    try:
        main()
    except (OSError,ValueError,KeyError,RuntimeError,sp.SubprocessError) as exc:
        sys.exit(str(exc))
