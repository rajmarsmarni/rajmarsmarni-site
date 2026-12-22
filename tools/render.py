#!/usr/bin/env python3
"""render.py   writes deploy/ from site/ and tools/site.json: the manifests that serve one website
on the k8or cluster, behind the platform's Gateway, at <domain> and www.<domain>.

Plain manifests, no templating: what is written is exactly what runs.
  00-namespace.yaml     the site's own namespace
  05-volume.yaml        (storage "volume" only) the disk that holds the pages
  10-pages-NN.yaml      (storage "archive" only) the pages as one compressed archive (tar.gz),
                        split into ConfigMaps of at most about 800 KB; a start-up container in each
                        pod unpacks it before nginx starts. For sites whose pages are too large
                        for Argo CD as plain ConfigMaps (it refuses more than 10 MB per folder)
  10-site-NN.yaml       (storage "configmaps" only) the pages, in ConfigMaps of at most about
                        800 KB each (Kubernetes allows 1 MiB); text in data, pictures in binaryData.
                        A key may not hold a slash, so "assets/site.css" is stored as
                        "assets__site.css" and put back in place in the pod.
  20-nginx.yaml         nginx's settings: page addresses, not-found page, security headers
  30-website.yaml       nginx (from the platform's mirror), its Service (and with more than one pod
                        a disruption budget); a change to any page or setting rolls the pods
  40-routes.yaml        <domain> and www.<domain> at the Gateway, on the listeners only this
                        namespace may use
  50-redirects.yaml     (only with "redirects" in site.json) each listed domain and its www name
                        answer with a permanent redirect (301) to https://<domain>, path and query
                        kept; the Gateway answers it, no pod involved

Storage:
  configmaps   the pages travel with the manifests (Argo CD applies them from Git)
  archive      the same, compressed: one tar.gz in parts, unpacked in each pod at start
  volume       the pages live on a disk in the namespace, loaded by the site's runner; for sites
               too large for ConfigMaps, or kept outside Git

Usage: python3 tools/render.py                 rewrites deploy/ (from the site's folder)
       python3 tools/render.py --check         exit 1 if deploy/ is not what site/ renders to
       python3 tools/render.py --loader        prints the pod that loads pages onto the volume
       python3 tools/render.py --list          prints the path of every page nginx serves
Options: --root DIR (the folder holding site/ and tools/site.json), --out DIR (instead of deploy/)
Author: Raj Mars Marni
"""
import base64, gzip, hashlib, io, json, os, sys, tarfile

GATEWAY = {"name": "polyclave", "namespace": "polyclave-gateway"}
IMAGE = "ghcr.io/polyclave/mirror/nginxinc/nginx-unprivileged:stable-alpine"
LIMIT = 800_000                          # bytes per ConfigMap, well under 1 MiB
PART = 560_000                           # archive bytes per ConfigMap (about 750 KB once base64)
BINARY = (".png", ".jpg", ".jpeg", ".webp", ".ico", ".gif", ".gz", ".woff", ".woff2", ".pdf", ".m4a", ".mp3", ".mp4")
CACHED = r"\.(css|js|png|jpe?g|webp|gif|svg|ico|woff2?|pdf|m4a|mp3|mp4)$"


def arg(name, default=None):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


ROOT = arg("--root", ".")
OUT = arg("--out", os.path.join(ROOT, "deploy"))
CFG = json.load(open(os.path.join(ROOT, "tools", "site.json")))
NAME, DOMAIN, NS = CFG["name"], CFG["domain"], CFG["namespace"]
STORAGE = CFG.get("storage", "configmaps")
REPLICAS = 1 if STORAGE == "volume" else CFG.get("replicas", 2)
APP = f"{NAME}-website"


