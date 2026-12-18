import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pages"))
import remote_check as rc  # noqa: E402
import remote_cpp as cpp  # noqa: E402
import remote_rust as rust  # noqa: E402

RAW = "https://raw.githubusercontent.com/acme/app/HEAD"


class Web:
    def __init__(self, routes):
        self.routes = routes

    async def __call__(self, url):
        body = self.routes.get(url)
        if body is None:
            return 404, ""
        return 200, body if isinstance(body, str) else json.dumps(body)


def index_lines(*entries):
    return "\n".join(json.dumps({"yanked": False, "features": {}, "deps": [], **e}) for e in entries) + "\n"


def dep(name, req="^1", **extra):
    return {"name": name, "req": req, "features": [], "optional": False, "default_features": True,
            "target": None, "kind": "normal", **extra}


def crate(name, version, license):
    return {f"https://crates.io/api/v1/crates/{name}/{version}": {"version": {"license": license}}}


def inspect(routes, url="https://github.com/acme/app", **options):
    with tempfile.TemporaryDirectory() as directory:
        return asyncio.run(rc.inspect_repository(url, Web(routes), site_dir=directory, **options))


class SemverTests(unittest.TestCase):
    def check(self, requirement, accepted, rejected):
        parsed = rust.parse_requirement(requirement)
        for version in accepted:
            self.assertTrue(rust.matches(parsed, rust.parse_version(version)), f"{requirement} should accept {version}")
        for version in rejected:
            self.assertFalse(rust.matches(parsed, rust.parse_version(version)), f"{requirement} should reject {version}")

    def test_cargo_requirement_semantics(self):
        self.check("1.2.3", ["1.2.3", "1.9.0"], ["1.2.2", "2.0.0", "1.3.0-alpha"])
        self.check("^0.2.3", ["0.2.3", "0.2.9"], ["0.3.0", "0.2.2"])
        self.check("0.0.3", ["0.0.3"], ["0.0.4"])
        self.check("0", ["0.0.1", "0.9.9"], ["1.0.0"])
        self.check("~1.2", ["1.2.0", "1.2.9"], ["1.3.0"])
        self.check("=1.2", ["1.2.5"], ["1.3.0"])
        self.check(">=1.2, <1.5", ["1.2.0", "1.4.9"], ["1.5.0", "1.1.0"])
        self.check("1.*", ["1.0.0", "1.9.9"], ["2.0.0"])
        self.check("*", ["0.1.0", "9.0.0"], ["1.0.0-rc.1"])
        self.check(">1.2", ["1.3.0"], ["1.2.9"])
        self.check("<=1.2", ["1.2.9"], ["1.3.0"])
        self.check("1.0.0-rc.2", ["1.0.0-rc.2", "1.0.0-rc.10", "1.0.0"], ["1.0.0-rc.1", "1.0.1-rc.1"])
        with self.assertRaises(ValueError):
            rust.parse_requirement("not a version")

    def test_cfg_and_license(self):
        linux, windows = rust.TARGETS["linux"], rust.TARGETS["windows"]
        self.assertTrue(rust.cfg_matches("cfg(unix)", linux))
        self.assertFalse(rust.cfg_matches("cfg(unix)", windows))
        self.assertTrue(rust.cfg_matches('cfg(all(target_os = "linux", not(target_env = "musl")))', linux))
        self.assertTrue(rust.cfg_matches('cfg(any(windows, target_os = "wasi"))', windows))
        self.assertTrue(rust.cfg_matches('cfg(target_has_atomic = "64")', linux))
        self.assertTrue(rust.cfg_matches("x86_64-pc-windows-msvc", windows))
        self.assertFalse(rust.cfg_matches("cfg(all(unix", linux))
        self.assertEqual(rust.normalize_license("MIT/Apache-2.0"), "MIT OR Apache-2.0")
        self.assertEqual(rust.normalize_license("Apache-2.0 OR MIT"), "Apache-2.0 OR MIT")
        self.assertEqual(rust.index_url("Ab"), "https://raw.githubusercontent.com/rust-lang/crates.io-index/master/2/ab")
        self.assertEqual(rust.index_url("syn"), "https://raw.githubusercontent.com/rust-lang/crates.io-index/master/3/s/syn")
        self.assertEqual(rust.index_url("serde_json"), "https://raw.githubusercontent.com/rust-lang/crates.io-index/master/se/rd/serde_json")


