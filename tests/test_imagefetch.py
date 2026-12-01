"""imagefetch: registry → docker-archive against a fake registry (token auth, index, redirects, digests)."""
import gzip
import hashlib
import http.server
import io
import json
import sys
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from superbuildtiger.imagefetch import FetchError, RegistryClient, fetch_to_archive, parse_ref, verify_archive  # noqa: E402


def layer(content: bytes) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        ti = tarfile.TarInfo("hello.txt")
        ti.size = len(content)
        tf.addfile(ti, io.BytesIO(content))
    return gzip.compress(raw.getvalue())


def sha(b: bytes) -> str:
    return "sha256:" + hashlib.sha256(b).hexdigest()


class FakeRegistry:
    """/v2/<repo>/manifests/<ref>, /v2/<repo>/blobs/<digest> (302 → blob server), /token."""

    def __init__(self, corrupt=False):
        self.blobs, self.manifests = {}, {}
        self.auth_seen_on_blob_host = []
        self.corrupt = corrupt
        shared = layer(b"base")
        for repo, arch_layers in (("library/nginx", {"amd64": [shared, layer(b"nginx-amd64")], "arm64": [layer(b"x")]}),
                                  ("kube/apiserver", {"amd64": [shared, layer(b"api")]})):
            idx = []
            for arch, layers in arch_layers.items():
                cfg = json.dumps({"architecture": arch, "os": "linux",
                                  "rootfs": {"type": "layers", "diff_ids": [sha(gzip.decompress(l)) for l in layers]}}).encode()
                for b in [cfg] + layers:
                    self.blobs[sha(b)] = b
                man = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                                  "config": {"digest": sha(cfg), "size": len(cfg)},
                                  "layers": [{"digest": sha(l), "size": len(l)} for l in layers]}).encode()
                self.manifests[(repo, sha(man))] = man
                idx.append({"digest": sha(man), "platform": {"os": "linux", "architecture": arch}})
            index = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": idx}).encode()
            self.manifests[(repo, "1.0")] = index
        reg = self

        class Blob(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                reg.auth_seen_on_blob_host.append(self.headers.get("Authorization"))
                b = reg.blobs.get(self.path.lstrip("/"))
                if reg.corrupt:
                    b = b"corrupted"
                self.send_response(200)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def log_message(self, *a):
                pass

        self.blob_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Blob)

        class Reg(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith("/token"):
                    body = json.dumps({"token": "T0K"}).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.headers.get("Authorization") != "Bearer T0K":
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", f'Bearer realm="http://127.0.0.1:{reg.port}/token",service="fake"')
                    self.end_headers()
                    return
                parts = self.path.split("/")
                kind = parts.index("manifests") if "manifests" in parts else parts.index("blobs")
                repo, ref = "/".join(parts[2:kind]), parts[kind + 1]
                if parts[kind] == "blobs":
                    self.send_response(307)
                    self.send_header("Location", f"http://127.0.0.1:{reg.blob_srv.server_address[1]}/{ref}")
                    self.end_headers()
                    return
                body = reg.manifests.get((repo, ref))
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", json.loads(body).get("mediaType", ""))
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Reg)
        self.port = self.srv.server_address[1]
        for s in (self.srv, self.blob_srv):
            threading.Thread(target=s.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.blob_srv.shutdown()


class TestImageFetch(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_parse_ref(self):
        self.assertEqual(parse_ref("nginx:1.27-alpine"), ("docker.io", "library/nginx", "1.27-alpine", "docker.io/library/nginx:1.27-alpine"))
        self.assertEqual(parse_ref("docker.io/flannel/flannel:v0.26"), ("docker.io", "flannel/flannel", "v0.26", "docker.io/flannel/flannel:v0.26"))
        self.assertEqual(parse_ref("registry.k8s.io/pause:3.10")[3], "registry.k8s.io/pause:3.10")
        self.assertEqual(parse_ref("localhost:5000/a/b:1")[:3], ("localhost:5000", "a/b", "1"))

    def test_fetch_multi_image_archive(self):
        reg = FakeRegistry()
        self.addCleanup(reg.close)
        host = f"127.0.0.1:{reg.port}"
        out = self.tmp / "imgs.tar.gz"
        info = fetch_to_archive([f"{host}/library/nginx:1.0", f"{host}/kube/apiserver:1.0"], out, "amd64", self.tmp / "cache",
                                client=RegistryClient(scheme="http", tries=2), gzip_level=1)
        self.assertEqual([i["name"] for i in info], [f"{host}/library/nginx:1.0", f"{host}/kube/apiserver:1.0"])
        self.assertEqual(verify_archive(out), [])
        with tarfile.open(out, "r:gz") as tf:
            m = json.loads(tf.extractfile("manifest.json").read())
            names = tf.getnames()
        self.assertEqual(m[0]["RepoTags"], [f"{host}/library/nginx:1.0"])
        self.assertEqual(len([n for n in names if n.startswith("blobs/sha256/") and len(n) > 20]), 5)  # shared layer once
        self.assertTrue(all(a is None for a in reg.auth_seen_on_blob_host), "token leaked to blob host")

    def test_wrong_arch_and_corrupt_blob_fail(self):
        reg = FakeRegistry()
        self.addCleanup(reg.close)
        host = f"127.0.0.1:{reg.port}"
        with self.assertRaises(FetchError):
            fetch_to_archive([f"{host}/kube/apiserver:1.0"], self.tmp / "a.tar", "arm64", self.tmp / "c1",
                             client=RegistryClient(scheme="http", tries=1))
        bad = FakeRegistry(corrupt=True)
        self.addCleanup(bad.close)
        with self.assertRaises(FetchError):
            fetch_to_archive([f"127.0.0.1:{bad.port}/library/nginx:1.0"], self.tmp / "b.tar", "amd64", self.tmp / "c2",
                             client=RegistryClient(scheme="http", tries=1))

    def test_verify_detects_missing_blobs_and_short_names(self):
        p = self.tmp / "broken.tar"
        with tarfile.open(p, "w") as tf:
            body = json.dumps([{"Config": "blobs/sha256/aa", "RepoTags": ["nginx:1"], "Layers": ["blobs/sha256/bb"]}]).encode()
            ti = tarfile.TarInfo("manifest.json")
            ti.size = len(body)
            tf.addfile(ti, io.BytesIO(body))
        probs = verify_archive(p)
        self.assertTrue(any("missing" in x for x in probs) and any("fully qualified" in x for x in probs), probs)


if __name__ == "__main__":
    unittest.main()
