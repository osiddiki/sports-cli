#!/bin/sh
# Rebuild sportscli/tv-compat.js, the page's script for old smart-TV browsers, after changing PAGE in web.py.
# It keeps the core-js polyfills at the top of the file and translates the page's script to ES5 below them.
# Needs Node.js; Babel is fetched into a temporary folder. tests/test_web.py fails while the file is out of date.
set -eu
cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
(cd "$work" && npm init -y >/dev/null && npm install --silent --no-audit --no-fund @babel/core@7 @babel/preset-env@7)
python3 - "$work/page.js" <<'PY'
import sys
from sportscli import web
open(sys.argv[1], 'w', encoding='utf-8').write(web.page_script())
PY
cat > "$work/build.js" <<'JS'
const babel = require('@babel/core'), fs = require('fs'), crypto = require('crypto');
const page = fs.readFileSync(process.argv[2], 'utf8'), file = process.argv[3], old = fs.readFileSync(file, 'utf8');
const marker = '\n// page script ';
const at = old.indexOf(marker) >= 0 ? old.indexOf(marker) : old.indexOf('function _toConsumableArray');
const {code} = babel.transformSync(page, {babelrc: false, configFile: false, compact: true, comments: false, sourceType: 'script',
  presets: [[require.resolve('@babel/preset-env'), {targets: {ie: '11'}, modules: false}]]});
fs.writeFileSync(file, old.slice(0, at).trimEnd() + marker + crypto.createHash('sha256').update(page).digest('hex') + '\n' + code + '\n');
JS
node "$work/build.js" "$work/page.js" sportscli/tv-compat.js
node --check sportscli/tv-compat.js
echo "Rebuilt sportscli/tv-compat.js"
