#!/usr/bin/env python3
"""Check the complete Agent/Skill package for file/name/reference consistency.
Uses stdlib. When PyYAML is available, additionally parses YAML for syntax validity.
Run from any directory: python3 /path/to/package/tools/validate_package.py
"""
from pathlib import Path
import re
import sys

BASE = Path(__file__).resolve().parents[1]
AGENTS = ['chief', 'product-expert', 'system-architect', 'math-algorithm',
          'data-knowledge', 'information-architect', 'information-designer',
          'communication-expert', 'philosopher', 'builder', 'verifier']
SKILLS = ['product-requirements', 'goal-contract', 'system-architecture',
          'mathematical-modeling', 'data-knowledge-engineering',
          'information-architecture', 'information-design',
          'information-communication', 'philosophical-inquiry', 'deep-analysis',
          'scientific-verification', 'engineering-delivery']


def check_frontmatter(path, is_agent):
    text = path.read_text(encoding='utf-8')
    m = re.match(r'\A---\s*\n(.*?)\n---\s*\n', text, flags=re.S)
    assert m, f'No YAML frontmatter: {path}'
    block = m.group(1)
    try:
        import yaml
    except ImportError:
        yaml = None
    if yaml:
        data = yaml.safe_load(block)
        assert isinstance(data,dict), f'Invalid YAML mapping in {path}'
        assert data.get('description'), f'Missing description: {path}'
        if is_agent:
            expected_mode = 'primary' if path.stem == 'chief' else 'subagent'
            expected_task = 'allow' if path.stem == 'chief' else 'deny'
            expected_edit = 'ask' if path.stem in ('chief', 'builder') else 'deny'
            assert data.get('mode') == expected_mode, f'Unexpected agent mode: {path}'
            permissions = data.get('permission', {})
            assert permissions.get('task') == expected_task, f'Unexpected task privilege: {path}'
            assert permissions.get('edit') == expected_edit, f'Unexpected edit privilege: {path}'
        else:
            assert data.get('name') == path.parent.name, f'Skill ID mismatch: {path}'
            assert re.fullmatch('[a-z0-9]+(?:-[a-z0-9]+)*',data['name'])
    else:
        assert re.search(r'^description:\s*\S',block,re.M)
        if is_agent:
            expected_mode = 'primary' if path.stem == 'chief' else 'subagent'
            assert re.search(r'^mode:\s*'+expected_mode+r'\s*$',block,re.M)
            expected_task = 'allow' if path.stem == 'chief' else 'deny'
            expected_edit = 'ask' if path.stem in ('chief', 'builder') else 'deny'
            assert re.search(r'^\s+task:\s*'+expected_task+r'\s*$',block,re.M)
            assert re.search(r'^\s+edit:\s*'+expected_edit+r'\s*$',block,re.M)
        else:
            assert re.search(r'^name:\s*'+re.escape(path.parent.name)+r'\s*$',block,re.M)
    assert len(text) >= 700, f'Suspiciously shallow content: {path}'
    return text


def main():
    n = 0
    actual_agents = {p.stem for p in (BASE/'.opencode/agents').glob('*.md')}
    actual_skills = {p.name for p in (BASE/'.opencode/skills').iterdir() if p.is_dir()}
    assert actual_agents == set(AGENTS), f'Agent inventory mismatch: {actual_agents ^ set(AGENTS)}'
    assert actual_skills == set(SKILLS), f'Skill inventory mismatch: {actual_skills ^ set(SKILLS)}'
    for name in AGENTS:
        p = BASE/'.opencode/agents'/f'{name}.md'
        assert p.is_file(), f'Missing agent: {p}'
        content = check_frontmatter(p, True)
        if name != 'chief':
            assert 'Chief' in content, f'Missing Chief handoff: {p}'
        n += 1
    for name in SKILLS:
        p = BASE/'.opencode/skills'/name/'SKILL.md'
        assert p.is_file(), f'Missing skill: {p}'
        content = check_frontmatter(p, False)
        for rel in re.findall(r'(?<![\w/])(?:references|examples|templates)/[A-Za-z0-9_.-]+\.md',content):
            assert (p.parent/rel).is_file(), f'Missing Skill supporting file {p.parent/rel}'
        n += 1
    # Check selected cross references and obvious labeling errors.
    defs = (BASE/'docs/SKILL_MATRIX.md').read_text(encoding='utf-8')
    for name in AGENTS + SKILLS:
        assert name in defs, f'Missing crosswalk entry: {name}'
    for p in (BASE/'.opencode/agents').glob('*.md'):
        text = p.read_text(encoding='utf-8')
        for skill in SKILLS:
            if f'`{skill}`' in text:
                assert (BASE/'.opencode/skills'/skill/'SKILL.md').is_file()
    forbidden = ['TODO: write', 'PLACEHOLDER', '待补充专家方法']
    for p in (BASE/'.opencode').rglob('*.md'):
        assert not any(token in p.read_text(encoding='utf-8') for token in forbidden), f'Placeholder in {p}'
    print(f'PASS: {len(AGENTS)} agents, {len(SKILLS)} skills, frontmatter, references and crosswalk.')
    print('PyYAML syntax check:', 'enabled' if 'yaml' in sys.modules else 'not installed; minimal frontmatter checks only')
    print('Scope: static package check only; not a live OpenCode/LLM or OS permission test.')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as e:
        print(f'FAIL: {type(e).__name__}: {e}',file=sys.stderr)
        raise SystemExit(1)
