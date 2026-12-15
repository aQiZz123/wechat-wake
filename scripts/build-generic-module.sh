#!/usr/bin/env bash
# 打包通用手机模块 zip（不含任何服务器地址/令牌，可随 Release 分发）
# 用法: bash scripts/build-generic-module.sh [输出路径]
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${1:-$ROOT/wechat-wake-magisk-generic.zip}"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
cp -r "$ROOT/magisk/." "$TMP/"
cp "$ROOT/magisk/config.env.template" "$TMP/config.env"
rm -f "$TMP/config.env.template"
chmod 755 "$TMP/service.sh" "$TMP/customize.sh" "$TMP/action.sh" "$TMP/uninstall.sh" "$TMP/bin/wake-client"
chmod 600 "$TMP/config.env"
rm -f "$OUT"
if command -v zip >/dev/null 2>&1; then
  (cd "$TMP" && zip -qr "$OUT" .)
else
  python3 - "$TMP" "$OUT" <<'PYEOF'
import os, sys, zipfile
src, out = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for root, _d, files in os.walk(src):
        for f in files:
            p = os.path.join(root, f)
            z.write(p, os.path.relpath(p, src))
PYEOF
fi
echo "通用模块已生成: $OUT"