WORKSPACE = """
[workspace]
members = ["app", "util"]
[workspace.package]
license = "MIT"
version = "0.3.0"
[workspace.dependencies]
serde = { version = "1", default-features = false }
"""
APP = """
[package]
name = "app"
version.workspace = true
license.workspace = true
[features]
default = ["fast"]
fast = ["dep:speedy", "serde/derive"]
[dependencies]
util = { path = "../util" }
serde = { workspace = true, features = ["std"] }
speedy = { version = "0.1", optional = true }
gitdep = { git = "https://example.invalid/x" }
[target.'cfg(windows)'.dependencies]
winonly = "1"
[dev-dependencies]
devonly = "1"
"""
UTIL = """
[package]
name = "util"
version = "0.1.0"
license-file = "LICENSE"
"""


def rust_routes(lock=None):
    routes = {
        f"{RAW}/Cargo.toml": WORKSPACE, f"{RAW}/app/Cargo.toml": APP, f"{RAW}/util/Cargo.toml": UTIL,
        "https://raw.githubusercontent.com/rust-lang/crates.io-index/master/se/rd/serde": index_lines(
            {"name": "serde", "vers": "1.0.0", "features": {"std": [], "derive": ["dep:serde_derive"]},
             "deps": [dep("serde_derive", optional=True)]},
            {"name": "serde", "vers": "1.0.5", "features": {"std": [], "derive": ["dep:serde_derive"]},
             "deps": [dep("serde_derive", optional=True)]},
            {"name": "serde", "vers": "1.0.9", "yanked": True}),
        "https://raw.githubusercontent.com/rust-lang/crates.io-index/master/se/rd/serde_derive": index_lines({"name": "serde_derive", "vers": "1.0.5"}),
        "https://raw.githubusercontent.com/rust-lang/crates.io-index/master/sp/ee/speedy": index_lines(
            {"name": "speedy", "vers": "0.1.2", "deps": [dep("libc", "^0.2", target="cfg(unix)"), dep("devonly", kind="dev")]}),
        "https://raw.githubusercontent.com/rust-lang/crates.io-index/master/li/bc/libc": index_lines({"name": "libc", "vers": "0.2.1"}),
        "https://raw.githubusercontent.com/rust-lang/crates.io-index/master/wi/no/winonly": index_lines({"name": "winonly", "vers": "1.0.0"}),
    }
    for name, version, license in [("serde", "1.0.0", "MIT OR Apache-2.0"), ("serde", "1.0.5", "MIT OR Apache-2.0"),
                                   ("serde_derive", "1.0.5", "MIT/Apache-2.0"), ("speedy", "0.1.2", "GPL-3.0-only"),
                                   ("libc", "0.2.1", "MIT OR Apache-2.0"), ("winonly", "1.0.0", "")]:
        routes.update(crate(name, version, license))
    if lock:
        routes[f"{RAW}/Cargo.lock"] = lock
    return routes


