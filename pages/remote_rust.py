"""Rust (Cargo) projects: resolve dependencies from the crates.io index (its GitHub copy), licenses from crates.io.

Workspace and package manifests are read from the repository. Versions recorded in Cargo.lock are
preferred; otherwise the highest compatible release is chosen (no backtracking). Features, optional
dependencies and ``[target.'cfg(...)']`` tables are evaluated for the selected platform; dev-dependencies
are excluded. When the workspace members cannot be listed, every crates.io package in Cargo.lock is
reported instead.
"""

import asyncio
import fnmatch
import json
import re
import tomllib
from urllib.parse import quote

from remote_check import CheckError, join_path, raw_url

CRATES_IO = "crates.io"
INDEX = "https://raw.githubusercontent.com/rust-lang/crates.io-index/master"
TARGETS = {
    "linux": {"triple": "x86_64-unknown-linux-gnu", "flags": {"unix"},
              "cfg": {"target_os": {"linux"}, "target_family": {"unix"}, "target_arch": {"x86_64"}, "target_env": {"gnu"},
                      "target_vendor": {"unknown"}, "target_pointer_width": {"64"}, "target_endian": {"little"},
                      "target_has_atomic": {"8", "16", "32", "64", "ptr"}, "target_feature": {"fxsr", "sse", "sse2"},
                      "panic": {"unwind"}}},
    "macos": {"triple": "aarch64-apple-darwin", "flags": {"unix"},
              "cfg": {"target_os": {"macos"}, "target_family": {"unix"}, "target_arch": {"aarch64"}, "target_env": {""},
                      "target_vendor": {"apple"}, "target_pointer_width": {"64"}, "target_endian": {"little"},
                      "target_has_atomic": {"8", "16", "32", "64", "128", "ptr"}, "target_feature": {"neon"},
                      "panic": {"unwind"}}},
    "windows": {"triple": "x86_64-pc-windows-msvc", "flags": {"windows"},
                "cfg": {"target_os": {"windows"}, "target_family": {"windows"}, "target_arch": {"x86_64"},
                        "target_env": {"msvc"}, "target_vendor": {"pc"}, "target_pointer_width": {"64"},
                        "target_endian": {"little"}, "target_has_atomic": {"8", "16", "32", "64", "ptr"},
                        "target_feature": {"fxsr", "sse", "sse2"}, "panic": {"unwind"}}},
}
SEMVER = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?")
COMPARATOR = re.compile(r"(\^|~|=|>=|<=|>|<)?\s*v?(\d+|\*|x|X)(?:\.(\d+|\*|x|X))?(?:\.(\d+|\*|x|X))?(?:-([0-9A-Za-z.-]+))?(?:\+\S+)?")
MAX_CRATES = 600


def cfg_matches(expression, target):
    """Evaluate a Cargo target key: a target triple or ``cfg(...)``. Malformed input does not match."""
    expression = expression.strip()
    if not expression.startswith("cfg(") or not expression.endswith(")"):
        return expression == target["triple"]
    tokens = re.findall(r'"[^"]*"|[A-Za-z_][A-Za-z0-9_]*|[(),=]', expression[4:-1])
    position = 0

    def take():
        nonlocal position
        token = tokens[position]
        position += 1
        return token

    def predicate():
        name = take()
        if name in {"all", "any", "not"} and position < len(tokens) and tokens[position] == "(":
            take()
            items = []
            while tokens[position] != ")":
                items.append(predicate())
                if tokens[position] == ",":
                    take()
            take()
            if name == "not":
                return not items[0]
            return all(items) if name == "all" else any(items)
        if position < len(tokens) and tokens[position] == "=":
            take()
            return take().strip('"') in target["cfg"].get(name, set())
        return name in target["flags"]

    try:
        result = predicate()
        return result if position == len(tokens) else False
    except (IndexError, ValueError):
        return False


def parse_version(text):
    match = SEMVER.fullmatch(text.strip())
    if not match:
        return None
    pre = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in match[4].split(".")) if match[4] else None
    return int(match[1]), int(match[2]), int(match[3]), pre


