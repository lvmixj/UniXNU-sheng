#!/usr/bin/env bash
# Device packaging entry with a sheng RAM support check before unixnu release.
# usage: scripts/package.sh [--os 17|26|27|PROFILE] [--no-deps] [--check] [any other unixnu option]
set -euo pipefail
DEVICE=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
UNIXNU=$(python3 - "$DEVICE/board.toml" <<'PY'
import sys, tomllib
package = tomllib.load(open(sys.argv[1], 'rb')).get('package', {})
if 'unixnu' not in package:
    sys.exit('board.toml needs [package] unixnu = "<path of the UniXNU checkout, relative to this repository>"')
print(package['unixnu'])
PY
)
case "$UNIXNU" in /*) ROOT=$UNIXNU ;; *) ROOT=$(cd "$DEVICE/$UNIXNU" && pwd) ;; esac
python3 -B - "$ROOT" "$DEVICE" "$@" <<'PY'
import sys, tomllib
from pathlib import Path
from types import SimpleNamespace

root, device = map(Path, sys.argv[1:3])
sys.path.insert(0, str(root / 'scripts'))
from unixnu.cli import parser
from unixnu.profiles import merge, resolve_os
from unixnu.util import Error, expand

args = parser().parse_args(['release', '-D', str(device), *sys.argv[3:]])
device = expand(args.device)
board = tomllib.loads((device / 'board.toml').read_text())
try:
    profile = resolve_os(SimpleNamespace(root=root), args.os) if args.os else board['board']['os_profile']
except Error as error:
    sys.exit(f'unixnu: {error}')
override = board.get('os_overrides', {}).get(profile, {})
adt = merge(board, override).get('payload', {}).get('adt', {})
if 'owned_memory_max_size' in adt and 'payload.adt.owned_memory_max_size' not in override.get('remove', []):
    required = {
        'scripts/unixnu/devicetree.py': ('owned_memory_max_size', 'darwinboot-memory-max-size'),
        'scripts/unixnu/payload.py': ('owned_memory_max_size',),
        'drivers/DarwinBoot/DarwinBootPkg/Driver/DarwinBoot.c': ('darwinboot-memory-max-size', 'MaxWindowSize'),
        'drivers/DarwinBoot/DarwinBootPkg/Driver/WindowSize.h': ('DarwinWindowMaxValid',),
        'drivers/DarwinBoot/DarwinBootPkg/Driver/MemoryWindow.h': ('DarwinShengExpandedStart',),
    }
    missing = []
    for name, markers in required.items():
        path = root / name
        if not path.is_file() or any(marker not in path.read_text() for marker in markers):
            missing.append(name)
    if missing:
        sys.exit('owned_memory_max_size requires patched UniXNU/DarwinBoot sources: ' + ', '.join(missing) +
                 '\nRun python3 scripts/apply-12g-ram-patches.py --unixnu ' + str(root) +
                 ' --uefi <uefi checkout> --device ' + str(device) + ' before packaging.')
PY
exec python3 "$ROOT/unixnu" release -D "$DEVICE" "$@"
