#!/usr/bin/env bash
# Assemble the GitHub Pages site. Expects a built wheel in dist/ and, optionally,
# sample reports already written to "$out/reports".
set -euo pipefail
out=${1:-_site}
wheels=(dist/oss_license_checker-*-py3-none-any.whl)
if [ ${#wheels[@]} -ne 1 ] || [ ! -f "${wheels[0]}" ]; then
  echo "error: expected exactly one wheel in dist/ (run: python -m build --wheel)" >&2
  exit 2
fi
wheel=$(basename "${wheels[0]}")
mkdir -p "$out/app" "$out/assets" "$out/reports"
cp docs/assets/* "$out/assets/"
cp "${wheels[0]}" "$out/app/$wheel"
cp pages/app.js pages/style.css pages/remote_check.py pages/remote_rust.py pages/remote_cpp.py "$out/app/"
printf '{"wheel": "%s", "modules": ["remote_check.py", "remote_rust.py", "remote_cpp.py"]}\n' "$wheel" > "$out/app/build.json"
info="$(date -u +%Y-%m-%d) · $(printf %.7s "${GITHUB_SHA:-local}")"
sed "s|__BUILD_INFO__|$info|" pages/index.html > "$out/index.html"
touch "$out/.nojekyll"
chmod -R a+rX "$out"