def version_key(version):
    major, minor, patch, pre = version
    return (major, minor, patch, 1, ()) if pre is None else (major, minor, patch, 0, pre)


def compatibility(version):
    major, minor, patch, _ = version
    return (major,) if major else (0, minor) if minor else (0, 0, patch)


def parse_requirement(text):
    """Cargo version requirement -> list of (predicate, triple-with-prerelease or None)."""
    comparators = []
    for part in (text or "*").split(","):
        part = part.strip()
        if part in {"", "*"}:
            continue
        match = COMPARATOR.fullmatch(part)
        if not match:
            raise ValueError(f"unsupported version requirement: {text}")
        op = match[1] or "^"
        wild = lambda value: value is None or value in {"*", "x", "X"}
        if wild(match[2]):
            continue
        major = int(match[2])
        minor = None if wild(match[3]) else int(match[3])
        patch = None if minor is None or wild(match[4]) else int(match[4])
        if (match[3] and wild(match[3])) or (match[4] and wild(match[4])):
            op = "="
        pre = parse_version(f"0.0.0-{match[5]}")[3] if match[5] else None
        low = lambda a, b=0, c=0, p=None: version_key((a, b, c, p))
        at = (major, minor or 0, patch or 0, pre)
        if op == "^":
            if minor is None:
                bounds = (low(major), low(major + 1))
            elif major:
                bounds = (low(*at), low(major + 1))
            elif patch is None:
                bounds = (low(0, minor), low(0, minor + 1))
            elif minor:
                bounds = (low(*at), low(0, minor + 1))
            else:
                bounds = (low(*at), low(0, 0, patch + 1))
            check = lambda key, b=bounds: b[0] <= key < b[1]
        elif op == "~":
            bounds = (low(major), low(major + 1)) if minor is None else (low(*at), low(major, minor + 1))
            check = lambda key, b=bounds: b[0] <= key < b[1]
        elif op == "=":
            if minor is None:
                bounds = (low(major), low(major + 1))
            elif patch is None:
                bounds = (low(major, minor), low(major, minor + 1))
            else:
                exact = low(*at)
                bounds = None
            check = (lambda key, b=bounds: b[0] <= key < b[1]) if bounds else (lambda key, e=exact: key == e)
        elif op == ">":
            if minor is None:
                check = lambda key, b=low(major + 1): key >= b
            elif patch is None:
                check = lambda key, b=low(major, minor + 1): key >= b
            else:
                check = lambda key, b=low(*at): key > b
        elif op == ">=":
            check = lambda key, b=low(*at): key >= b
        elif op == "<":
            check = lambda key, b=low(*at): key < b
        else:  # <=
            if minor is None:
                check = lambda key, b=low(major + 1): key < b
            elif patch is None:
                check = lambda key, b=low(major, minor + 1): key < b
            else:
                check = lambda key, b=low(*at): key <= b
        comparators.append((check, (major, minor or 0, patch or 0) if pre else None))
    return comparators


def matches(requirement, version):
    key = version_key(version)
    if not all(check(key) for check, _ in requirement):
        return False
    # Pre-releases only match a comparator that names the same version with a pre-release.
    return version[3] is None or any(triple == version[:3] for _, triple in requirement)


def normalize_license(value):
    value = (value or "").strip()
    return re.sub(r"\s*/\s*", " OR ", value) if "/" in value and " " not in value.replace(" / ", "/") else value


def index_url(name):
    name = name.lower()
    if len(name) <= 2:
        path = f"{len(name)}/{name}"
    elif len(name) == 3:
        path = f"3/{name[0]}/{name}"
    else:
        path = f"{name[:2]}/{name[2:4]}/{name}"
    # The crates.io index's GitHub copy allows browser (CORS) reads; index.crates.io does not.
    return f"{INDEX}/{path}"