def nginx_conf():
    not_found = CFG.get("notFound")
    lines = [
        "server_tokens off;",
        "# pictures, styles, scripts and documents may be kept an hour; pages are checked every time",
        "map $uri $site_cache {",
        f'  ~*{CACHED}  "public, max-age=3600";',
        '  default  "no-cache";',
        "}",
        "server {",
        "  listen 8080;",
        "  server_name _;",
        "  root /usr/share/nginx/html;",
        "  index index.html;",
        "  absolute_redirect off;",
        "",
        "  # set once here, and no add_header in any location below, so every answer carries them",
        "  add_header Cache-Control $site_cache always;",
        '  add_header X-Content-Type-Options "nosniff" always;',
        f'  add_header X-Frame-Options "{CFG.get("frame", "DENY")}" always;',
        '  add_header Referrer-Policy "strict-origin-when-cross-origin" always;',
        '  add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;',
        '  add_header Strict-Transport-Security "max-age=31536000" always;',
        f'  add_header Content-Security-Policy "{CFG["csp"]}" always;',
        "",
        '  location = /healthz { access_log off; default_type text/plain; return 200 "ok\\n"; }',
        "  location / {",
        "    try_files $uri $uri/ =404;",
        "  }",
    ]
    if not_found:
        lines += [f"  error_page 404 {not_found};", f"  location = {not_found} {{ internal; }}"]
    lines.append("}")
    return "\n".join(lines) + "\n"


def dump(docs):
    """YAML without a YAML library: every document as JSON, which is valid YAML."""
    return "".join("---\n" + json.dumps(d, indent=1, sort_keys=False) + "\n" for d in docs)


def files():
    skip_suffix = tuple(CFG.get("skipSuffix", []))
    skip_prefix = tuple(CFG.get("skipPrefix", []))
    exclude = set(CFG.get("exclude", []))
    out = []
    base = os.path.join(ROOT, "site")
    for root, _, names in os.walk(base):
        for n in sorted(names):
            rel = os.path.relpath(os.path.join(root, n), base).replace(os.sep, "/")
            if rel in exclude or (skip_suffix and rel.endswith(skip_suffix)) or (skip_prefix and rel.startswith(skip_prefix)):
                continue
            out.append(rel)
    return sorted(out)


def meta(name, **kw):
    return {"name": name, "namespace": NS, **kw}


def loader():
    """The pod that loads pages onto the volume: the same image, the disk mounted writable."""
    return {"apiVersion": "v1", "kind": "Pod", "metadata": meta(f"{NAME}-loader", labels={"app": f"{NAME}-loader"}),
            "spec": {"automountServiceAccountToken": False, "restartPolicy": "Never",
                     "securityContext": {"runAsNonRoot": True, "runAsUser": 101, "runAsGroup": 101, "fsGroup": 101,
                                         "seccompProfile": {"type": "RuntimeDefault"}},
                     "containers": [{"name": "loader", "image": IMAGE, "command": ["sleep", "3600"],
                                     "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"memory": "128Mi"}},
                                     "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
                                     "volumeMounts": [{"name": "pages", "mountPath": "/srv"}]}],
                     "volumes": [{"name": "pages", "persistentVolumeClaim": {"claimName": f"{NAME}-pages"}}]}}


def archive(names):
    """The pages as one tar.gz, the same bytes for the same pages: sorted, fixed dates and owners."""
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, compresslevel=9) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            dirs = sorted({"/".join(n.split("/")[:i]) for n in names for i in range(1, n.count("/") + 1)})
            for d in dirs:
                ti = tarfile.TarInfo(d); ti.type = tarfile.DIRTYPE; ti.mode = 0o755; ti.mtime = 0
                tar.addfile(ti)
            for rel in names:
                data = open(os.path.join(ROOT, "site", rel), "rb").read()
                ti = tarfile.TarInfo(rel); ti.size = len(data); ti.mode = 0o644; ti.mtime = 0
                tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def pages_of(texts):
    """For --check: the pages inside an archive's ConfigMaps (name and digest), not the compressed bytes,
    so a different compression library on another machine does not count as a change."""
    parts = b"".join(base64.b64decode(json.loads(d)["binaryData"]["part"])
                     for t in texts for d in t.split("---\n")[1:] if d.strip())
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(parts))) as tar:
        return sorted((m.name, hashlib.sha256(tar.extractfile(m).read()).hexdigest()) for m in tar.getmembers() if m.isfile())


def comparable(out):
    names = sorted(k for k in out if k.startswith("10-pages-"))
    other = {k: v for k, v in out.items() if not k.startswith("10-pages-")}
    return other, (pages_of([out[k] for k in names]) if names else []), names


