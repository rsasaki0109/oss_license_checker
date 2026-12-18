"""Inspect a GitHub-hosted Python project from PyPI metadata (runs in the browser via Pyodide).

The repository's dependency declarations are read from raw.githubusercontent.com and versions
are chosen from PyPI's JSON API. No package is installed or executed. The selected metadata is
written as synthetic ``.dist-info`` directories so that the CLI's own ``collect`` and renderers
produce the result. Version selection is a simplified estimate (highest compatible release, no
backtracking); a lock file or a real installation can differ.
"""

import asyncio
import contextlib
import importlib
import re
import sys
import tomllib
from pathlib import Path

from packaging import markers
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

PLATFORMS = {
    "linux": {"sys_platform": "linux", "platform_system": "Linux", "os_name": "posix", "platform_machine": "x86_64"},
    "macos": {"sys_platform": "darwin", "platform_system": "Darwin", "os_name": "posix", "platform_machine": "arm64"},
    "windows": {"sys_platform": "win32", "platform_system": "Windows", "os_name": "nt", "platform_machine": "AMD64"},
}
PYTHON_VERSIONS = ("3.11", "3.12", "3.13", "3.14")
GITHUB_URL = re.compile(
    r"(?:https?://)?(?:www\.)?github\.com/(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/(?P<repo>[A-Za-z0-9._-]+?)"
    r"(?:\.git)?(?:/(?:tree|blob)/(?P<ref>[^/?#]+)(?:/(?P<path>[^?#]*?))?)?/?(?:[?#].*)?"
)
SHORT_FORM = re.compile(r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/(?P<repo>[A-Za-z0-9._-]+)")
MAX_PACKAGES = 400
MAX_INCLUDE_DEPTH = 5


class CheckError(ValueError):
    """A problem to show to the person, in Japanese."""


def target_environment(platform="linux", python="3.12"):
    if platform not in PLATFORMS or python not in PYTHON_VERSIONS:
        raise CheckError(f"未対応の対象環境です: {platform} / Python {python}")
    full = f"{python}.0"
    return {"implementation_name": "cpython", "implementation_version": full, "platform_python_implementation": "CPython",
            "platform_release": "", "platform_version": "", "python_full_version": full, "python_version": python,
            **PLATFORMS[platform]}


@contextlib.contextmanager
def marker_environment(environment):
    """Evaluate markers (including the CLI's own traversal) for the target, not the browser."""
    original = markers.default_environment
    markers.default_environment = lambda: dict(environment)
    try:
        yield
    finally:
        markers.default_environment = original


def parse_github_url(text):
    text = (text or "").strip()
    match = GITHUB_URL.fullmatch(text) or SHORT_FORM.fullmatch(text)
    if not match:
        raise CheckError("GitHubリポジトリのURLを入力してください（例: https://github.com/psf/requests）")
    groups = match.groupdict()
    path = (groups.get("path") or "").strip("/")
    if any(part in {"", ".", ".."} for part in path.split("/")) and path:
        raise CheckError("URLのパスを解釈できません")
    return {"owner": groups["owner"], "repo": groups["repo"], "ref": groups.get("ref") or "HEAD", "path": path}


def raw_url(location, path):
    return f"https://raw.githubusercontent.com/{location['owner']}/{location['repo']}/{location['ref']}/{path}"


def join_path(*parts):
    return "/".join(part.strip("/") for part in parts if part and part.strip("/"))


def evaluate_marker(requirement, environment, extra=""):
    return requirement.marker is None or requirement.marker.evaluate({**environment, "extra": extra})


def header_value(value):
    """Fold a metadata value so that embedded newlines cannot start new header fields."""
    lines = str(value).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n        ".join(line.rstrip() for line in lines).strip()


class Fetcher:
    """Wraps an async ``fetch(url) -> (status, text)`` callable with caching and a concurrency limit."""

    def __init__(self, fetch, limit=8, progress=None):
        self._fetch, self._cache, self._limit, self._progress = fetch, {}, asyncio.Semaphore(limit), progress

    async def text(self, url):
        if url not in self._cache:
            async with self._limit:
                self._cache[url] = await self._fetch(url)
            if self._progress is not None:
                self._progress(len(self._cache))
        status, body = self._cache[url]
        if status == 0:
            raise CheckError(f"ネットワークエラーで取得できませんでした: {url}")
        if status == 429:
            raise CheckError(f"アクセスが集中しているため取得できませんでした。少し待って再実行してください: {url}")
        return status, body

    async def json(self, url):
        import json
        status, body = await self.text(url)
        if status == 404:
            return None
        if status != 200:
            raise CheckError(f"取得に失敗しました（HTTP {status}）: {url}")
        return json.loads(body)


def project_info(document, location_label):
    """Static [project] metadata from pyproject.toml, as a package description."""
    project = document.get("project")
    if not isinstance(project, dict) or not project.get("name"):
        return None
    dynamic = set(project.get("dynamic") or [])
    if "dependencies" in dynamic:
        return None
    license_expression, license_text, notes = "", "", []
    value = project.get("license")
    if isinstance(value, str):
        license_expression = value
    elif isinstance(value, dict) and isinstance(value.get("text"), str):
        license_text = value["text"]
    elif isinstance(value, dict) and value.get("file"):
        notes.append(f"{location_label} のライセンスはファイル指定（{value['file']}）のため、メタデータから判定できません")
    requires = [str(item) for item in project.get("dependencies") or []]
    optional = project.get("optional-dependencies") or {}
    for extra, items in optional.items():
        for item in items or []:
            try:
                requirement = Requirement(item)
            except InvalidRequirement as exc:
                raise CheckError(f"pyproject.toml の依存指定を解釈できません: {item}") from exc
            condition = f'extra == "{extra}"'
            requirement.marker = markers.Marker(f"({requirement.marker}) and {condition}" if requirement.marker else condition)
            requires.append(str(requirement))
    return {"name": project["name"], "version": str(project.get("version") or "dynamic"),
            "license_expression": license_expression, "license": license_text,
            "classifiers": [c for c in project.get("classifiers") or [] if isinstance(c, str)],
            "requires_dist": requires, "provides_extra": list(optional), "notes": notes}


async def read_requirements(fetcher, location, path, environment, notes, depth=0):
    status, body = await fetcher.text(raw_url(location, path))
    if status == 404:
        if depth:
            notes.append(f"{path} が見つからないため読み込みませんでした")
        return None
    if status != 200:
        raise CheckError(f"{path} の取得に失敗しました（HTTP {status}）")
    requirements = []
    lines = body.replace("\\\n", " ").splitlines()
    for raw in lines:
        line = re.sub(r"(^|\s)#.*$", "", raw).strip()
        if not line:
            continue
        include = re.match(r"(?:-r|--requirement)(?:\s+|=)(\S+)$", line)
        if include:
            if depth >= MAX_INCLUDE_DEPTH:
                notes.append(f"{include.group(1)} は入れ子が深すぎるため読み込みませんでした")
                continue
            child = join_path(path.rpartition("/")[0], include.group(1))
            requirements.extend(await read_requirements(fetcher, location, child, environment, notes, depth + 1) or [])
            continue
        if line.startswith("-"):
            notes.append(f"{path}: オプション行は無視しました: {line[:80]}")
            continue
        line = re.split(r"\s+--", line)[0].strip()
        try:
            requirement = Requirement(line)
        except InvalidRequirement:
            notes.append(f"{path}: 解釈できない行を無視しました: {line[:80]}")
            continue
        if evaluate_marker(requirement, environment):
            requirement.marker = None
            requirements.append(requirement)
    return requirements


def choose_version(project, specifier, python_version):
    candidates = []
    for text, files in (project.get("releases") or {}).items():
        try:
            version = Version(text)
        except InvalidVersion:
            continue
        usable = [f for f in files or [] if not f.get("yanked")]
        if not usable:
            continue
        python_ok = False
        for file in usable:
            try:
                if not file.get("requires_python") or SpecifierSet(file["requires_python"]).contains(python_version, prereleases=True):
                    python_ok = True
                    break
            except InvalidSpecifier:
                python_ok = True
                break
        if python_ok:
            candidates.append(version)
    # Like pip: prefer final releases, and use a pre-release only when nothing else matches.
    matching = list(specifier.filter(candidates, prereleases=False)) or list(specifier.filter(candidates, prereleases=True))
    return str(max(matching)) if matching else None


class Resolver:
    def __init__(self, fetcher, environment, local=None):
        self.fetcher, self.environment = fetcher, environment
        self.python_version = environment["python_full_version"]
        self.local = {canonicalize_name(info["name"]): info for info in (local or [])}
        self.chosen = {name: info["version"] for name, info in self.local.items()}
        self.infos = dict(self.local)
        self.specifiers, self.expanded, self.unresolved, self.warnings = {}, {}, {}, []

    async def project(self, name):
        return await self.fetcher.json(f"https://pypi.org/pypi/{name}/json")

    async def release(self, name, version):
        data = await self.fetcher.json(f"https://pypi.org/pypi/{name}/{version}/json")
        if data is None:
            raise CheckError(f"PyPIに {name}=={version} のメタデータがありません")
        info = data["info"]
        return {"name": info.get("name") or name, "version": version,
                "license_expression": info.get("license_expression") or "", "license": info.get("license") or "",
                "classifiers": info.get("classifiers") or [], "requires_dist": info.get("requires_dist") or [],
                "provides_extra": info.get("provides_extra") or []}

    async def resolve(self, roots):
        pending = [(requirement, "入力") for requirement in roots]
        while pending:
            names = {canonicalize_name(r.name) for r, _ in pending if not r.url} - set(self.local)
            projects = dict(zip(names, await asyncio.gather(*(self.project(n) for n in names))))
            expand = []
            for requirement, parent in pending:
                name = canonicalize_name(requirement.name)
                if requirement.url and name not in self.local:
                    self.unresolved[name] = f"URL指定の依存（{parent} から）は対象外です"
                    continue
                if name not in self.local:
                    if projects.get(name) is None:
                        self.unresolved[name] = f"PyPIに見つかりません（{parent} から）"
                        continue
                    self.specifiers.setdefault(name, []).append(str(requirement.specifier))
                    combined = SpecifierSet(",".join(s for s in self.specifiers[name] if s))
                    current = self.chosen.get(name)
                    if current is None or not combined.contains(current, prereleases=True):
                        version = choose_version(projects[name], combined, self.python_version)
                        if version is None:
                            self.warnings.append(f"{name} の条件 {combined or '(なし)'} を満たす版が見つかりません（{parent} から）")
                            if current is None:
                                self.unresolved[name] = "条件を満たす版がありません"
                            continue
                        if current is not None:
                            self.warnings.append(f"{name} は {current} から {version} に選び直しました（{parent} の条件 {requirement.specifier}）")
                        self.chosen[name], self.expanded[name] = version, set()
                        self.infos.pop(name, None)
                    if len(self.chosen) > MAX_PACKAGES:
                        raise CheckError(f"依存が{MAX_PACKAGES}件を超えたため中止しました")
                extras = {""} | {canonicalize_name(e) for e in requirement.extras}
                new = extras - self.expanded.setdefault(name, set())
                if new:
                    self.expanded[name] |= new
                    expand.append((name, new))
            missing = {name for name, _ in expand if name not in self.infos}
            versions = {name: self.chosen[name] for name in missing}
            for name, info in zip(versions, await asyncio.gather(*(self.release(n, v) for n, v in versions.items()))):
                self.infos[name] = info
            pending = []
            for name, extras in expand:
                for raw in self.infos[name]["requires_dist"]:
                    try:
                        child = Requirement(raw)
                    except InvalidRequirement:
                        self.warnings.append(f"{name} の依存指定を解釈できません: {raw}")
                        continue
                    if any(evaluate_marker(child, self.environment, extra) for extra in extras):
                        pending.append((child, f"{name} {self.chosen[name]}"))
        return {name: self.infos[name] for name in self.chosen if name in self.infos}


def provided_extras(info):
    extras = {canonicalize_name(e) for e in info.get("provides_extra") or []}
    for raw in info.get("requires_dist") or []:
        extras.update(canonicalize_name(m) for m in re.findall(r"""extra\s*==\s*['"]([^'"]+)['"]""", raw))
    return extras


def metadata_text(info, resolved, warnings, environment=None, active=()):
    """Synthesize METADATA keeping only edges the CLI traversal can follow.

    Edges that cannot be followed are dropped; only those the traversal would take
    (marker true for an activated extra) are reported as warnings.
    """
    lines = ["Metadata-Version: 2.4", f"Name: {header_value(info['name'])}", f"Version: {header_value(info['version'])}"]
    if info.get("license_expression"):
        lines.append(f"License-Expression: {header_value(info['license_expression'])}")
    if info.get("license"):
        lines.append(f"License: {header_value(info['license'])}")
    lines += [f"Classifier: {header_value(c)}" for c in info.get("classifiers") or []]
    lines += [f"Provides-Extra: {extra}" for extra in sorted(provided_extras(info))]
    for raw in info.get("requires_dist") or []:
        try:
            child = Requirement(raw)
        except InvalidRequirement:
            continue
        name = canonicalize_name(child.name)
        if name not in resolved:
            continue
        version = resolved[name]["version"]
        followed = environment is not None and any(evaluate_marker(child, environment, extra) for extra in active)
        if child.specifier and name not in {canonicalize_name(info["name"])}:
            try:
                if not child.specifier.contains(version, prereleases=True):
                    if followed:
                        warnings.append(f"{info['name']} の依存 {child} を {name}=={version} が満たさないため、この経路は除外しました")
                    continue
            except InvalidVersion:
                pass
        unknown = {canonicalize_name(e) for e in child.extras} - provided_extras(resolved[name])
        if unknown:
            if followed:
                warnings.append(f"{info['name']} の依存 {child} の extras {', '.join(sorted(unknown))} は {name} に存在しません")
            child.extras = set(child.extras) - unknown
        lines.append(f"Requires-Dist: {header_value(child)}")
    return "\n".join(lines) + "\n\n"


def write_site(directory, resolved, warnings, environment=None, expanded=None):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    for index, (name, info) in enumerate(resolved.items()):
        folder = directory / f"pkg{index:04d}-0.dist-info"
        folder.mkdir()
        active = (expanded or {}).get(name, set())
        (folder / "METADATA").write_text(metadata_text(info, resolved, warnings, environment, active), encoding="utf-8")
    return directory


async def discover(fetcher, location, environment, extras, source):
    """Return (roots, local package descriptions, description of the input, notes)."""
    notes = []
    base = location["path"]
    if base.endswith((".toml", ".txt", ".in")):
        candidates = [base]
    elif source == "pyproject":
        candidates = [join_path(base, "pyproject.toml")]
    elif source == "requirements":
        candidates = [join_path(base, "requirements.txt")]
    else:
        candidates = [join_path(base, "pyproject.toml"), join_path(base, "requirements.txt")]
    for path in candidates:
        if path.endswith(".toml"):
            status, body = await fetcher.text(raw_url(location, path))
            if status == 404:
                notes.append(f"{path} はありません")
                continue
            if status != 200:
                raise CheckError(f"{path} の取得に失敗しました（HTTP {status}）")
            try:
                document = tomllib.loads(body)
            except tomllib.TOMLDecodeError as exc:
                raise CheckError(f"{path} を解釈できません: {exc}") from exc
            info = project_info(document, path)
            if info is None:
                notes.append(f"{path} に静的な [project].dependencies がないため使いませんでした")
                continue
            notes += info.pop("notes")
            available = {canonicalize_name(e) for e in info["provides_extra"]}
            wanted = {canonicalize_name(e) for e in extras}
            if wanted - available:
                raise CheckError(f"存在しない extras です: {', '.join(sorted(wanted - available))}（利用可能: {', '.join(sorted(available)) or 'なし'}）")
            root = info["name"] + (f"[{','.join(sorted(wanted))}]" if wanted else "")
            return [Requirement(root)], [info], {"file": path, "kind": "pyproject", "extras": sorted(available)}, notes
        requirements = await read_requirements(fetcher, location, path, environment, notes)
        if requirements is None:
            notes.append(f"{path} はありません")
            continue
        if not requirements:
            raise CheckError(f"{path} に検査できる依存がありません")
        return requirements, [], {"file": path, "kind": "requirements", "extras": []}, notes
    raise CheckError("pyproject.toml（静的な [project]）か requirements.txt が見つかりません。"
                     "URLにサブフォルダやファイルを含めて指定できます。 " + " / ".join(notes))


async def inspect_repository(url, fetch, *, allow=(), deny=(), fail_unknown=False, platform="linux", python="3.12",
                             extras=(), source="auto", site_dir="/tmp/remote-check", progress=None):
    from oss_license_checker.cli import collect, normalize_rules, render

    location = parse_github_url(url)
    environment = target_environment(platform, python)
    allow, deny = normalize_rules([a for a in allow if a.strip()]), normalize_rules([d for d in deny if d.strip()])
    fetcher = Fetcher(fetch, progress=progress)
    roots, local, described, notes = await discover(fetcher, location, environment, extras, source)
    resolver = Resolver(fetcher, environment, local)
    resolved = await resolver.resolve(roots)
    warnings = list(resolver.warnings)
    present = [r for r in roots if canonicalize_name(r.name) in resolved]
    if not present:
        raise CheckError("PyPIで解決できる依存がありませんでした")
    directory = Path(site_dir) / f"run{len(list(Path(site_dir).glob('run*'))) if Path(site_dir).exists() else 0}"
    write_site(directory, resolved, warnings, environment, resolver.expanded)
    sys.path.insert(0, str(directory))
    importlib.invalidate_caches()
    try:
        with marker_environment(environment):
            rows, failed = collect([str(r) for r in present], allow, deny, fail_unknown, recursive=True, overrides={})
    finally:
        sys.path.remove(str(directory))
        importlib.invalidate_caches()
    repository = f"github.com/{location['owner']}/{location['repo']}"
    scope = (f"{repository} @ {location['ref']} · {described['file']} · {', '.join(str(r) for r in present)} "
             f"(including transitive dependencies; versions estimated from PyPI metadata for {platform}, Python {python})")
    policy = {"allow": allow, "deny": deny, "fail-unknown": fail_unknown}
    return {"rows": rows, "failed": failed, "scope": scope, "repository": repository, "ref": location["ref"],
            "input": described, "notes": notes, "warnings": warnings,
            "unresolved": [{"name": k, "reason": v} for k, v in sorted(resolver.unresolved.items())],
            "html": render(rows, "html", policy=policy, scope=scope),
            "markdown": render(rows, "markdown", policy=policy, scope=scope),
            "json": render(rows, "json", policy=policy, scope=scope),
            "csv": render(rows, "csv", policy=policy, scope=scope)}
