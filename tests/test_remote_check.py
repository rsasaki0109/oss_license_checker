import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest

from packaging import markers

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pages"))
import remote_check as rc  # noqa: E402

RAW = "https://raw.githubusercontent.com/acme/app"


def release(name, version, license_expression="", license="", requires=(), extras=(), classifiers=()):
    return {"info": {"name": name, "version": version, "license_expression": license_expression, "license": license,
                     "classifiers": list(classifiers), "requires_dist": list(requires), "provides_extra": list(extras)}}


def project(versions):
    return {"releases": {v: [{"requires_python": rp, "yanked": yanked}] for v, rp, yanked in versions}}


class FakeWeb:
    def __init__(self, files=None, projects=None, releases=None):
        self.files, self.projects, self.releases, self.requested = files or {}, projects or {}, releases or {}, []

    async def __call__(self, url):
        self.requested.append(url)
        if url in self.files:
            return 200, self.files[url]
        prefix = "https://pypi.org/pypi/"
        if url.startswith(prefix):
            parts = url[len(prefix):].split("/")
            source = self.projects.get(parts[0]) if parts[1] == "json" else self.releases.get((parts[0], parts[1]))
            if source is not None:
                return 200, json.dumps(source)
        return 404, ""


def standard_web(pyproject):
    return FakeWeb(
        files={f"{RAW}/HEAD/pyproject.toml": pyproject},
        projects={
            "lib": project([("1.0", None, False), ("2.0", None, False), ("3.0", ">=3.14", False), ("2.5", None, True),
                            ("2.9rc1", None, False)]),
            "leaf": project([("1.0", None, False)]),
            "winonly": project([("1.0", None, False)]),
            "fast": project([("1.0", None, False)]),
            "gpl": project([("1.0", None, False)]),
            "packaging": project([("99.0", None, False)]),
        },
        releases={
            ("lib", "2.0"): release("lib", "2.0", "MIT", requires=["leaf", 'winonly; sys_platform == "win32"', 'fast; extra == "speed"'],
                                    extras=["speed"]),
            ("leaf", "1.0"): release("leaf", "1.0", license="BSD", classifiers=["License :: OSI Approved :: BSD License"]),
            ("winonly", "1.0"): release("winonly", "1.0", "MIT"),
            ("fast", "1.0"): release("fast", "1.0", "Apache-2.0 OR MIT"),
            ("gpl", "1.0"): release("gpl", "1.0", "GPL-3.0-only"),
            ("packaging", "99.0"): release("packaging", "99.0", "LicenseRef-Fake"),
        })


PYPROJECT = """
[project]
name = "App"
version = "0.1.0"
license = "MIT"
dependencies = ["lib>=1", "missing-on-pypi", "direct @ https://example.invalid/direct.whl"]
[project.optional-dependencies]
extra-gpl = ["gpl"]
"""


def run(coroutine):
    return asyncio.run(coroutine)


class ParseTests(unittest.TestCase):
    def test_url_forms(self):
        cases = {
            "https://github.com/psf/requests": ("psf", "requests", "HEAD", ""),
            "github.com/psf/requests.git": ("psf", "requests", "HEAD", ""),
            "psf/requests": ("psf", "requests", "HEAD", ""),
            "https://github.com/a/b/tree/dev/sub/dir/": ("a", "b", "dev", "sub/dir"),
            "https://github.com/a/b/blob/main/req/requirements.txt?plain=1": ("a", "b", "main", "req/requirements.txt"),
        }
        for text, expected in cases.items():
            parsed = rc.parse_github_url(text)
            self.assertEqual((parsed["owner"], parsed["repo"], parsed["ref"], parsed["path"]), expected, text)
        for text in ("", "https://gitlab.com/a/b", "https://github.com/a", "https://github.com/a/b/tree/main/../x"):
            with self.assertRaises(rc.CheckError, msg=text):
                rc.parse_github_url(text)

    def test_header_values_cannot_inject_fields(self):
        info = {"name": "x", "version": "1", "license": "MIT\nClassifier: injected\r\nLicense-Expression: GPL-3.0-only"}
        text = rc.metadata_text(info, {"x": info}, [])
        fields = [line.split(":")[0] for line in text.splitlines() if line and not line.startswith(" ")]
        self.assertEqual(fields, ["Metadata-Version", "Name", "Version", "License"])

    def test_marker_environment_is_restored(self):
        original = markers.default_environment
        with rc.marker_environment(rc.target_environment("windows", "3.11")):
            self.assertTrue(markers.Marker('sys_platform == "win32" and python_version == "3.11"').evaluate())
        self.assertIs(markers.default_environment, original)

    def test_choose_version_skips_yanked_prerelease_and_python_incompatible(self):
        data = standard_web("").projects["lib"]
        self.assertEqual(rc.choose_version(data, rc.SpecifierSet(""), "3.12.0"), "2.0")
        self.assertEqual(rc.choose_version(data, rc.SpecifierSet(""), "3.14.0"), "3.0")
        self.assertEqual(rc.choose_version(data, rc.SpecifierSet(">2.6,<3"), "3.12.0"), "2.9rc1")
        self.assertIsNone(rc.choose_version(data, rc.SpecifierSet(">5"), "3.12.0"))