def dependency_entries(manifest):
    """Index-shaped dependency records from a Cargo.toml (dev-dependencies excluded)."""
    entries = []
    tables = [(None, manifest)] + [(target, table) for target, table in (manifest.get("target") or {}).items()
                                   if isinstance(table, dict)]
    for target, table in tables:
        for section, kind in (("dependencies", "normal"), ("build-dependencies", "build"), ("build_dependencies", "build")):
            for key, spec in (table.get(section) or {}).items():
                spec = {"version": spec} if isinstance(spec, str) else dict(spec or {})
                entries.append({"name": key, "package": spec.get("package"), "req": spec.get("version", "*"),
                                "features": list(spec.get("features") or []), "optional": bool(spec.get("optional")),
                                "default_features": spec.get("default-features", spec.get("default_features", True)),
                                "target": target, "kind": kind, "path": spec.get("path"), "git": spec.get("git"),
                                "registry": spec.get("registry"), "workspace": bool(spec.get("workspace"))})
    return entries


class Workspace:
    """Local crates read from the repository's manifests."""

    def __init__(self, fetcher, location, notes):
        self.fetcher, self.location, self.notes = fetcher, location, notes
        self.crates, self.by_path, self.root, self.root_dir = {}, {}, None, ""

    async def manifest(self, directory):
        path = join_path(directory, "Cargo.toml")
        status, body = await self.fetcher.text(raw_url(self.location, path))
        if status == 404:
            return None
        if status != 200:
            raise CheckError(f"{path} の取得に失敗しました（HTTP {status}）")
        try:
            return tomllib.loads(body)
        except tomllib.TOMLDecodeError as exc:
            raise CheckError(f"{path} を解釈できません: {exc}") from exc

    async def list_directory(self, directory):
        ref = "" if self.location["ref"] == "HEAD" else f"?ref={quote(self.location['ref'])}"
        url = (f"https://api.github.com/repos/{self.location['owner']}/{self.location['repo']}/contents"
               f"{'/' + quote(directory) if directory else ''}{ref}")
        try:
            status, body = await self.fetcher.text(url)
        except CheckError:
            return None
        if status != 200:
            return None
        return [item["name"] for item in json.loads(body) if item.get("type") == "dir"]

    async def members(self, directory, workspace):
        patterns = [p for p in workspace.get("members") or [] if isinstance(p, str)]
        excluded = {join_path(directory, p) for p in workspace.get("exclude") or []}
        result, complete = [], True
        for pattern in patterns:
            if not any(ch in pattern for ch in "*?["):
                result.append(join_path(directory, pattern))
                continue
            parent, _, leaf = pattern.rpartition("/")
            if any(ch in parent for ch in "*?["):
                self.notes.append(f"ワークスペースのメンバー指定 {pattern} は展開できません")
                complete = False
                continue
            names = await self.list_directory(join_path(directory, parent))
            if names is None:
                self.notes.append(f"ワークスペースのメンバー {pattern} をGitHub APIで一覧できませんでした")
                complete = False
                continue
            result += [join_path(directory, parent, name) for name in names if fnmatch.fnmatchcase(name, leaf)]
        return [m for m in result if m not in excluded], complete

    async def load(self, directory):
        root = await self.manifest(directory)
        if root is None:
            return None, False
        self.root, self.root_dir = root, directory
        workspace = root.get("workspace") if isinstance(root.get("workspace"), dict) else {}
        directories, complete = ([directory] if "package" in root else []), True
        if workspace:
            members, complete = await self.members(directory, workspace)
            directories += [m for m in members if m != directory]
        manifests = await asyncio.gather(*(self.manifest(d) for d in directories if d != directory))
        loaded = {directory: root} if "package" in root else {}
        loaded.update({d: m for d, m in zip([d for d in directories if d != directory], manifests)})
        for member, manifest in loaded.items():
            if manifest is None:
                self.notes.append(f"{join_path(member, 'Cargo.toml')} がないため、このメンバーは読み込みませんでした")
                complete = False
                continue
            if "package" in manifest:
                await self.add(member, manifest, workspace)
        return [name for name in self.crates], complete

    async def add(self, directory, manifest, workspace, depth=0):
        package = manifest.get("package") or {}
        name = package.get("name")
        if not name or name in self.crates:
            return name
        inherited = workspace.get("package") or {}
        value = lambda field: inherited.get(field) if isinstance(package.get(field), dict) and package[field].get("workspace") else package.get(field)
        license_value = value("license") or ""
        if not license_value and value("license-file"):
            self.notes.append(f"{name} のライセンスはファイル指定（{value('license-file')}）のため、メタデータから判定できません")
        workspace_deps = workspace.get("dependencies") or {}
        deps = []
        for entry in dependency_entries(manifest):
            if entry["workspace"]:
                base = workspace_deps.get(entry["name"])
                base = {"version": base} if isinstance(base, str) else dict(base or {})
                entry.update(package=entry["package"] or base.get("package"), req=base.get("version", "*"),
                             features=sorted(set(entry["features"]) | set(base.get("features") or [])),
                             default_features=base.get("default-features", base.get("default_features", True)),
                             path=base.get("path") and join_path(self.root_dir, base["path"]), git=base.get("git"),
                             registry=base.get("registry"))
            elif entry["path"]:
                entry["path"] = normalize_path(join_path(directory, entry["path"]))
            deps.append(entry)
        self.crates[name] = {"name": name, "version": str(value("version") or "local"), "license": license_value,
                             "deps": deps, "features": manifest.get("features") or {}, "directory": directory}
        self.by_path[directory] = name
        for entry in deps:
            if entry["path"] and entry["path"] not in self.by_path and depth < 8:
                child = await self.manifest(entry["path"])
                if child is None or "package" not in child:
                    continue
                await self.add(entry["path"], child, workspace, depth + 1)
        return name


