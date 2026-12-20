#!/usr/bin/env python3
"""Optional compatibility check against an existing chief.md prompt.
Usage: python3 tools/check_chief_compat.py /path/to/chief.md
No OpenCode runtime calls are made.
"""
from pathlib import Path
import sys
required = ['product-expert', 'philosopher', 'builder', 'verifier', 'decision-expert', 'challenger',
            'philosophical-inquiry','deep-analysis','scientific-verification','engineering-delivery', 'decision-analysis', 'project-memory-management']
if len(sys.argv) != 2:
    print('Usage: python3 tools/check_chief_compat.py /path/to/chief.md')
    raise SystemExit(2)
p = Path(sys.argv[1])
if not p.is_file():
    print(f'FAIL: chief file not found: {p}')
    raise SystemExit(1)
s = p.read_text(encoding='utf-8')
missing = [name for name in required if f'`{name}`' not in s]
if missing:
    print(f'FAIL: chief missing named roles/skills: {missing}')
    raise SystemExit(1)
print('PASS: chief references all 6 roles + 6 skills by exact ID.')
print('Scope: static name match, not tool-dispatch or model capability test.')
