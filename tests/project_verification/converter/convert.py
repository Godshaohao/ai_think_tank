"""Convert a synthetic text export into ordinary JSON line records."""
import argparse
import json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument('--input', required=True, type=Path)
args = parser.parse_args()

rows = [
    {'line': position, 'text': text}
    for position, text in enumerate(args.input.read_text(encoding='utf-8').splitlines(), 1)
]
print(json.dumps(rows))
