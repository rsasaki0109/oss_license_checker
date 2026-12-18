"""C++ projects: vcpkg manifests (microsoft/vcpkg ports) and Conan recipes (conan-center-index).

vcpkg: dependencies, default features, requested features and ``platform`` expressions are evaluated
for the selected platform against the latest ports in microsoft/vcpkg; host (build tool) dependencies
are excluded. Conan: requirements are read from conanfile.txt/conanfile.py and licenses from the
ConanCenter recipe; requirements declared in recipes are followed textually, so conditional ones
may be included.
"""

import asyncio
import json
import re

from remote_check import CheckError, join_path, raw_url

VCPKG_PORTS = "https://raw.githubusercontent.com/microsoft/vcpkg/master/ports"
CONAN_RECIPES = "https://raw.githubusercontent.com/conan-io/conan-center-index/master/recipes"
VCPKG_PLATFORMS = {
    "linux": {"triplet": "x64-linux", "flags": {"linux", "x64", "static"}},
    "macos": {"triplet": "arm64-osx", "flags": {"osx", "arm64", "static"}},
    "windows": {"triplet": "x64-windows", "flags": {"windows", "x64"}},
}
MAX_PORTS = 400
NAME = re.compile(r"[a-z0-9][a-z0-9._+-]*")


def platform_matches(expression, flags):
    """Evaluate a vcpkg platform expression; unparsable expressions are treated as matching."""
    tokens = re.findall(r"[A-Za-z0-9_-]+|[!&|(),]", expression or "")
    position = 0

    def peek():
        return tokens[position] if position < len(tokens) else None

    def take():
        nonlocal position
        position += 1
        return tokens[position - 1]

    def unary():
        token = take()
        if token in {"!", "not"}:
            return not unary()
        if token == "(":
            value = either()
            if take() != ")":
                raise ValueError("unclosed")
            return value
        if token in {"&", "|", ",", ")", "and", "or"}:
            raise ValueError("unexpected")
        return token in flags

    def both():
        value = unary()
        while peek() in {"&", "and"}:
            take()
            value = unary() and value
        return value

    def either():
        value = both()
        while peek() in {"|", ",", "or"}:
            take()
            value = both() or value
        return value

    if not tokens:
        return True
    try:
        value = either()
        return value if position == len(tokens) else True
    except (IndexError, ValueError):
        return True


def port_version(manifest):
    for field in ("version", "version-semver", "version-date", "version-string"):
        if manifest.get(field):
            port = manifest.get("port-version")
            return f"{manifest[field]}#{port}" if port else str(manifest[field])
    return "unknown"


def dependency_items(items, flags, host_skipped, parent):
    for item in items or []:
        if isinstance(item, str):
            yield item, set(), True
            continue
        if not isinstance(item, dict) or not item.get("name"):
            continue
        if item.get("host"):
            host_skipped.add(item["name"])
            continue
        if item.get("platform") and not platform_matches(item["platform"], flags):
            continue
        features = set()
        for feature in item.get("features") or []:
            if isinstance(feature, str):
                features.add(feature)
            elif isinstance(feature, dict) and feature.get("name") and platform_matches(feature.get("platform", ""), flags):
                features.add(feature["name"])
        yield item["name"], features, item.get("default-features", True)


