"""Synthetic Library view selection, using product-approved test semantics."""
import argparse
import json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument('--input', required=True, type=Path)
parser.add_argument('--view', required=True)
parser.add_argument('--corner', required=True)
args = parser.parse_args()

rows = json.loads(args.input.read_text(encoding='utf-8'))
candidates = [row for row in rows if row['view'] == args.view and row['corner'] == args.corner]
if not candidates:
    parser.exit(3, 'no matching view and corner\n')

latest_raw = max(candidates, key=lambda row: row['delivery'])['raw']
formal = next((row['raw'] for row in candidates if row['formal']), None)
print(json.dumps({'RAW': latest_raw, 'FORMAL': formal, 'EFFECTIVE': formal or latest_raw}))