class InspectTests(unittest.TestCase):
    def inspect(self, web, url="https://github.com/acme/app", **options):
        with tempfile.TemporaryDirectory() as directory:
            return run(rc.inspect_repository(url, web, site_dir=directory, **options))

    def test_pyproject_resolution_policy_and_unresolved(self):
        result = self.inspect(standard_web(PYPROJECT), allow=["MIT", "Apache-2.0"], fail_unknown=True)
        rows = {row["name"]: row for row in result["rows"]}
        self.assertEqual(sorted(rows), ["App", "leaf", "lib"])
        self.assertEqual(rows["lib"]["version"], "2.0")
        self.assertEqual(rows["App"]["status"], "allowed")
        self.assertEqual(rows["leaf"]["status"], "unknown")
        self.assertEqual(rows["leaf"]["source"], "License")
        self.assertTrue(result["failed"])
        self.assertEqual({u["name"] for u in result["unresolved"]}, {"missing-on-pypi", "direct"})
        self.assertEqual(result["input"], {"file": "pyproject.toml", "kind": "pyproject", "extras": ["extra-gpl"],
                                           "ecosystem": "python", "label": "Python"})
        self.assertIn("Policy check failed", result["html"])
        self.assertIn("acme/app", result["markdown"])
        self.assertEqual(json.loads(result["json"]), result["rows"])

    def test_target_platform_and_extras(self):
        web = standard_web(PYPROJECT.replace('"lib>=1"', '"lib[speed]>=1"'))
        result = self.inspect(web, platform="windows", extras=["extra-gpl"], deny=["GPL-3.0-only"])
        names = [row["name"] for row in result["rows"]]
        self.assertEqual(names, ["App", "fast", "gpl", "leaf", "lib", "winonly"])
        self.assertEqual({r["name"]: r["status"] for r in result["rows"]}["gpl"], "denied")
        self.assertTrue(result["failed"])
        with self.assertRaisesRegex(rc.CheckError, "存在しない extras"):
            self.inspect(standard_web(PYPROJECT), extras=["nope"])

    def test_synthetic_metadata_takes_priority_over_installed_packages(self):
        web = standard_web(PYPROJECT.replace('"lib>=1"', '"packaging"'))
        rows = {r["name"]: r for r in self.inspect(web)["rows"]}
        self.assertEqual(rows["packaging"]["version"], "99.0")
        self.assertEqual(rows["packaging"]["license"], "LicenseRef-Fake")

    def test_requirements_fallback_includes_markers_and_options(self):
        web = standard_web('[project]\nname = "App"\ndynamic = ["dependencies"]\n')
        web.files[f"{RAW}/HEAD/requirements.txt"] = (
            "# comment\n-r base.txt\n--index-url https://example.invalid\n"
            'winonly==1.0 ; sys_platform == "win32"\nlib==2.0 \\\n  --hash=sha256:abc\nnot a requirement!!\n')
        web.files[f"{RAW}/HEAD/base.txt"] = "leaf  # trailing comment\n"
        result = self.inspect(web)
        self.assertEqual([r["name"] for r in result["rows"]], ["leaf", "lib"])
        self.assertEqual(result["input"]["kind"], "requirements")
        self.assertTrue(any("静的な" in n for n in result["notes"]))
        self.assertTrue(any("オプション行" in n for n in result["notes"]))
        self.assertTrue(any("解釈できない行" in n for n in result["notes"]))

    def test_subdirectory_and_explicit_file(self):
        web = standard_web("")
        web.files[f"{RAW}/main/sub/requirements.txt"] = "leaf\n"
        web.files[f"{RAW}/main/other/deps.txt"] = "lib==2.0\n"
        self.assertEqual([r["name"] for r in self.inspect(web, "https://github.com/acme/app/tree/main/sub")["rows"]], ["leaf"])
        rows = self.inspect(web, "https://github.com/acme/app/blob/main/other/deps.txt")["rows"]
        self.assertEqual([r["name"] for r in rows], ["leaf", "lib"])

    def test_missing_inputs_and_network_errors(self):
        with self.assertRaisesRegex(rc.CheckError, "見つかりません"):
            self.inspect(FakeWeb())

        async def offline(url):
            return 0, ""
        with self.assertRaisesRegex(rc.CheckError, "ネットワークエラー"):
            self.inspect(offline)

    def test_conflicting_constraint_reselects_version(self):
        web = standard_web(PYPROJECT.replace('"lib>=1"', '"lib", "pin"'))
        web.projects["pin"] = project([("1.0", None, False)])
        web.releases[("pin", "1.0")] = release("pin", "1.0", "MIT", requires=["lib<2"])
        web.releases[("lib", "1.0")] = release("lib", "1.0", "MIT")
        result = self.inspect(web)
        rows = {r["name"]: r["version"] for r in result["rows"]}
        self.assertEqual(rows["lib"], "1.0")
        self.assertTrue(any("選び直しました" in w for w in result["warnings"]))


if __name__ == "__main__":
    unittest.main()