async def inspect_vcpkg(fetcher, location, path, platform, notes):
    status, body = await fetcher.text(raw_url(location, path))
    if status == 404:
        return None
    if status != 200:
        raise CheckError(f"{path} の取得に失敗しました（HTTP {status}）")
    try:
        root = json.loads(body)
    except json.JSONDecodeError as exc:
        raise CheckError(f"{path} を解釈できません: {exc}") from exc
    flags = VCPKG_PLATFORMS[platform]["flags"]
    for field in ("builtin-baseline", "overrides"):
        if root.get(field):
            notes.append(f"{path} の {field} は反映せず、microsoft/vcpkg の最新ポートを参照しました")
    root_name = root.get("name") or "(vcpkg.json)"
    manifests, nodes, unresolved, warnings, host_skipped = {root_name: root}, {}, {}, [], set()

    async def manifest(name):
        if name not in manifests:
            status, text = await fetcher.text(f"{VCPKG_PORTS}/{name}/vcpkg.json")
            if status == 404:
                manifests[name] = None
            elif status != 200:
                raise CheckError(f"vcpkg ポート {name} の取得に失敗しました（HTTP {status}）")
            else:
                try:
                    manifests[name] = json.loads(text)
                except json.JSONDecodeError:
                    manifests[name] = None
                    warnings.append(f"vcpkg ポート {name} の vcpkg.json を解釈できません")
        return manifests[name]

    pending = [(root_name, set(), True, "vcpkg.json")]
    while pending:
        await asyncio.gather(*(manifest(n) for n, *_ in pending if n not in manifests and NAME.fullmatch(n)))
        following = []
        for name, features, default, parent in pending:
            data = manifests.get(name)
            if data is None:
                unresolved[name] = f"vcpkg のポートが見つかりません（{parent} から）"
                continue
            node = nodes.setdefault(name, {"features": set(), "default": False, "done": None})
            node["features"] |= features - {"core"}
            node["default"] = node["default"] or (default and "core" not in features)
            state = (frozenset(node["features"]), node["default"])
            if node["done"] == state:
                continue
            node["done"] = state
            enabled, queue = set(), list(node["features"])
            if node["default"]:
                for item in data.get("default-features") or []:
                    if isinstance(item, str):
                        queue.append(item)
                    elif isinstance(item, dict) and platform_matches(item.get("platform", ""), flags):
                        queue.append(item.get("name"))
            items = list(data.get("dependencies") or [])
            port_features = data.get("features") or {}
            while queue:
                feature = queue.pop()
                if not feature or feature in enabled or feature not in port_features:
                    continue
                enabled.add(feature)
                items += port_features[feature].get("dependencies") or []
            label = f"{name} {port_version(data)}"
            for dep, dep_features, dep_default in dependency_items(items, flags, host_skipped, label):
                if dep == name:
                    queue_features = dep_features - enabled
                    if queue_features:
                        following.append((name, dep_features, dep_default, label))
                    continue
                following.append((dep, dep_features, dep_default, label))
        if len(nodes) > MAX_PORTS:
            raise CheckError(f"依存が{MAX_PORTS}件を超えたため中止しました")
        pending = following
    if host_skipped:
        notes.append("ビルド用ツール（host 依存）は配布物に含まれないため除外しました: " + ", ".join(sorted(host_skipped)))
    packages = []
    for name in nodes:
        data = manifests[name]
        packages.append({"name": data.get("name") or name, "version": port_version(data) if data is not root else str(root.get("version") or root.get("version-string") or "local"),
                         "license": data.get("license") or "", "source": "vcpkg.json" if data is root else "vcpkg port"})
    if not root.get("license") and root_name in nodes:
        notes.append(f"{path} に license がないため、プロジェクト自身のライセンスは不明として表示しています")
    return {"packages": packages, "warnings": warnings, "unresolved": unresolved, "roots": [root_name],
            "input": {"file": path, "kind": "vcpkg", "extras": [], "ecosystem": "vcpkg"},
            "estimate": f"latest microsoft/vcpkg ports; features and platform expressions evaluated for "
                        f"{VCPKG_PLATFORMS[platform]['triplet']}; host dependencies excluded",
            "coverage": "C++ package metadata from vcpkg port manifests"}


STRING = re.compile(r"""[fbru]{0,2}("([^"\\]|\\.)*"|'([^'\\]|\\.)*')""")


def string_literals(text):
    for match in STRING.finditer(text):
        raw = match.group(0)
        prefix = raw[: len(raw) - len(match.group(1))].lower()
        value = match.group(1)[1:-1]
        if "f" in prefix and "{" in value:
            yield None
        else:
            yield value


def closing(text, start):
    """Index just past the bracket that closes the one at ``start``."""
    depth, quote, index = 0, None, start
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return len(text)


def conan_requirements(text, filename, warnings):
    """References from [requires] / ``requires`` / ``self.requires(...)``; tool and test requirements are excluded."""
    references = []
    if filename.endswith(".txt"):
        section = None
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip()
            elif line and section == "requires":
                references.append(line)
        return references
    for match in re.finditer(r"(?<![\w.])(self\.requires\s*\(|requires\s*=\s*)", text):
        start = match.end()
        while start < len(text) and text[start] in " \t":
            start += 1
        if match.group(1).startswith("self."):
            segment = text[match.end() - 1:closing(text, match.end() - 1)]
            values = list(string_literals(segment))[:1]
        elif start < len(text) and text[start] in "([":
            values = list(string_literals(text[start:closing(text, start)]))
        else:
            values = list(string_literals(text[start:text.find("\n", start) if "\n" in text[start:] else len(text)]))[:1]
        for value in values:
            if value is None:
                warnings.append(f"{filename}: 変数を含む requires は読み取れません")
            elif "/" in value:
                references.append(value)
    return references


def parse_reference(reference):
    reference = reference.split("#", 1)[0].split("@", 1)[0].strip()
    name, _, version = reference.partition("/")
    return name.strip().lower(), version.strip()


def loose_key(version):
    return tuple((0, int(p), "") if p.isdigit() else (-1, 0, p) for p in re.split(r"[.\-+]", version) if p)


def conan_range_matches(spec, version):
    conditions = spec.strip("[]").split(",")[0].split()
    key = loose_key(version)
    for condition in conditions:
        match = re.fullmatch(r"(>=|<=|>|<|~|\^|=)?(.+)", condition)
        op, bound = match.group(1) or "=", loose_key(match.group(2))
        if op in {"~", "^"}:
            prefix = 2 if op == "~" else 1
            if key[:prefix] != bound[:prefix] or key < bound:
                return False
        elif not {"=": key == bound, ">=": key >= bound, "<=": key <= bound, ">": key > bound, "<": key < bound}[op]:
            return False
    return True