def normalize_path(path):
    parts = []
    for part in path.split("/"):
        if part == "..":
            if parts:
                parts.pop()
        elif part and part != ".":
            parts.append(part)
    return "/".join(parts)


class Resolver:
    def __init__(self, fetcher, target, workspace, locked):
        self.fetcher, self.target, self.workspace, self.locked = fetcher, target, workspace, locked
        self.nodes, self.indexes, self.warnings, self.unresolved = {}, {}, [], {}

    async def index(self, name):
        if name not in self.indexes:
            status, body = await self.fetcher.text(index_url(name))
            if status == 404:
                self.indexes[name] = None
            elif status != 200:
                raise CheckError(f"crates.io のインデックス取得に失敗しました（HTTP {status}）: {name}")
            else:
                entries = []
                for line in body.splitlines():
                    if line.strip():
                        entry = json.loads(line)
                        version = parse_version(entry.get("vers", ""))
                        if version and not entry.get("yanked"):
                            entries.append((version, entry))
                self.indexes[name] = entries
        return self.indexes[name]

    def choose(self, name, candidates, requirements):
        matching = [c for c in candidates if all(matches(r, c[0]) for r in requirements)]
        locked = [c for c in matching if c[1]["vers"] in self.locked.get(name, ())]
        pool = locked or matching
        return max(pool, key=lambda c: version_key(c[0])) if pool else None

    async def activate(self, request):
        name, req_text, features, default, parent, kind = request
        request_local = self.workspace.crates.get(name) if kind == "local" else None
        if request_local:
            key = ("local", name)
            node = self.nodes.setdefault(key, {"name": name, "version": request_local["version"], "entry": request_local,
                                                "features": set(), "default": False, "done": None, "local": True})
        else:
            entries = self.indexes.get(name)
            if entries is None:
                self.unresolved[name] = f"crates.io に見つかりません（{parent} から）"
                return None
            try:
                requirement = parse_requirement(req_text)
            except ValueError:
                self.warnings.append(f"{name} の版指定 {req_text} を解釈できないため、最新版を使いました（{parent} から）")
                requirement = []
            existing = [n for k, n in self.nodes.items() if k[0] == name and matches(requirement, n["parsed"])]
            if existing:
                node = max(existing, key=lambda n: version_key(n["parsed"]))
            else:
                picked = self.choose(name, entries, [requirement])
                if picked is None:
                    self.unresolved[name] = f"条件 {req_text} を満たす版がありません（{parent} から）"
                    return None
                key = (name, compatibility(picked[0]))
                node = self.nodes.get(key)
                if node is None:
                    node = self.nodes[key] = {"name": name, "version": picked[1]["vers"], "parsed": picked[0],
                                              "entry": picked[1], "features": set(), "default": False, "done": None,
                                              "requirements": [], "local": False}
                else:
                    bucket = [c for c in entries if compatibility(c[0]) == key[1]]
                    repicked = self.choose(name, bucket, node["requirements"] + [requirement])
                    if repicked and repicked[1]["vers"] != node["version"]:
                        self.warnings.append(f"{name} は {node['version']} から {repicked[1]['vers']} に選び直しました（{parent} の条件 {req_text}）")
                        node.update(version=repicked[1]["vers"], parsed=repicked[0], entry=repicked[1], done=None)
                    elif repicked is None:
                        self.warnings.append(f"{name} {node['version']} は {parent} の条件 {req_text} を満たしません")
            node["requirements"].append(requirement)
        node["features"] |= set(features)
        node["default"] = node["default"] or default
        state = (frozenset(node["features"]), node["default"], node["version"])
        if node["done"] == state:
            return None
        node["done"] = state
        return node

    def expand(self, node):
        entry = node["entry"]
        features = {**(entry.get("features") or {}), **(entry.get("features2") or {})}
        deps = entry.get("deps") or []
        optional = {d["name"] for d in deps if d.get("optional")}
        explicit = {v[4:] for values in features.values() for v in values if v.startswith("dep:")}
        enabled, active, extra, weak = set(), set(), {}, []
        queue = list(node["features"]) + (["default"] if node["default"] and "default" in features else [])
        while queue:
            feature = queue.pop()
            if feature in enabled:
                continue
            enabled.add(feature)
            if feature in features:
                for value in features[feature]:
                    if value.startswith("dep:"):
                        active.add(value[4:])
                    elif "/" in value:
                        dep, sub = value.split("/", 1)
                        if dep.endswith("?"):
                            weak.append((dep[:-1], sub))
                            continue
                        active.add(dep)
                        if dep in features:
                            queue.append(dep)
                        extra.setdefault(dep, set()).add(sub)
                    else:
                        queue.append(value)
            elif feature in optional and feature not in explicit:
                active.add(feature)
        for dep, sub in weak:
            if dep in active or dep not in optional:
                extra.setdefault(dep, set()).add(sub)
        requests = []
        for dep in deps:
            if dep.get("kind") == "dev":
                continue
            if dep.get("optional") and dep["name"] not in active:
                continue
            if dep.get("target") and not cfg_matches(dep["target"], self.target):
                continue
            crate = dep.get("package") or dep["name"]
            features = set(dep.get("features") or []) | extra.get(dep["name"], set())
            default = dep.get("default_features", True)
            parent = f"{node['name']} {node['version']}"
            if node["local"] and dep.get("path"):
                local = self.workspace.by_path.get(dep["path"])
                if local:
                    requests.append((local, "*", features, default, parent, "local"))
                else:
                    self.unresolved[crate] = f"パス指定の依存 {dep['path']} を読み込めません（{parent} から）"
                continue
            if node["local"] and dep.get("git"):
                self.unresolved[crate] = f"Git指定の依存は対象外です（{parent} から）"
                continue
            if dep.get("registry") and node["local"]:
                self.unresolved[crate] = f"crates.io 以外のレジストリ（{dep['registry']}）は対象外です（{parent} から）"
                continue
            requests.append((crate, dep.get("req") or "*", features, default, parent, "registry"))
        return requests

    async def resolve(self, roots):
        pending = [(name, "*", set(), True, "ワークスペース", "local") for name in roots]
        while pending:
            names = {r[0] for r in pending if r[-1] == "registry"} - set(self.indexes)
            await asyncio.gather(*(self.index(name) for name in names))
            following = []
            for request in pending:
                node = await self.activate(request)
                if node is not None:
                    following += self.expand(node)
            if len(self.nodes) > MAX_CRATES:
                raise CheckError(f"依存が{MAX_CRATES}件を超えたため中止しました")
            pending = following
        return [n for n in self.nodes.values()]


