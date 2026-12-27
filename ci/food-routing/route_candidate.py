"""Offline route-contract candidate. Never starts or configures a server."""
import argparse, hashlib, json, re, sys, zipfile
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

SOURCE = {
    "food-life-agent-web/vite.config.ts": "0620d6043cd00c5086a98d9ece8aa5de4906505f2cf43cf95c53254f91b69ac8",
    "food-life-agent-web/src/router/index.ts": "0d5d54f3ae8ee21fd0b48b6c1450515178016169df768cacbee0e226aa10e0d5",
    "food-life-agent-web/src/api/agent.ts": "11410af2ff37e28aef7931f7add4326affecbb0ef1197fa89120ec67a21df476",
    "food-life-agent-web/src/api/http.ts": "f9de52cdd9b88ff61a99189b89da34accc9bea059ccbfe63c3aab9b093550b11",
    "deploy/nacos/configs/food-gateway-service.yaml": "e55c923455d6ce07c0318a5c6ad8f4b0581a4cd0b8972407cddc1362faf76b78",
    "food-gateway-service/src/main/java/com/foodlife/gateway/filter/GatewayAuthFilter.java": "ab713ee70a4d337fa06bae78bcdeedb699b42351ca3cace7623b934504794bda",
    "food-gateway-service/src/main/java/com/foodlife/gateway/config/AgentRouteConfiguration.java": "e47c18d7fc8e8eaa91b5597388b673157a88b613d26d82dd74c8781b8f3d82cc",
}
PREVIEW_SHA = "3a57832503fd2d539956c5914898c303b170121c90ae0de3d69d7d083398fae5"
SPA = ("/", "/login", "/orders", "/operations/audit", "/operations/orders",
       "/operations/stock", "/operations/refunds", "/operations/messages")
# Prefixes and literal replacement match Vite for canonical paths with slash.
PROXIES = {"/api/agent/": "", "/api/": "", "/user-api/": "/api/user/",
           "/business-api/": "/api/", "/trade-api/": "/api/trade/"}
DENY = ("/internal/", "/actuator/", "/api/internal/", "/business-api/internal/")
HEADERS = (
    "Host $host", "Authorization $http_authorization",
    "X-Forwarded-For $remote_addr", "X-Forwarded-Proto $scheme", "X-Forwarded-Host $host",
    'X-User-Id ""', 'X-User-Nickname ""', 'X-User-Icon ""',
    'X-Internal-Call ""', 'X-Internal-Secret ""', 'Connection ""',
)
def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def require(ok, msg):
    if not ok:
        raise ValueError(msg)

def render():
    # Operator supplies a reviewed internal upstream group named food_gateway, a
    # verified immutable root and HTTPS server. Do not load this in preview mode.
    out = ["# CANDIDATE ONLY: include inside an approved HTTPS server.",
           "# Requires exactly one authenticated upstream group food_gateway;",
           "# no credentials, public service addresses, listen, root, or TLS here.",
           "# Immutable root, nginx -t and real staging smoke are still required."]
    def block(location, commands):
        out.append(f"location {location} {{")
        out.extend("    " + c + ";" for c in commands)
        out.append("}")
    for p in DENY:
        block("= " + p.rstrip("/"), ["return 404"])
        block("^~ " + p, ["return 404"])
    for p in ("/api", "/api/agent", "/user-api", "/business-api", "/trade-api"):
        block("= " + p, ["return 404"])
    for loc, suffix in [*PROXIES.items(), ("/health", "")]:
        commands = ["proxy_pass http://food_gateway" + suffix, "proxy_http_version 1.1",
                    *("proxy_set_header " + h for h in HEADERS),
                    "proxy_intercept_errors off", "proxy_cache off",
                    "proxy_pass_request_body on", "proxy_pass_request_headers on"]
        if loc == "/api/agent/":
            commands += ["proxy_buffering off", "proxy_read_timeout 300s", "gzip off"]
        block(("= " if loc == "/health" else "^~ ") + loc, commands)
    # Only current compiled router's paths may fall back to index, not arbitrary
    # guesses or missing API/static resources. GET/HEAD restrictions are separate:
    # application routes are not authorization decisions; gateway still authenticates APIs.
    spa = ['if ($request_method !~ ^(GET|HEAD)$) { return 405; }',
           "add_header Cache-Control no-store always", "try_files /index.html =404"]
    # nginx if block is already terminated by } (no trailing semicolon).
    # Use a simple return-only conditional, emitted by a dedicated formatter.
    def spa_block(loc):
        out.append("location " + loc + " {")
        out.append("    " + spa[0])
        out.extend("    " + c + ";" for c in spa[1:])
        out.append("}")
    for path in SPA:
        spa_block("= " + path)
        if path != "/":
            spa_block("= " + path + "/")
    spa_block("~ ^/shops/[0-9]+/?$")
    spa_block("= /index.html")
    for p in ("/assets/", "/images/"):
        block("^~ " + p, ["try_files $uri =404"])
    for p in ("/favicon.svg", "/icons.svg"):
        block("= " + p, ["try_files $uri =404"])
    block("/", ["return 404"])
    return "\n".join(out) + "\n"

def parse_locations(text):
    """Restricted parser for this generated format, NOT an nginx parser."""
    blocks = []
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("location ") and line.endswith(" {"):
            require(current is None, "nested location")
            spec = line[9:-2].split(" ", 1)
            modifier, path = spec if len(spec) == 2 else ("", spec[0])
            current = (modifier, path, [])
        elif line == "}":
            require(current is not None, "unexpected close")
            blocks.append(current)
            current = None
        else:
            require(current is not None, "unexpected directive")
            current[2].append(line)
    require(current is None, "unterminated block")
    require(len(blocks) == len({(m,p) for m,p,_ in blocks}), "duplicate location")
    return blocks