def recipe_license(text):
    match = re.search(r"^\s+license\s*=\s*", text, re.MULTILINE)
    if not match:
        return ""
    start = match.end()
    if text[start] in "([":
        values = [v for v in string_literals(text[start:closing(text, start)]) if v]
    else:
        values = [v for v in list(string_literals(text[start:text.find("\n", start)]))[:1] if v]
    values = [f"({v})" if " OR " in v else v for v in values]
    return " AND ".join(values)


async def inspect_conan(fetcher, location, path, notes):
    status, body = await fetcher.text(raw_url(location, path))
    if status == 404:
        return None
    if status != 200:
        raise CheckError(f"{path} の取得に失敗しました（HTTP {status}）")
    warnings, unresolved = [], {}
    roots = conan_requirements(body, path, warnings)
    if not roots:
        raise CheckError(f"{path} に requires が見つかりません")
    configs, recipes, chosen = {}, {}, {}

    async def config(name):
        if name not in configs:
            status, text = await fetcher.text(f"{CONAN_RECIPES}/{name}/config.yml")
            versions = {}
            if status == 200:
                current = None
                for line in text.splitlines():
                    version = re.match(r"""^\s{2}["']?([^"':]+)["']?\s*:\s*$""", line)
                    folder = re.match(r"^\s{4}folder\s*:\s*[\"']?([^\"'\s]+)", line)
                    if version:
                        current = version.group(1).strip()
                    elif folder and current:
                        versions[current] = folder.group(1)
            configs[name] = versions if status == 200 else None
        return configs[name]

    async def recipe(name, folder):
        key = (name, folder)
        if key not in recipes:
            status, text = await fetcher.text(f"{CONAN_RECIPES}/{name}/{folder}/conanfile.py")
            recipes[key] = text if status == 200 else None
        return recipes[key]

    pending = [(reference, path) for reference in roots]
    while pending:
        parsed = [(parse_reference(reference), reference, parent) for reference, parent in pending]
        await asyncio.gather(*(config(name) for (name, _), _, _ in parsed if name not in configs and NAME.fullmatch(name)))
        following = []
        for (name, spec), reference, parent in parsed:
            if name in chosen or name in unresolved:
                continue
            versions = configs.get(name)
            if not versions:
                unresolved[name] = f"ConanCenter にレシピが見つかりません（{parent} から）"
                continue
            if spec.startswith("["):
                candidates = [v for v in versions if conan_range_matches(spec, v)]
                version = max(candidates, key=loose_key) if candidates else None
            else:
                version = spec if spec in versions else None
            if version is None:
                version = max(versions, key=loose_key)
                warnings.append(f"{name}/{spec} は ConanCenter に無いため、{version} のレシピでライセンスを確認しました（{parent} から）")
            text = await recipe(name, versions[version])
            if text is None:
                unresolved[name] = f"ConanCenter のレシピを取得できません（{parent} から）"
                continue
            chosen[name] = {"name": name, "version": version, "license": recipe_license(text), "source": "ConanCenter recipe"}
            following += [(child, f"{name}/{version}") for child in conan_requirements(text, f"{name}/conanfile.py", warnings)]
        if len(chosen) > MAX_PORTS:
            raise CheckError(f"依存が{MAX_PORTS}件を超えたため中止しました")
        pending = following
    notes.append("ConanCenter のレシピに書かれた requires を文字どおりたどるため、条件付きの依存が含まれることがあります")
    packages = list(chosen.values())
    if path.endswith(".py"):
        own = recipe_license(body)
        name = re.search(r"""^\s+name\s*=\s*["']([^"']+)""", body, re.MULTILINE)
        version = re.search(r"""^\s+version\s*=\s*["']([^"']+)""", body, re.MULTILINE)
        if name:
            packages.append({"name": name.group(1), "version": version.group(1) if version else "local",
                             "license": own, "source": "conanfile.py"})
    return {"packages": packages, "warnings": warnings, "unresolved": unresolved, "roots": roots,
            "input": {"file": path, "kind": "conan", "extras": [], "ecosystem": "conan"},
            "estimate": "licenses from ConanCenter recipes (conan-center-index); requirements followed from recipe text",
            "coverage": "C++ package metadata from ConanCenter recipes"}


async def inspect(fetcher, location, directory, ecosystem, files, options, notes):
    for path in files:
        if ecosystem == "vcpkg":
            result = await inspect_vcpkg(fetcher, location, path, options["platform"], notes)
        else:
            result = await inspect_conan(fetcher, location, path, notes)
        if result is not None:
            return result
    return None