def render():
    docs = {}
    docs["00-namespace.yaml"] = [{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NS}}]
    digest = hashlib.sha256()
    buckets = []
    for rel in files():
        raw = open(os.path.join(ROOT, "site", rel), "rb").read()
        digest.update(rel.encode() + b"\0" + raw)
        if STORAGE != "configmaps":
            continue
        key = rel.replace("/", "__")
        binary = rel.endswith(BINARY)
        value = base64.b64encode(raw).decode() if binary else raw.decode("utf-8")
        n = len(json.dumps(value)) + len(key) + 16   # its size as stored (escaped)
        if n > LIMIT:
            sys.exit(f"{rel} is too large for a ConfigMap ({n} bytes): use storage \"volume\"")
        if not buckets or buckets[-1]["size"] + n > LIMIT:
            buckets.append({"data": {}, "binaryData": {}, "items": [], "size": 0})
        b = buckets[-1]
        (b["binaryData"] if binary else b["data"])[key] = value
        b["items"].append({"key": key, "path": rel})
        b["size"] += n

    init = []
    if STORAGE == "archive":
        blob = archive(files())
        chunks = [blob[i:i + PART] for i in range(0, len(blob), PART)]
        for i, c in enumerate(chunks, 1):
            docs[f"10-pages-{i:02d}.yaml"] = [{"apiVersion": "v1", "kind": "ConfigMap", "metadata": meta(f"{NAME}-pages-{i:02d}"),
                                               "binaryData": {"part": base64.b64encode(c).decode()}}]
        buckets = chunks
        parts = {"name": "parts", "projected": {"sources": [
            {"configMap": {"name": f"{NAME}-pages-{i:02d}", "items": [{"key": "part", "path": f"{i:02d}"}]}}
            for i in range(1, len(chunks) + 1)]}}
        site_volume = {"name": "site", "emptyDir": {"sizeLimit": CFG.get("unpackedLimit", "64Mi")}}
        site_mount = {"name": "site", "mountPath": "/usr/share/nginx/html", "readOnly": True}
        init = [{"name": "unpack", "image": IMAGE,
                 "command": ["sh", "-c", "cat /parts/* | tar -xzf - -C /site && echo \"unpacked $(find /site -type f | wc -l) files\""],
                 "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"memory": "64Mi"}},
                 "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                     "capabilities": {"drop": ["ALL"]}},
                 "volumeMounts": [{"name": "parts", "mountPath": "/parts", "readOnly": True},
                                  {"name": "site", "mountPath": "/site"}]}]
    elif STORAGE == "volume":
        docs["05-volume.yaml"] = [{"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": meta(f"{NAME}-pages"),
                                   "spec": {"accessModes": ["ReadWriteOnce"], "storageClassName": "do-block-storage",
                                            "resources": {"requests": {"storage": CFG.get("volumeSize", "1Gi")}}}}]
        site_volume = {"name": "site", "persistentVolumeClaim": {"claimName": f"{NAME}-pages", "readOnly": True}}
        site_mount = {"name": "site", "mountPath": "/usr/share/nginx/html", "subPath": "live", "readOnly": True}
    if STORAGE == "configmaps":
        for i, b in enumerate(buckets, 1):
            cm = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": meta(f"{NAME}-site-{i:02d}")}
            if b["data"]:
                cm["data"] = b["data"]
            if b["binaryData"]:
                cm["binaryData"] = b["binaryData"]
            docs[f"10-site-{i:02d}.yaml"] = [cm]
        sources = [{"configMap": {"name": f"{NAME}-site-{i:02d}", "items": b["items"]}} for i, b in enumerate(buckets, 1)]
        site_volume = {"name": "site", "projected": {"sources": sources}}
        site_mount = {"name": "site", "mountPath": "/usr/share/nginx/html", "readOnly": True}

    conf = nginx_conf()
    digest.update(conf.encode())
    docs["20-nginx.yaml"] = [{"apiVersion": "v1", "kind": "ConfigMap", "metadata": meta(f"{NAME}-nginx"),
                              "data": {"default.conf": conf}}]

    labels = {"app": APP}
    pod_security = {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}}
    if STORAGE == "volume":
        pod_security.update({"runAsUser": 101, "runAsGroup": 101, "fsGroup": 101})
    deployment = {
        "apiVersion": "apps/v1", "kind": "Deployment", "metadata": meta(APP, labels=labels),
        "spec": {"replicas": REPLICAS, "selector": {"matchLabels": labels},
                 "template": {"metadata": {"labels": labels, "annotations": {"checksum/site": digest.hexdigest()}},
                              "spec": {"automountServiceAccountToken": False,
                                       "securityContext": pod_security,
                                       "containers": [{
                                           "name": "nginx", "image": IMAGE,
                                           "ports": [{"name": "http", "containerPort": 8080}],
                                           "readinessProbe": {"httpGet": {"path": "/healthz", "port": "http"}, "periodSeconds": 10},
                                           "livenessProbe": {"httpGet": {"path": "/healthz", "port": "http"}, "periodSeconds": 30},
                                           "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"memory": "64Mi"}},
                                           "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                                               "capabilities": {"drop": ["ALL"]}},
                                           "volumeMounts": [site_mount,
                                                            {"name": "nginx", "mountPath": "/etc/nginx/conf.d", "readOnly": True},
                                                            {"name": "tmp", "mountPath": "/tmp"}]}],
                                       "volumes": [site_volume,
                                                   {"name": "nginx", "configMap": {"name": f"{NAME}-nginx"}},
                                                   {"name": "tmp", "emptyDir": {}}]}}}}
    if init:
        deployment["spec"]["template"]["spec"]["initContainers"] = init
        deployment["spec"]["template"]["spec"]["volumes"].append(parts)
    if STORAGE == "volume":
        # one disk, one pod: the old pod stops before the new one starts
        deployment["spec"]["strategy"] = {"type": "Recreate"}
    docs["30-website.yaml"] = [deployment,
                               {"apiVersion": "v1", "kind": "Service", "metadata": meta(APP),
                                "spec": {"selector": labels, "ports": [{"name": "http", "port": 80, "targetPort": "http"}]}}]
    if REPLICAS > 1:
        docs["30-website.yaml"].append({"apiVersion": "policy/v1", "kind": "PodDisruptionBudget", "metadata": meta(APP),
                                        "spec": {"minAvailable": 1, "selector": {"matchLabels": labels}}})
    docs["40-routes.yaml"] = [{
        "apiVersion": "gateway.networking.k8s.io/v1", "kind": "HTTPRoute", "metadata": meta(APP),
        "spec": {"parentRefs": [{**GATEWAY, "sectionName": f"https-{NAME}"},
                                {**GATEWAY, "sectionName": f"https-{NAME}-www"}],
                 "hostnames": [DOMAIN, f"www.{DOMAIN}"],
                 "rules": [{"backendRefs": [{"name": APP, "port": 80}]}]}}]
    redirects = CFG.get("redirects", [])
    if redirects:
        docs["50-redirects.yaml"] = [{
            "apiVersion": "gateway.networking.k8s.io/v1", "kind": "HTTPRoute",
            "metadata": meta(f"{NAME}-redirect-{r.split('.')[0]}"),
            "spec": {"parentRefs": [{**GATEWAY, "sectionName": f"https-{r.split('.')[0]}"},
                                    {**GATEWAY, "sectionName": f"https-{r.split('.')[0]}-www"}],
                     "hostnames": [r, f"www.{r}"],
                     "rules": [{"filters": [{"type": "RequestRedirect",
                                             "requestRedirect": {"scheme": "https", "hostname": DOMAIN, "statusCode": 301}}]}]}}
            for r in redirects]
    head = "# Written by tools/render.py from site/ and tools/site.json; do not edit by hand.\n"
    return {name: head + dump(d) for name, d in docs.items()}, len(files()), len(buckets), digest.hexdigest()


if __name__ == "__main__":
    if "--loader" in sys.argv:
        print(dump([loader()]), end="")
        sys.exit(0)
    if "--list" in sys.argv:
        print("\n".join(files()))
        sys.exit(0)
    out, n, b, sha = render()
    where = {"configmaps": f"{b} ConfigMaps", "archive": f"a compressed archive in {b} ConfigMaps"}.get(STORAGE, "the volume")
    if "--check" in sys.argv:
        have = {f: open(os.path.join(OUT, f)).read() for f in os.listdir(OUT)} if os.path.isdir(OUT) else {}
        if comparable(have) != comparable(out):
            sys.exit(f"{OUT} is not what site/ renders to: run python3 tools/render.py and commit")
        print(f"deploy/ matches site/: {n} files in {where}")
        sys.exit(0)
    os.makedirs(OUT, exist_ok=True)
    for f in os.listdir(OUT):
        if f not in out:
            os.remove(os.path.join(OUT, f))
    for name, text in out.items():
        open(os.path.join(OUT, name), "w").write(text)
    print(f"deploy/: {n} files in {where}, {len(out)} manifests (site {sha[:12]})")