def resolve_canonical(text, target, method="GET", files=frozenset()):
    """Evaluate only canonical paths and generated directives in offline tests.
    Does not simulate encoded path normalization, redirects, TLS/auth or streams.
    """
    u = urlsplit(target)
    require(target.startswith("/") and not u.scheme and not u.netloc and not u.fragment
            and "\\" not in u.path and "%" not in u.path and "//" not in u.path
            and not ({".",".."} & set(u.path.split("/"))), "noncanonical path not modeled")
    blocks = parse_locations(text)
    p = u.path
    exact = next((b for b in blocks if b[0] == "=" and b[1] == p), None)
    prefixes = [b for b in blocks if b[0] in ("", "^~") and p.startswith(b[1])]
    require(bool(prefixes), "default missing")
    best = max(prefixes, key=lambda b: len(b[1]))
    if exact:
        match = exact
    elif best[0] == "^~":
        match = best
    else:
        match = next((b for b in blocks if b[0] == "~" and re.search(b[1], p)), best)
    _, prefix, ds = match
    proxy = next((x for x in ds if x.startswith("proxy_pass ")), None)
    if proxy:
        upstream = proxy.removeprefix("proxy_pass ").removesuffix(";")
        require(upstream.startswith("http://food_gateway"), "unexpected upstream")
        tail = upstream.removeprefix("http://food_gateway")
        dest = tail + p[len(prefix):] if tail else p
        return {"kind":"gateway", "method":method, "target":dest + ("?" + u.query if u.query else ""),
                "auth": "proxy_set_header Authorization $http_authorization;" in ds,
                "stream_unbuffered": "proxy_buffering off;" in ds}
    if "return 404;" in ds:
        return {"kind":"status", "status":404}
    if "try_files /index.html =404;" in ds:
        if method not in ("GET","HEAD"):
            return {"kind":"status", "status":405}
        return {"kind":"file","path":"/index.html"} if "/index.html" in files else {"kind":"status","status":404}
    if "try_files $uri =404;" in ds:
        return {"kind":"file","path":p} if p in files else {"kind":"status","status":404}
    raise ValueError("unmodeled directives")

class LinkReader(HTMLParser):
    def __init__(self):
        super().__init__()
        self.refs=[]
    def handle_starttag(self, tag, attrs):
        for k,v in attrs:
            if k in ("src","href") and tag in ("link","script") and v:
                self.refs.append(v)

def preview_files(path):
    require(digest(path) == PREVIEW_SHA, "not sealed preview archive")
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        require(len(names)==27 and len(set(names))==27 and "PREVIEW-ONLY.json" in names,
                "unexpected archive members")
        metadata=json.loads(z.read("PREVIEW-ONLY.json"))
        require(metadata.get("not_release_evidence") is True and metadata.get("serve_or_deploy") is False
                and metadata.get("candidate_sha") is None and metadata.get("artifact_digest") is None,
                "preview boundary missing")
        files=set()
        for name in names:
            if name == "PREVIEW-ONLY.json":
                continue
            posix = PurePosixPath(name)
            require(name.startswith("site/") and not posix.is_absolute() and ".." not in posix.parts
                    and "\\" not in name and not name.endswith("/"), "unsafe member")
            files.add("/" + name.removeprefix("site/"))
        p=LinkReader(); p.feed(z.read("site/index.html").decode("utf-8"))
        require(p.refs and all(x in files for x in p.refs), "missing or external index asset")
    return files, p.refs

def audit(root, archive):
    actual={p:digest(Path(root)/p) for p in SOURCE}
    require(actual==SOURCE,"source contract fingerprint changed; re-review required")
    files, refs=preview_files(archive)
    config=render()
    require(all(resolve_canonical(config,f,files=files)=={"kind":"file","path":f} for f in files),
            "static preview member not covered")
    require(all(resolve_canonical(config,f,files=files)["kind"]=="file" for f in refs),
            "index reference not covered")
    return {"status":"OFFLINE_ROUTE_CONTROL_PASS", "release_readiness":"UNVERIFIED",
            "candidate_sha":None,"artifact_digest":None,"deployment_permitted":False,
            "preview_archive_sha256":digest(archive),"static_paths":len(files),"index_refs":refs,
            "source_review_sha256":actual,
            "candidate_config_sha256":hashlib.sha256(config.encode()).hexdigest(),
            "not_tested":["nginx -t","actual HTTP redirects and normalization","real SSE latency",
                          "gateway auth and real business traffic","approved immutable runtime artifact",
                          "staging health","production rollout"]}
def main():
    p=argparse.ArgumentParser()
    sub=p.add_subparsers(dest="command",required=True)
    sub.add_parser("render")
    a=sub.add_parser("audit")
    a.add_argument("--root",required=True)
    a.add_argument("--preview",required=True)
    args=p.parse_args()
    if args.command=="render":
        sys.stdout.write(render())
        return 0
    try:
        print(json.dumps(audit(args.root,args.preview),ensure_ascii=False,indent=2))
    except (ValueError,OSError,zipfile.BadZipFile,KeyError) as e:
        print(json.dumps({"status":"FAIL","release_readiness":"UNVERIFIED","error":str(e)}))
        return 1
    # Intentionally not successful as a release gate: preview is never a production artifact.
    return 2
if __name__=="__main__":
    raise SystemExit(main())