class RustTests(unittest.TestCase):
    def test_workspace_features_targets_and_licenses(self):
        result = inspect(rust_routes(), allow=["MIT", "Apache-2.0"])
        rows = {r["name"]: r for r in result["rows"]}
        self.assertEqual(sorted(rows), ["app", "libc", "serde", "serde_derive", "speedy", "util"])
        self.assertEqual(rows["serde"]["version"], "1.0.5")
        self.assertEqual(rows["serde_derive"]["effective_license"], "MIT OR Apache-2.0")
        self.assertEqual(rows["speedy"]["status"], "denied")
        self.assertEqual((rows["app"]["license"], rows["app"]["source"]), ("MIT", "Cargo.toml"))
        self.assertEqual(rows["util"]["status"], "unknown")
        self.assertEqual(result["input"]["ecosystem"], "rust")
        self.assertIn("gitdep", {u["name"] for u in result["unresolved"]})
        self.assertTrue(any("license-file" in n or "ファイル指定" in n for n in result["notes"]))
        self.assertTrue(any("Cargo.lock がない" in n for n in result["notes"]))
        self.assertIn("crates.io", result["html"])
        self.assertNotIn("Python", result["html"])

    def test_windows_target_and_lock_preference(self):
        lock = '[[package]]\nname = "serde"\nversion = "1.0.0"\nsource = "registry+https://github.com/rust-lang/crates.io-index"\n'
        rows = {r["name"]: r for r in inspect(rust_routes(lock), platform="windows")["rows"]}
        self.assertIn("winonly", rows)
        self.assertNotIn("libc", rows)
        self.assertEqual(rows["serde"]["version"], "1.0.0")
        self.assertEqual(rows["winonly"]["status"], "unknown")

    def test_glob_members_are_listed_with_the_github_api(self):
        api = "https://api.github.com/repos/acme/app/contents"
        routes = {f"{RAW}/Cargo.toml": '[workspace]\nmembers = ["app-*"]\nexclude = ["app-skip"]\n',
                  api: [{"name": "app-core", "type": "dir"}, {"name": "app-skip", "type": "dir"},
                        {"name": "docs", "type": "dir"}, {"name": "app-file", "type": "file"}],
                  f"{RAW}/app-core/Cargo.toml": '[package]\nname = "app-core"\nversion = "1.0.0"\nlicense = "MIT"\n'}
        result = inspect(routes)
        self.assertEqual([r["name"] for r in result["rows"]], ["app-core"])
        self.assertEqual(result["input"]["kind"], "cargo")

    def test_lock_only_fallback_when_members_cannot_be_listed(self):
        routes = {f"{RAW}/Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n',
                  f"{RAW}/Cargo.lock": ('[[package]]\nname = "local"\nversion = "0.1.0"\n\n'
                                        '[[package]]\nname = "libc"\nversion = "0.2.1"\n'
                                        'source = "registry+https://github.com/rust-lang/crates.io-index"\n\n'
                                        '[[package]]\nname = "forked"\nversion = "1.0.0"\n'
                                        'source = "git+https://example.invalid/forked#abc"\n')}
        routes.update(crate("libc", "0.2.1", "MIT"))
        result = inspect(routes)
        self.assertEqual([r["name"] for r in result["rows"]], ["libc"])
        self.assertEqual(result["input"]["kind"], "cargo-lock")
        self.assertIn("forked", {u["name"] for u in result["unresolved"]})
        self.assertTrue(any("GitHub API" in n for n in result["notes"]))


class VcpkgTests(unittest.TestCase):
    def test_platform_expressions(self):
        linux, windows = cpp.VCPKG_PLATFORMS["linux"]["flags"], cpp.VCPKG_PLATFORMS["windows"]["flags"]
        self.assertTrue(cpp.platform_matches("!windows", linux))
        self.assertFalse(cpp.platform_matches("!windows", windows))
        self.assertTrue(cpp.platform_matches("windows & !arm64 | osx", windows))
        self.assertTrue(cpp.platform_matches("(linux, osx) & static", linux))
        self.assertTrue(cpp.platform_matches("", linux))
        self.assertTrue(cpp.platform_matches("((", linux))

    def test_manifest_resolution(self):
        root = {"name": "game", "version": "1.0", "license": "MIT", "builtin-baseline": "abc",
                "dependencies": ["fmt", {"name": "vcpkg-cmake", "host": True},
                                 {"name": "winlib", "platform": "windows"}, {"name": "curl", "features": ["ssl"]}],
                "features": {"extra": {"dependencies": ["unused"]}}}
        ports = "https://raw.githubusercontent.com/microsoft/vcpkg/master/ports"
        routes = {
            f"{RAW}/vcpkg.json": root,
            f"{ports}/fmt/vcpkg.json": {"name": "fmt", "version": "11.0.2", "port-version": 1, "license": "MIT"},
            f"{ports}/curl/vcpkg.json": {"name": "curl", "version": "8.0", "license": "curl", "default-features": ["zlib"],
                                         "features": {"ssl": {"dependencies": ["openssl"]},
                                                      "zlib": {"dependencies": [{"name": "zlib", "platform": "!windows"}]}}},
            f"{ports}/openssl/vcpkg.json": {"name": "openssl", "version": "3.0", "license": "Apache-2.0"},
            f"{ports}/zlib/vcpkg.json": {"name": "zlib", "version": "1.3", "license": None},
        }
        result = inspect(routes, allow=["MIT", "Apache-2.0", "curl"])
        rows = {r["name"]: r for r in result["rows"]}
        self.assertEqual(sorted(rows), ["curl", "fmt", "game", "openssl", "zlib"])
        self.assertEqual(rows["fmt"]["version"], "11.0.2#1")
        self.assertEqual(rows["zlib"]["status"], "unknown")
        self.assertEqual(rows["game"]["source"], "vcpkg.json")
        self.assertTrue(any("builtin-baseline" in n for n in result["notes"]))
        self.assertTrue(any("vcpkg-cmake" in n for n in result["notes"]))
        windows = {r["name"] for r in inspect(routes, platform="windows")["rows"]}
        self.assertIn("winlib", {u["name"] for u in inspect(routes, platform="windows")["unresolved"]})
        self.assertNotIn("zlib", windows)


