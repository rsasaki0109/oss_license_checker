// Runs the CLI's own Python code in the browser (Pyodide) against a GitHub repository.
const PYODIDE_URL = "https://cdn.jsdelivr.net/pyodide/v0.29.3/full/";
const DEFAULT_ALLOW = ["MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "Zlib", "BSL-1.0", "Unicode-3.0", "MPL-2.0", "PSF-2.0"];
const $ = (id) => document.getElementById(id);
const form = $("check-form");
const fields = {
  repo: $("repo"), os: $("platform"), py: $("python"), source: $("source"),
  extras: $("extras"), allow: $("allow"), deny: $("deny"), unknown: $("fail-unknown"),
};
let runtime = null;
let lastResult = null;
let running = false;

const RUNNER = `
import json, remote_check
from pyodide.http import pyfetch

async def _fetch(url):
    try:
        response = await pyfetch(url)
    except Exception:
        return 0, ""
    if response.status != 200:
        return response.status, ""
    return response.status, await response.string()

_request = json.loads(request_json)
try:
    _result = await remote_check.inspect_repository(_request["url"], _fetch, progress=report_progress, **_request["options"])
    _out = json.dumps({"ok": True, **_result}, ensure_ascii=False)
except Exception as exc:
    _out = json.dumps({"ok": False, "error": str(exc) or type(exc).__name__}, ensure_ascii=False)
_out
`;

function list(text) {
  return text.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean);
}

function setStatus(message, kind = "busy") {
  const box = $("status");
  box.hidden = !message;
  box.className = "status" + (kind === "error" ? " error" : "");
  box.replaceChildren();
  if (kind === "busy") {
    const spinner = document.createElement("span");
    spinner.className = "spinner";
    box.append(spinner);
  }
  box.append(document.createTextNode(message || ""));
}

async function loadRuntime() {
  if (!runtime) {
    runtime = (async () => {
      setStatus("Python実行環境を読み込んでいます（初回のみ。回線により数秒〜数十秒）…");
      const { loadPyodide } = await import(PYODIDE_URL + "pyodide.mjs");
      const py = await loadPyodide({ indexURL: PYODIDE_URL });
      await py.loadPackage(["micropip", "packaging"]);
      const build = await (await fetch("app/build.json", { cache: "no-cache" })).json();
      py.globals.set("wheel_url", new URL("app/" + build.wheel, location.href).href);
      await py.runPythonAsync("import micropip\nawait micropip.install(wheel_url, deps=False)");
      py.FS.mkdirTree("/app");
      for (const module of build.modules) {
        const source = await (await fetch("app/" + module, { cache: "no-cache" })).text();
        py.FS.writeFile("/app/" + module, source);
      }
      py.runPython("import sys\nsys.path.insert(0, '/app')");
      return py;
    })();
  }
  try {
    return await runtime;
  } catch (error) {
    runtime = null;
    throw error;
  }
}

function readForm() {
  return {
    url: fields.repo.value.trim(),
    options: {
      platform: fields.os.value,
      python: fields.py.value,
      source: fields.source.value,
      extras: list(fields.extras.value),
      allow: list(fields.allow.value),
      deny: list(fields.deny.value),
      fail_unknown: fields.unknown.checked,
    },
  };
}

function updateAddress(request) {
  const params = new URLSearchParams();
  params.set("repo", request.url);
  const o = request.options;
  if (o.platform !== "linux") params.set("os", o.platform);
  if (o.python !== "3.12") params.set("py", o.python);
  if (o.source !== "auto") params.set("source", o.source);
  if (o.extras.length) params.set("extras", o.extras.join(","));
  if (o.allow.join(",") !== DEFAULT_ALLOW.join(",")) params.set("allow", o.allow.join(","));
  if (o.deny.length) params.set("deny", o.deny.join(","));
  if (!o.fail_unknown) params.set("unknown", "0");
  history.replaceState(null, "", "?" + params.toString());
}

function applyAddress() {
  const params = new URLSearchParams(location.search);
  fields.allow.value = (params.has("allow") ? list(params.get("allow")) : DEFAULT_ALLOW).join(", ");
  if (params.has("repo")) fields.repo.value = params.get("repo");
  if (params.has("os")) fields.os.value = params.get("os");
  if (params.has("py")) fields.py.value = params.get("py");
  if (params.has("source")) fields.source.value = params.get("source");
  if (params.has("extras")) fields.extras.value = params.get("extras");
  if (params.has("deny")) fields.deny.value = params.get("deny");
  if (params.get("unknown") === "0") fields.unknown.checked = false;
  if (["extras", "deny", "os", "py", "source", "allow", "unknown"].some((k) => params.has(k))) {
    document.querySelector(".options").open = true;
  }
  return params.has("repo");
}

function messagePanel(title, items, warn) {
  if (!items.length) return null;
  const panel = document.createElement("details");
  panel.className = "panel" + (warn ? " warn" : "");
  panel.open = warn;
  const summary = document.createElement("summary");
  summary.textContent = `${title}（${items.length}件）`;
  const ul = document.createElement("ul");
  for (const item of items) {
    const li = document.createElement("li");
    li.textContent = item;
    ul.append(li);
  }
  panel.append(summary, ul);
  return panel;
}

