#!/usr/bin/env python3
"""Render optional infrastructure for two unused, dedicated NVIDIA Ethernet PFs.
Read node and NAD names from lab.json and print manifests without contacting the cluster.
"""
import argparse
import json
import re
from lab import configuration

p=argparse.ArgumentParser(description=__doc__)
p.add_argument("--config", default="lab.json", help="customer lab configuration")
p.add_argument("--client-pf",required=True,help="unused physical function PCI address on the client node")
p.add_argument("--server-pf",required=True,help="unused physical function PCI address on the server node")
p.add_argument("--vlan",type=int,required=True,help="fabric VLAN ID, 0 only for untagged access")
p.add_argument("--operator-namespace",required=True,help="namespace of the SR-IOV Network Operator responsible for these PFs")
a=p.parse_args()
if not 0 <= a.vlan <= 4094:
    p.error("invalid VLAN")
c = configuration(a.config)
items=[]
for name,node,pci in [("client",c["nodes"][0],a.client_pf),("server",c["nodes"][1],a.server_pf)]:
    if not re.fullmatch(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]",pci):
        p.error("expected a full PCI address such as 0000:41:00.1")
    items.append({"apiVersion":"sriovnetwork.openshift.io/v1","kind":"SriovNetworkNodePolicy",
                  "metadata":{"name":"roce-poc-"+name,"namespace":a.operator_namespace},"spec":{
                  "resourceName":"rocevmpoc","numVfs":1,"deviceType":"vfio-pci","isRdma":False,
                  "nodeSelector":{"kubernetes.io/hostname":node},
                  "nicSelector":{"vendor":"15b3","rootDevices":[pci.lower()]}}})
items.append({"apiVersion":"sriovnetwork.openshift.io/v1","kind":"SriovNetwork",
              "metadata":{"name":c["nad"],"namespace":a.operator_namespace},
              "spec":{"networkNamespace":c["nad_namespace"],"resourceName":"rocevmpoc","vlan":a.vlan,"ipam":"{}"}})
print(json.dumps({"apiVersion":"v1","kind":"List","items":items},indent=2))