CONANFILE = '''
from conan import ConanFile

class App(ConanFile):
    name = "app"
    version = "2.0"
    license = ("MIT", "BSD-3-Clause")
    requires = ("zlib/1.3.1", "fmt/[>=10 <12]@user/channel")

    def requirements(self):
        self.requires("openssl/3.0.0#rev")
        self.requires(f"boost/{self.version}")
        self.tool_requires("cmake/3.27.0")
'''


class ConanTests(unittest.TestCase):
    def test_requirement_parsing(self):
        warnings = []
        references = cpp.conan_requirements(CONANFILE, "conanfile.py", warnings)
        self.assertEqual(references, ["zlib/1.3.1", "fmt/[>=10 <12]@user/channel", "openssl/3.0.0#rev"])
        self.assertEqual(len(warnings), 1)
        text = "[requires]\nzlib/1.3.1  # comment\n\n[tool_requires]\ncmake/3.27\n[generators]\nCMakeDeps\n"
        self.assertEqual(cpp.conan_requirements(text, "conanfile.txt", []), ["zlib/1.3.1"])
        self.assertEqual(cpp.recipe_license(CONANFILE), "MIT AND BSD-3-Clause")
        self.assertTrue(cpp.conan_range_matches("[>=10 <12]", "11.1.4"))
        self.assertFalse(cpp.conan_range_matches("[>=10 <12]", "12.0.0"))
        self.assertTrue(cpp.conan_range_matches("[~1.2]", "1.2.9"))

    def test_conanfile_resolution(self):
        recipes = "https://raw.githubusercontent.com/conan-io/conan-center-index/master/recipes"
        config = lambda *versions: "versions:\n" + "".join(f'  "{v}":\n    folder: all\n' for v in versions)
        routes = {
            f"{RAW}/conanfile.py": CONANFILE,
            f"{recipes}/zlib/config.yml": config("1.3.1"),
            f"{recipes}/zlib/all/conanfile.py": 'class Z:\n    license = "Zlib"\n',
            f"{recipes}/fmt/config.yml": config("10.2.1", "11.0.2", "12.0.0"),
            f"{recipes}/fmt/all/conanfile.py": 'class F:\n    license = "MIT"\n',
            f"{recipes}/openssl/config.yml": config("3.2.0"),
            f"{recipes}/openssl/all/conanfile.py": ('class O:\n    license = "Apache-2.0"\n'
                                                    '    def requirements(self):\n        self.requires("zlib/[>=1.2 <2]")\n'),
        }
        result = inspect(routes)
        rows = {r["name"]: r for r in result["rows"]}
        self.assertEqual(sorted(rows), ["app", "fmt", "openssl", "zlib"])
        self.assertEqual(rows["fmt"]["version"], "11.0.2")
        self.assertEqual(rows["openssl"]["version"], "3.2.0")
        self.assertEqual(rows["app"]["effective_license"], "MIT AND BSD-3-Clause")
        self.assertTrue(any("openssl/3.0.0" in w for w in result["warnings"]))
        self.assertTrue(any("変数" in w for w in result["warnings"]))


class DispatchTests(unittest.TestCase):
    def test_auto_detection_prefers_usable_python_and_reports_others(self):
        routes = rust_routes()
        routes[f"{RAW}/pyproject.toml"] = "[tool.ruff]\nline-length = 100\n"
        result = inspect(routes)
        self.assertEqual(result["input"]["ecosystem"], "rust")
        self.assertTrue(any("静的な" in n for n in result["notes"]))
        routes[f"{RAW}/vcpkg.json"] = {"name": "x", "dependencies": []}
        result = inspect(routes, source="rust")
        self.assertTrue(any("C++ (vcpkg)" in n for n in result["notes"]))

    def test_explicit_file_and_unknown_source(self):
        routes = rust_routes()
        result = inspect(routes, "https://github.com/acme/app/blob/HEAD/app/Cargo.toml")
        self.assertEqual({r["name"] for r in result["rows"]} >= {"app", "util", "serde"}, True)
        with self.assertRaises(rc.CheckError):
            inspect(routes, source="maven")
        with self.assertRaisesRegex(rc.CheckError, "Cargo.toml"):
            inspect({})


if __name__ == "__main__":
    unittest.main()
