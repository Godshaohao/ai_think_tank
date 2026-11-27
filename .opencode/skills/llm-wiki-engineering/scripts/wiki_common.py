"""Tiny dependency-free helpers for a local, trusted demo wiki.

Not a YAML parser, ACL service, PDF reader, or security sandbox.
"""
from __future__ import annotations
import json
import re
from pathlib import Path

KEY_RE = re.compile(r'^([A-Za-z_][\w-]*):\s*(.*?)\s*$')
MD_LINK_RE = re.compile(r'(?<!!)\[[^\]]+\]\(([^)]+)\)')


def load_json(path: Path, key: str):
    obj = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(obj, dict) or not isinstance(obj.get(key), list):
        raise ValueError(f'{path} must contain JSON object with list key {key!r}')
    return obj[key]


def parse_frontmatter(md: str) -> dict:
    """Limited frontmatter: scalars on a single line, deliberately no multiline YAML."""
    if not md.startswith('---\n'):
        raise ValueError('missing YAML-style frontmatter')
    mark = md.find('\n---\n', 4)
    if mark < 0:
        raise ValueError('frontmatter closing marker missing')
    meta = {}
    for line in md[4:mark].splitlines():
        if not line.strip() or line.strip().startswith('#'):
            continue
        m = KEY_RE.match(line)
        if not m:
            raise ValueError(f'unsupported frontmatter line: {line!r}')
        key, value = m.groups()
        if key in meta:
            raise ValueError(f'duplicate frontmatter key: {key}')
        meta[key] = value.strip('"\'')
    return meta


def safe_json_dump(obj):
    return json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True)


def is_relative_within(base: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def iter_pages(wiki: Path):
    page_dir = wiki / 'pages'
    if not page_dir.is_dir():
        return []
    return sorted(page_dir.glob('*.md'))


def link_target(base_md: Path, link: str):
    if link.startswith(('http:', 'https:', 'mailto:', '#')):
        return None
    link = link.split('#', 1)[0].split('?', 1)[0].strip()
    if not link:
        return None
    return (base_md.parent / link).resolve()