def read_lock(body, path):
    try:
        document = tomllib.loads(body)
    except tomllib.TOMLDecodeError as exc:
        raise CheckError(f"{path} を解釈できません: {exc}") from exc
    packages = [p for p in document.get("package") or [] if isinstance(p, dict) and p.get("name") and p.get("version")]
    return packages


async def crate_license(fetcher, limit, name, version):
    async with limit:
        data = await fetcher.json(f"https://crates.io/api/v1/crates/{quote(name)}/{quote(version)}")
    return normalize_license((data or {}).get("version", {}).get("license"))


async def inspect(fetcher, location, directory, files, options, notes):
    target = TARGETS[options["platform"]]
    manifest_path = join_path(directory, "Cargo.toml")
    lock_path = join_path(directory, "Cargo.lock")
    status, lock_body = await fetcher.text(raw_url(location, lock_path))
    lock = read_lock(lock_body, lock_path) if status == 200 else []
    locked = {}
    for package in lock:
        if "crates.io-index" in (package.get("source") or "") or "index.crates.io" in (package.get("source") or ""):
            locked.setdefault(package["name"], set()).add(package["version"])
    workspace = Workspace(fetcher, location, notes)
    roots, complete = await workspace.load(directory)
    warnings, unresolved, limit = [], {}, asyncio.Semaphore(4)
    if roots and (complete or not lock):
        resolver = Resolver(fetcher, target, workspace, locked)
        nodes = await resolver.resolve(roots)
        warnings, unresolved = resolver.warnings, resolver.unresolved
        registry = [n for n in nodes if not n["local"]]
        local = [n for n in nodes if n["local"]]
        described = {"file": lock_path if lock else manifest_path, "kind": "cargo", "extras": [], "ecosystem": "rust"}
        estimate = (f"versions from Cargo.lock where recorded, otherwise the highest compatible crates.io release; "
                    f"features and cfg evaluated for {target['triple']}; dev-dependencies excluded")
        if not lock:
            notes.append("Cargo.lock がないため、版は条件を満たす最新版から推定しました")
    elif lock:
        notes.append("ワークスペースの全メンバーを読み込めないため、Cargo.lock の crates.io パッケージをすべて表示します"
                     "（開発用依存や他プラットフォーム向けの依存を含みます）")
        registry = [{"name": p["name"], "version": p["version"]} for p in lock
                    if "crates.io" in (p.get("source") or "")]
        local = [{"name": n, "version": c["version"], "entry": c} for n, c in workspace.crates.items()]
        for package in lock:
            source = package.get("source") or ""
            if source and "crates.io" not in source:
                unresolved[package["name"]] = f"crates.io 以外の取得元です: {source.split('#')[0]}"
        roots = sorted({p["name"] for p in lock if not p.get("source")} | set(workspace.crates)) or [lock_path]
        described = {"file": lock_path, "kind": "cargo-lock", "extras": [], "ecosystem": "rust"}
        estimate = "all crates.io packages recorded in Cargo.lock, including dev-dependencies and other platforms"
    else:
        if workspace.root is None:
            return None
        raise CheckError(f"{manifest_path} にパッケージが見つからず、Cargo.lock もありません")
    licenses = await asyncio.gather(*(crate_license(fetcher, limit, n["name"], n["version"]) for n in registry))
    packages = [{"name": n["name"], "version": n["version"], "license": value, "source": CRATES_IO}
                for n, value in zip(registry, licenses)]
    packages += [{"name": n["name"], "version": n["version"], "license": normalize_license(n["entry"]["license"]),
                  "source": "Cargo.toml"} for n in local]
    return {"packages": packages, "input": described, "warnings": warnings, "unresolved": unresolved,
            "roots": roots, "estimate": estimate, "coverage": "Rust crate metadata from crates.io and Cargo manifests"}
