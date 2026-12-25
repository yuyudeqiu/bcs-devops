#!/usr/bin/env python3
"""Stateless pull-based image syncer for Helm-managed BCS dev clusters.

Uses only the Python 3 standard library (no kubectl/helm/docker/oras needed):
1. Reads enabled & expectedChart safety lock from the state ConfigMap.
2. Verifies the installed base Helm release chart version (if configured).
3. Downloads manifest.json from a tiny OCI/Docker scratch image via Registry v2 API.
4. Compares desired image tags against live Deployment/StatefulSet container images.
5. Strategic-merge-patches only the container image field when they differ.
"""

from __future__ import annotations

import base64
import gzip
import io
import json
import os
import re
import ssl
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.index.v1+json",
    ]
)

SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
AUTH_PARAM_RE = re.compile(r'([a-zA-Z]+)="([^"]*)"')


class _StripAuthOnCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    """Drop Authorization header when redirected to a different host (e.g. ACR -> OSS)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        old_host = urllib.parse.urlsplit(req.full_url).netloc.lower()
        new_host = urllib.parse.urlsplit(newurl).netloc.lower()
        if old_host != new_host:
            for key in list(new_req.headers.keys()):
                if key.lower() == "authorization":
                    del new_req.headers[key]
            for key in list(new_req.unredirected_hdrs.keys()):
                if key.lower() == "authorization":
                    del new_req.unredirected_hdrs[key]
        return new_req


def env_bool(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None or val == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def log(msg: str) -> None:
    print(msg, flush=True)


def parse_image_ref(image: str) -> tuple[str, str, str]:
    """Return (registry, repository, reference) from an image reference."""
    image = image.strip()
    if "@" in image:
        name_part, reference = image.rsplit("@", 1)
    else:
        last_slash = image.rfind("/")
        last_colon = image.rfind(":")
        if last_colon > last_slash:
            name_part, reference = image[:last_colon], image[last_colon + 1 :]
        else:
            name_part, reference = image, "latest"

    if "/" in name_part:
        first, rest = name_part.split("/", 1)
        if "." in first or ":" in first or first == "localhost":
            registry, repository = first, rest
        else:
            registry, repository = "registry-1.docker.io", name_part
    else:
        registry, repository = "registry-1.docker.io", f"library/{name_part}"

    return registry, repository, reference


def load_docker_auth(registry: str, path: str) -> tuple[str, str] | None:
    """Read (username, password) for registry from a dockerconfigjson file."""
    if not path or not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    auths = cfg.get("auths", {})
    for key in (registry, f"https://{registry}", f"http://{registry}"):
        entry = auths.get(key)
        if not entry:
            continue
        if entry.get("username") and entry.get("password"):
            return entry["username"], entry["password"]
        if entry.get("auth"):
            decoded = base64.b64decode(entry["auth"]).decode("utf-8")
            if ":" in decoded:
                u, p = decoded.split(":", 1)
                return u, p
    return None


def parse_www_authenticate(header: str) -> tuple[str, dict[str, str]]:
    """Parse Www-Authenticate header into (scheme, params)."""
    header = header.strip()
    if " " not in header:
        return header.lower(), {}
    scheme, rest = header.split(" ", 1)
    params = {k.lower(): v for k, v in AUTH_PARAM_RE.findall(rest)}
    return scheme.lower(), params


def make_opener(verify_tls: bool) -> urllib.request.OpenerDirector:
    ctx = ssl.create_default_context() if verify_tls else ssl._create_unverified_context()
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ctx),
        _StripAuthOnCrossHostRedirect(),
    )


def http_get_bytes(
    opener: urllib.request.OpenerDirector,
    url: str,
    headers: dict[str, str],
    timeout: int,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp_headers, resp.read()
    except urllib.error.HTTPError as e:
        resp_headers = {k.lower(): v for k, v in e.headers.items()}
        return e.code, resp_headers, e.read()


def fetch_registry_bytes(
    opener: urllib.request.OpenerDirector,
    url: str,
    headers: dict[str, str],
    auth_header: str | None,
    basic_auth: tuple[str, str] | None,
    timeout: int,
) -> tuple[bytes, str | None]:
    """GET a Registry v2 resource, handling Bearer/Basic 401 challenges automatically."""
    req_headers = dict(headers)
    if auth_header:
        req_headers["Authorization"] = auth_header

    status, resp_headers, body = http_get_bytes(opener, url, req_headers, timeout)
    if status == 200:
        return body, auth_header

    if status != 401:
        snippet = body.decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"Registry GET {url} failed with HTTP {status}: {snippet}")

    challenge = resp_headers.get("www-authenticate", "")
    scheme, params = parse_www_authenticate(challenge)
    if scheme == "basic":
        if not basic_auth:
            raise RuntimeError(f"Registry {url} requires Basic auth but no credentials provided")
        token = base64.b64encode(f"{basic_auth[0]}:{basic_auth[1]}".encode("utf-8")).decode("ascii")
        new_auth = f"Basic {token}"
    elif scheme == "bearer":
        realm = params.get("realm")
        if not realm:
            raise RuntimeError(f"Missing bearer realm in Www-Authenticate: {challenge}")
        query = {}
        if params.get("service"):
            query["service"] = params["service"]
        if params.get("scope"):
            query["scope"] = params["scope"]
        token_url = f"{realm}?{urllib.parse.urlencode(query)}" if query else realm
        tok_headers = {}
        if basic_auth:
            creds = base64.b64encode(f"{basic_auth[0]}:{basic_auth[1]}".encode("utf-8")).decode("ascii")
            tok_headers["Authorization"] = f"Basic {creds}"
        t_status, _, t_body = http_get_bytes(opener, token_url, tok_headers, timeout)
        if t_status != 200:
            snippet = t_body.decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"Token request {token_url} failed with HTTP {t_status}: {snippet}")
        tok_json = json.loads(t_body.decode("utf-8"))
        tok = tok_json.get("token") or tok_json.get("access_token")
        if not tok:
            raise RuntimeError("Token response did not contain token/access_token")
        new_auth = f"Bearer {tok}"
    else:
        raise RuntimeError(f"Unsupported registry auth challenge: {challenge}")

    req_headers["Authorization"] = new_auth
    status, _, body = http_get_bytes(opener, url, req_headers, timeout)
    if status != 200:
        snippet = body.decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"Registry GET {url} failed after auth with HTTP {status}: {snippet}")
    return body, new_auth


def extract_manifest_json(blob: bytes) -> dict[str, Any]:
    """Extract manifest.json from a JSON blob, tar blob, or tar.gz layer blob."""
    stripped = blob.lstrip()
    if stripped.startswith(b"{"):
        return json.loads(blob.decode("utf-8"))

    raw = blob
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)

    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
        members = [m for m in tf.getmembers() if m.isfile()]
        preferred = None
        for m in members:
            base = os.path.basename(m.name)
            if base == "manifest.json":
                preferred = m
                break
        if preferred is None:
            for m in members:
                if m.name.endswith(".json"):
                    preferred = m
                    break
        if preferred is None:
            raise RuntimeError(f"No JSON file found inside manifest layer: {[m.name for m in members]}")
        extracted = tf.extractfile(preferred)
        if extracted is None:
            raise RuntimeError(f"Failed to read {preferred.name} from manifest layer")
        return json.loads(extracted.read().decode("utf-8"))


def pull_deploy_manifest(
    image: str,
    docker_config_path: str,
    verify_tls: bool,
    timeout: int,
) -> dict[str, Any]:
    registry, repository, reference = parse_image_ref(image)
    basic_auth = load_docker_auth(registry, docker_config_path)
    opener = make_opener(verify_tls)
    base_url = f"https://{registry}/v2/{repository}"
    auth_header: str | None = None

    manifest_bytes, auth_header = fetch_registry_bytes(
        opener,
        f"{base_url}/manifests/{reference}",
        {"Accept": MANIFEST_ACCEPT},
        auth_header,
        basic_auth,
        timeout,
    )
    manifest_obj = json.loads(manifest_bytes.decode("utf-8"))

    # Resolve manifest list / OCI index if present.
    if "manifests" in manifest_obj and "layers" not in manifest_obj:
        entries = manifest_obj["manifests"]
        chosen = None
        for entry in entries:
            plat = entry.get("platform") or {}
            if plat.get("os") == "linux" and plat.get("architecture") == "amd64":
                chosen = entry
                break
        if chosen is None:
            for entry in entries:
                plat = entry.get("platform") or {}
                if plat.get("architecture") != "unknown":
                    chosen = entry
                    break
        if chosen is None:
            raise RuntimeError(f"No usable manifest found in index for {image}")
        sub_digest = chosen["digest"]
        sub_bytes, auth_header = fetch_registry_bytes(
            opener,
            f"{base_url}/manifests/{sub_digest}",
            {"Accept": MANIFEST_ACCEPT},
            auth_header,
            basic_auth,
            timeout,
        )
        manifest_obj = json.loads(sub_bytes.decode("utf-8"))

    layers = manifest_obj.get("layers") or []
    if not layers:
        raise RuntimeError(f"Manifest image {image} contains no layers")

    layer_digest = layers[-1]["digest"]
    blob, _ = fetch_registry_bytes(
        opener,
        f"{base_url}/blobs/{layer_digest}",
        {},
        auth_header,
        basic_auth,
        timeout,
    )
    return extract_manifest_json(blob)


def decode_helm_release(b64_secret_data: str) -> dict[str, Any]:
    """Decode Helm v3 Secret data['release'] (double base64 + gzip + JSON)."""
    inner_b64 = base64.b64decode(b64_secret_data)
    gz_bytes = base64.b64decode(inner_b64)
    return json.loads(gzip.decompress(gz_bytes).decode("utf-8"))


class KubeClient:
    """Minimal in-cluster Kubernetes REST client using Python stdlib only."""

    def __init__(self, timeout: int = 15) -> None:
        host = os.environ["KUBERNETES_SERVICE_HOST"]
        port = os.environ.get("KUBERNETES_SERVICE_PORT_HTTPS") or os.environ["KUBERNETES_SERVICE_PORT"]
        self.base_url = f"https://{host}:{port}"
        with open(os.path.join(SA_DIR, "token"), "r", encoding="utf-8") as f:
            self.token = f.read().strip()
        self.ssl_ctx = ssl.create_default_context(cafile=os.path.join(SA_DIR, "ca.crt"))
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        content_type: str = "application/json",
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = content_type
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, context=self.ssl_ctx, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")[:400]
            raise RuntimeError(f"K8s {method} {path} failed with HTTP {e.code}: {err_body}") from e


def get_deployed_helm_chart(kube: KubeClient, namespace: str, release_name: str) -> str | None:
    """Return '<chart>-<version>' for the currently deployed Helm v3 release."""
    selector = urllib.parse.quote(f"owner=helm,name={release_name},status=deployed", safe="")
    res = kube.request("GET", f"/api/v1/namespaces/{namespace}/secrets?labelSelector={selector}")
    items = res.get("items") or []
    if not items:
        return None

    def rel_version(item: dict[str, Any]) -> int:
        try:
            return int(item.get("metadata", {}).get("labels", {}).get("version", "0"))
        except ValueError:
            return 0

    latest = max(items, key=rel_version)
    encoded = (latest.get("data") or {}).get("release", "")
    if not encoded:
        return None
    rel = decode_helm_release(encoded)
    meta = (rel.get("chart") or {}).get("metadata") or {}
    name = meta.get("name", "")
    version = meta.get("version", "")
    if not name or not version:
        return None
    return f"{name}-{version}"


def workload_api_path(namespace: str, kind: str, name: str) -> str:
    kind_lower = kind.lower()
    if kind_lower == "deployment":
        return f"/apis/apps/v1/namespaces/{namespace}/deployments/{name}"
    if kind_lower == "statefulset":
        return f"/apis/apps/v1/namespaces/{namespace}/statefulsets/{name}"
    raise ValueError(f"Unsupported workload kind: {kind}")


def main() -> int:
    manifest_image = os.environ.get("MANIFEST_IMAGE", "").strip()
    target_ns = os.environ.get("TARGET_NAMESPACE", "bcs-system").strip()
    state_ns = os.environ.get("STATE_NAMESPACE", target_ns).strip()
    state_cm_name = os.environ.get("STATE_CONFIGMAP", "").strip()
    base_release = os.environ.get("BASE_RELEASE_NAME", "").strip()
    targets_file = os.environ.get("TARGETS_FILE", "/app/targets.json").strip()
    docker_config = os.environ.get("DOCKER_CONFIG_JSON", "").strip()
    dry_run = env_bool("DRY_RUN", False)
    verify_tls = env_bool("REGISTRY_VERIFY_TLS", True)
    timeout = int(os.environ.get("HTTP_TIMEOUT_SECONDS", "15"))

    if not manifest_image:
        log("[error] MANIFEST_IMAGE is empty")
        return 1

    kube = KubeClient(timeout=timeout)

    # 1. Check state ConfigMap switch & base lock.
    expected_chart = ""
    if state_cm_name:
        cm = kube.request("GET", f"/api/v1/namespaces/{state_ns}/configmaps/{state_cm_name}")
        data = cm.get("data") or {}
        if str(data.get("enabled", "true")).strip().lower() not in ("1", "true", "yes", "on"):
            log(f"[skip] sync paused (ConfigMap {state_ns}/{state_cm_name} enabled={data.get('enabled')!r})")
            return 0
        expected_chart = str(data.get("expectedChart", "")).strip()

    # 2. Verify base Helm release safety lock before touching the registry or workloads.
    current_chart = None
    if base_release and expected_chart:
        current_chart = get_deployed_helm_chart(kube, target_ns, base_release)
        if current_chart != expected_chart:
            log(
                f"[skip] base release lock mismatch for {target_ns}/{base_release}: "
                f"current={current_chart!r}, expected={expected_chart!r}"
            )
            return 0
        log(f"[ok] base release lock matched: {current_chart}")

    # 3. Pull manifest.json directly from registry (stateless).
    log(f"[info] pulling manifest from {manifest_image}")
    manifest = pull_deploy_manifest(manifest_image, docker_config, verify_tls, timeout)

    # Optional secondary lock defined inside manifest.json itself.
    manifest_expected_chart = str(manifest.get("expected_chart", "")).strip()
    if base_release and manifest_expected_chart:
        if current_chart is None:
            current_chart = get_deployed_helm_chart(kube, target_ns, base_release)
        if current_chart != manifest_expected_chart:
            log(
                f"[skip] manifest expected_chart mismatch for {target_ns}/{base_release}: "
                f"current={current_chart!r}, manifest={manifest_expected_chart!r}"
            )
            return 0

    images = manifest.get("images") or {}
    if not images:
        log("[skip] manifest contains no images to sync")
        return 0

    log(
        f"[info] manifest branch={manifest.get('branch')!r} "
        f"commit={manifest.get('commit')!r} updated_at={manifest.get('updated_at')!r} "
        f"modules={sorted(images.keys())}"
    )

    with open(targets_file, "r", encoding="utf-8") as f:
        targets_map = json.load(f)

    # 4. Compare live cluster images and patch only diffs.
    updated_count = 0
    skipped_count = 0
    for module, desired_image in sorted(images.items()):
        desired_image = str(desired_image).strip()
        if not desired_image:
            continue
        entries = targets_map.get(module)
        if not entries:
            log(f"[warn] module {module!r} not found in targets.json, skipping")
            skipped_count += 1
            continue

        for entry in entries:
            kind = entry["kind"]
            name = entry["name"]
            container_name = entry["container"]
            path = workload_api_path(target_ns, kind, name)
            obj = kube.request("GET", path)
            containers = (
                ((obj.get("spec") or {}).get("template") or {}).get("spec") or {}
            ).get("containers") or []
            matched = next((c for c in containers if c.get("name") == container_name), None)
            if matched is None:
                log(f"[warn] container {container_name!r} not found in {kind}/{name}, skipping")
                skipped_count += 1
                continue

            current_image = matched.get("image", "")
            if current_image == desired_image:
                log(f"[skip] {kind}/{name} ({container_name}) already at {desired_image}")
                skipped_count += 1
                continue

            if dry_run:
                log(
                    f"[dry-run] would update {kind}/{name} ({container_name}): "
                    f"{current_image} -> {desired_image}"
                )
                updated_count += 1
                continue

            patch_body = {
                "spec": {
                    "template": {
                        "spec": {
                            "containers": [
                                {"name": container_name, "image": desired_image}
                            ]
                        }
                    }
                }
            }
            kube.request(
                "PATCH",
                path,
                body=patch_body,
                content_type="application/strategic-merge-patch+json",
            )
            log(f"[updated] {kind}/{name} ({container_name}): {current_image} -> {desired_image}")
            updated_count += 1

    log(f"[done] updated={updated_count}, skipped={skipped_count}, dry_run={dry_run}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