function showResult(result, request) {
  lastResult = result;
  const counts = { allowed: 0, denied: 0, unknown: 0 };
  for (const row of result.rows) counts[row.status] = (counts[row.status] || 0) + 1;
  const hasRules = request.options.allow.length || request.options.deny.length;
  $("result-repo").textContent = `${result.repository} @ ${result.ref}`;
  const verdict = $("verdict");
  verdict.textContent = result.failed
    ? "要確認：ポリシー違反または不明なライセンスがあります"
    : hasRules ? "ポリシー検査を通過しました" : "ライセンスを一覧化しました（ポリシー未設定）";
  verdict.className = result.failed ? "verdict-fail" : "verdict-pass";
  const platform = { linux: "Linux", macos: "macOS", windows: "Windows" }[request.options.platform];
  const target = result.input.ecosystem === "python" ? `${platform} / Python ${request.options.python}` : platform;
  $("result-input").textContent =
    `${result.input.label} · 読み込み元: ${result.input.file} · 対象: ${target} · 版とライセンスはレジストリのメタデータからの推定`;

  const cards = $("counts");
  cards.replaceChildren();
  for (const [value, label, cls] of [
    [result.rows.length, "パッケージ", ""],
    [counts.allowed, hasRules ? "許可" : "SPDX認識", ""],
    [counts.denied, "禁止", "denied"],
    [counts.unknown, "不明（要確認）", "unknown"],
  ]) {
    const card = document.createElement("div");
    card.className = "card " + (value ? cls : "");
    const strong = document.createElement("strong");
    strong.textContent = value;
    const span = document.createElement("span");
    span.textContent = label;
    card.append(strong, span);
    cards.append(card);
  }

  const extrasPanel = $("extras-panel");
  const chosen = new Set(request.options.extras.map((e) => e.toLowerCase()));
  const extras = result.input.extras.filter((e) => !chosen.has(e));
  extrasPanel.hidden = !extras.length;
  const extrasList = $("extras-list");
  extrasList.replaceChildren();
  for (const extra of extras) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chip light";
    chip.textContent = extra;
    chip.addEventListener("click", () => {
      fields.extras.value = [...request.options.extras, extra].join(", ");
      run();
    });
    extrasList.append(chip);
  }

  const messages = $("messages");
  messages.replaceChildren(...[
    messagePanel("解決できなかった依存（結果に含まれていません）", result.unresolved.map((u) => `${u.name}: ${u.reason}`), true),
    messagePanel("依存解決の注意", result.warnings, true),
    messagePanel("読み込みメモ", result.notes, false),
  ].filter(Boolean));

  const frame = $("report");
  frame.onload = () => {
    try {
      frame.style.height = frame.contentDocument.documentElement.scrollHeight + 24 + "px";
    } catch {
      frame.style.height = "1200px";
    }
  };
  frame.srcdoc = result.html;
  $("result").hidden = false;
}

async function run() {
  if (running) return;
  const request = readForm();
  if (!request.url) {
    fields.repo.focus();
    return;
  }
  running = true;
  $("submit").disabled = true;
  updateAddress(request);
  try {
    const py = await loadRuntime();
    const started = Date.now();
    const update = (count) => {
      const seconds = Math.round((Date.now() - started) / 1000);
      setStatus(`依存を調べています… GitHub・レジストリへの問い合わせ ${count} 件（${seconds}秒）`);
    };
    update(0);
    py.globals.set("request_json", JSON.stringify(request));
    py.globals.set("report_progress", update);
    const result = JSON.parse(await py.runPythonAsync(RUNNER));
    if (!result.ok) {
      setStatus(result.error, "error");
      return;
    }
    setStatus(`${result.rows.length} 件のパッケージを調べました（${Math.round((Date.now() - started) / 1000)}秒）`, "done");
    showResult(result, request);
    $("result").scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (error) {
    setStatus("実行に失敗しました: " + (error && error.message ? error.message : error), "error");
  } finally {
    running = false;
    $("submit").disabled = false;
  }
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  run();
});
for (const chip of document.querySelectorAll(".chip[data-repo]")) {
  chip.addEventListener("click", () => {
    fields.repo.value = chip.dataset.repo;
    fields.extras.value = "";
    run();
  });
}
const TYPES = { html: "text/html", markdown: "text/markdown", json: "application/json", csv: "text/csv" };
const EXTENSIONS = { html: "html", markdown: "md", json: "json", csv: "csv" };
for (const button of document.querySelectorAll("[data-download]")) {
  button.addEventListener("click", () => {
    if (!lastResult) return;
    const format = button.dataset.download;
    const blob = new Blob([lastResult[format]], { type: TYPES[format] + ";charset=utf-8" });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = `licenses-${lastResult.repository.split("/").slice(1).join("-")}.${EXTENSIONS[format]}`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  });
}
$("copy-link").addEventListener("click", async (event) => {
  try {
    await navigator.clipboard.writeText(location.href);
    event.target.textContent = "コピーしました";
  } catch {
    event.target.textContent = "コピーできませんでした";
  }
  setTimeout(() => (event.target.textContent = "リンクをコピー"), 2000);
});

if (applyAddress()) run();
