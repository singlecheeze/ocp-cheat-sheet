#!/usr/bin/env python3
"""Offline regression checks. No oc calls, GPU, real model files or Internet required."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

launcher = Path(__file__).resolve().parents[1] / "mistral-nemo.py"
app = runpy.run_path(str(launcher))["main"].__globals__
ns, claim, stage = (app[key] for key in ("NS", "CLAIM", "STAGE"))


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.resources = {}
        self.tasks = []
        self.pod_result = "Succeeded"

    def cli(self, *args):
        with patch.dict(app, oc=self.oc), patch.object(sys, "argv", [str(launcher), *args]), \
             patch.object(subprocess, "check_output", return_value="offline"), \
             contextlib.redirect_stdout(io.StringIO()):
            app["main"]()

    def oc(self, *a, data=None, timeout=None):
        if a[0] == "whoami":
            return app["SERVER"]
        if a[0] == "get":
            if a[1] == "nodes":
                return json.dumps({"items": [{"metadata": {"name": "gpu"}, "status": {
                    "allocatable": {"amd.com/gpu": "1"}, "conditions": [{"type": "Ready", "status": "True"}]}}]})
            if a[1] == "storageclasses":
                return json.dumps({"items": [{"metadata": {"name": "test"}, "provisioner": "cephfs.csi.ceph.com"}]})
            if a[1] == "pods":
                return '{"items":[]}'
            return json.dumps(self.resources.get(a[1:3], {}))
        if a[0] == "create":
            obj = json.loads(data)
            md = obj["metadata"]
            kind = {"PersistentVolumeClaim": "pvc", "InferenceService": app["ISVC"]}.get(
                obj["kind"], obj["kind"].lower())
            if "--dry-run=server" in a:
                return "preview"
            key = (kind, md["name"])
            self.assertNotIn(key, self.resources)
            md["uid"] = kind + str(len(self.tasks))
            if kind == "namespace":
                md["annotations"]["openshift.io/sa.scc.uid-range"] = "1001210000/10000"
            if kind == "pvc":
                obj["status"] = {"phase": "Bound"}
                obj["spec"]["volumeName"] = "original"
            if kind == "pod":
                self.tasks.append(obj)
                obj["status"] = {"phase": self.pod_result}
            self.resources[key] = obj
            return "created"
        if a[0] == "delete":
            self.assertIn(a[1:3], [("pod", stage), (app["ISVC"], ns)])
            del self.resources[a[1:3]]
            return "deleted"
        if a[0] in ("wait", "logs"):
            return "ok"
        raise AssertionError(a)

    def test_install_reuse_and_verify(self):
        with patch.dict(app, ask=lambda question: None):
            with self.assertRaises(RuntimeError):
                self.cli("deploy", "--reuse-weights")
            self.assertFalse(self.resources)
            self.cli("deploy")
            self.assertNotIn(("pod", stage), self.resources)
            original = self.resources["pvc", claim]
            for cmd in [("deploy",), ("serve",), ("deploy", "--reuse-weights")]:
                self.cli("stop")
                self.cli(*cmd)
                self.assertEqual(len(self.tasks), 1)
                self.assertIs(self.resources["pvc", claim], original)
            self.cli("verify")
            self.assertEqual(len(self.tasks), 2)
            self.assertNotIn(("pod", stage), self.resources)
            spec = self.tasks[-1]["spec"]
            self.assertTrue(spec["volumes"][-1]["persistentVolumeClaim"]["readOnly"])
            self.assertTrue(spec["containers"][0]["volumeMounts"][-1]["readOnly"])
            self.assertEqual(spec["containers"][0]["command"][2], app["VERIFY_LOCAL"])

    def test_failed_task_and_wrong_claim(self):
        self.pod_result = "Failed"
        with self.assertRaisesRegex(RuntimeError, "Staging failed"):
            self.cli("deploy")
        pod = self.resources["pod", stage]
        self.assertNotIn((app["ISVC"], ns), self.resources)
        pod["metadata"]["annotations"]["r9700.lab/pvc-uid"] = "different"
        with self.assertRaisesRegex(RuntimeError, "matching staging pod"):
            self.cli("stage")
        self.assertIs(self.resources["pod", stage], pod)

    def test_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / app["REV"]
            root.mkdir()
            for name in ("config.json", "generation_config.json", "tokenizer_config.json",
                         "tokenizer.json", "special_tokens_map.json", "vocab.json", "merges.txt"):
                (root / name).write_text("{}")
            names = [f"model-{i:05}-of-00005.safetensors" for i in range(1,6)]
            index = root / "model.safetensors.index.json"
            index.write_text(json.dumps({"weight_map": dict(enumerate(names))}))
            full = app["VERIFY_LOCAL"]
            hashes = re.findall(r'"([a-f0-9]{64})"', full)
            self.assertEqual(len(hashes), 5)
            for digest, name in zip(hashes, names):
                (root / name).write_text(name)
                full = full.replace(digest, hashlib.sha256(name.encode()).hexdigest())
            quick = app["CHECK_FILES"]
            for ui in (False, True):
                command = app["service"](1, 1, "bfloat16", 24576, ui)["spec"]["predictor"]["containers"][0]["command"][2]
                self.assertTrue(command.startswith(quick))
            def run(script, success):
                code = script.replace('"/weights"', repr(folder)).replace("/usr/bin/python3", '"$PYTHON"')
                result = subprocess.run(["bash", "-c", code], capture_output=True, text=True,
                                        env=dict(os.environ, MODEL_REV=app["REV"], PYTHON=sys.executable))
                self.assertEqual(result.returncode == 0, success, result.stderr)
            run(quick, False)
            (root / ".verified").write_text("wrong")
            run(quick, False)
            (root / ".verified").write_text(app["REV"] + "\n")
            run(quick, True)
            run(full, True)
            (root / names[0]).write_bytes(b"x" * len(names[0]))
            run(full, False)
            (root / names[0]).write_bytes(b"")
            run(quick, False)
            (root / names[0]).write_text(names[0])
            index.write_text('{"weight_map": {}}')
            run(quick, False)


if __name__ == "__main__":
    unittest.main()
