#!/usr/bin/env python3
"""Check the complete Agent/Skill package for file/name/reference consistency.
Uses stdlib. When PyYAML is available, additionally parses YAML for syntax validity.
Run from any directory: python3 /path/to/package/tools/validate_package.py
"""
from pathlib import Path
import json
import re
import sys

BASE = Path(__file__).resolve().parents[1]
AGENTS = ['chief', 'product-expert', 'system-architect', 'math-algorithm',
          'data-knowledge', 'information-architect', 'information-designer',
          'communication-expert', 'philosopher', 'builder', 'verifier',
          'knowledge-architect', 'decision-expert', 'challenger']
NESTED_AGENTS = {
    'system-architect': ('data-knowledge', 'math-algorithm'),
    'information-designer': ('information-architect', 'communication-expert'),
    'knowledge-architect': ('data-knowledge',),
    'decision-expert': (
        'challenger', 'philosopher', 'system-architect',
        'product-expert', 'data-knowledge', 'verifier',
    ),
}
SHARED_READONLY_SHELL = (
    'ls *', 'find *', 'cat *', 'head *', 'tail *', 'wc *', 'grep *', 'pwd',
    'git status *', 'git log *', 'git diff *', 'git rev-parse *', 'git worktree list*', 'git branch *',
)
CHIEF_READONLY_COORD_SHELL = (
    'tools/tt panel *', 'tools/tt doctor *', 'tools/tt coord agent list *',
    'tools/tt coord project status *', 'tools/tt coord policy status *',
    'tools/tt coord decision-ref list *', 'tools/tt coord mail inbox *',
    'tools/tt coord context-pack *',
)
CHIEF_READONLY_SHELL = SHARED_READONLY_SHELL + CHIEF_READONLY_COORD_SHELL
SKILLS = ['product-requirements', 'goal-contract', 'system-architecture',
          'mathematical-modeling', 'data-knowledge-engineering',
          'information-architecture', 'information-design',
          'information-communication', 'philosophical-inquiry', 'deep-analysis',
          'scientific-verification', 'engineering-delivery',
          'llm-wiki-engineering', 'knowledge-capture', 'knowledge-review',
          'knowledge-evaluation', 'frontend-design', 'baseline-ui',
          'ui-ux-pro-max', 'web-design-guidelines', 'playwright', 'decision-analysis',
          'context-management', 'visual-explainer', 'codebase-architecture-review',
          'skill-engineering', 'harness-engineering', 'technical-research',
          'project-steward', 'tool-design', 'performance-engineering',
          'architecture-navigator', 'project-memory-management',
          'memory-consolidation', 'engineering-writing', 'project-verification', 'security-review']


def check_skill_yaml_subset(block, path):
    # The package uses simple YAML mappings. Keep the stdlib check strict
    # about this supported subset so malformed YAML also fails offline.
    keys = set()
    nested_keys = set()
    continuation = None
    has_content = False
    for line in block.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if line.startswith('  '):
            assert not line.startswith('   ') and '\t' not in line, path
            assert continuation, f'Unexpected indentation: {path}'
            if continuation == 'metadata':
                match = re.fullmatch(r'  ([a-z][\w-]*): (.+)', line)
                assert match, f'Invalid metadata field: {path}'
                key, value = match.groups()
                assert key not in nested_keys, f'Duplicate metadata key: {path}'
                nested_keys.add(key)
                check_yaml_scalar(value, path)
            has_content = True
            continue
        assert continuation is None or has_content, f'Empty YAML value: {path}'
        match = re.fullmatch(r'([a-z][\w-]*):(?: (.+))?', line)
        assert match, f'Invalid YAML field: {path}'
        key, value = match.groups()
        assert key not in keys, f'Duplicate key {key}: {path}'
        keys.add(key)
        has_content = False
        if value is None and key == 'metadata':
            continuation = 'metadata'
        elif value in {'|', '|-', '|+', '>', '>-', '>+'} and key == 'description':
            continuation = 'description'
        else:
            assert value is not None, f'Empty YAML value: {path}'
            continuation = None
            if key == 'name':
                assert value == path.parent.name, f'Skill ID mismatch: {path}'
            check_yaml_scalar(value, path)
    assert continuation is None or has_content, f'Empty YAML value: {path}'
    assert {'description', 'name'} <= keys, f'Missing required Skill field: {path}'


def check_yaml_scalar(value, path):
    if value.startswith('"'):
        decoded = json.loads(value)
        assert isinstance(decoded, str) and decoded.strip(), path
    elif value.startswith("'"):
        assert re.fullmatch(r"'(?:[^']|'')+'", value), path
    else:
        assert not re.match(r'[!&*|>@"`%{}\[\],?#:\-]', value), path
        assert not re.search(r':(?:\s|$)|\s#', value), path


def check_frontmatter(path, is_agent):
    text = path.read_text(encoding='utf-8')
    m = re.match(r'\A---\s*\n(.*?)\n---\s*\n', text, flags=re.S)
    assert m, f'No YAML frontmatter: {path}'
    block = m.group(1)
    if is_agent:
        expected_mode = 'primary' if path.stem == 'chief' else 'subagent'
        expected_rules = {
            ('subagent', '*'): 'allow' if path.stem == 'chief' else 'deny',
            ('edit', '*'): 'ask' if path.stem in ('chief', 'builder') else 'deny',
            ('shell', '*'): 'deny' if path.stem in ('decision-expert', 'challenger') else 'ask',
        }
        expected_rules.update((('subagent', agent), 'allow') for agent in NESTED_AGENTS.get(path.stem, ()))
        if path.stem == 'chief':
            expected_rules.update((('shell', cmd), 'allow') for cmd in CHIEF_READONLY_SHELL)
        elif path.stem in ('builder', 'verifier'):
            expected_rules.update((('shell', cmd), 'allow') for cmd in SHARED_READONLY_SHELL)
    try:
        import yaml
    except ImportError:
        yaml = None
    if yaml:
        data = yaml.safe_load(block)
        assert isinstance(data,dict), f'Invalid YAML mapping in {path}'
        assert data.get('description'), f'Missing description: {path}'
        if is_agent:
            assert data.get('mode') == expected_mode, f'Unexpected agent mode: {path}'
            rules = data.get('permissions', [])
            assert 'permission' not in data, f'Expected V2 rules: {path}'
            rules = [(r['action'], r['resource'], r['effect']) for r in rules]
        else:
            assert data.get('name') == path.parent.name, f'Skill ID mismatch: {path}'
            assert re.fullmatch('[a-z0-9]+(?:-[a-z0-9]+)*',data['name'])
    else:
        if is_agent:
            assert re.search(r'^description:\s*\S',block,re.M)
            assert re.search(r'^mode:\s*'+expected_mode+r'\s*$',block,re.M)
            permissions = re.search(r'^permissions:\n((?:  - [^\n]+(?:\n|$))+)', block, re.M)
            assert permissions and not re.search(r'^permission:', block, re.M), path
            rules = re.findall(r'^  - \{action: (\w+), resource: "([\w /*-]+)", effect: (\w+)\}$', permissions[1], re.M)
            assert len(permissions[1].splitlines()) == len(rules), path
        else:
            check_skill_yaml_subset(block, path)
    if is_agent:
        assert len(rules) == len(expected_rules) and {(a, r): e for a, r, e in rules} == expected_rules, path
        subagent_resources = [r for a, r, _ in rules if a == 'subagent']
        assert subagent_resources[0] == '*', f'Broad V2 rule must come before exceptions: {path}'
        shell_resources = [r for a, r, _ in rules if a == 'shell']
        assert shell_resources[0] == '*', f'Broad V2 shell rule must come before exceptions: {path}'
    assert len(text) >= 700, f'Suspiciously shallow content: {path}'
    return text


def main():
    config = json.loads((BASE/'.opencode/opencode.json').read_text(encoding='utf-8'))
    assert config['experimental']['subagent_depth'] == 2, 'Expected two levels of subagent delegation'
    plugins = BASE / '.opencode/plugins'
    entries = {p.relative_to(plugins).as_posix() for p in plugins.rglob('*')
               if p.is_file() and p.suffix in {'.ts', '.js', '.mjs', '.cjs', '.mts', '.cts'}
               and (p.parent == plugins or p.stem == 'index')}
    assert entries == {'thinktank-runtime/index.ts'}, f'Unexpected plugin entry points: {entries}'
    # ID-02: Verify identity-resolver.mjs canonical agent roster matches exact 14-agent manifest!
    resolver_path = BASE / '.opencode/plugins/thinktank-runtime/identity-resolver.mjs'
    if resolver_path.is_file():
        r_text = resolver_path.read_text(encoding='utf-8')
        m = re.search(r'CANONICAL_AGENTS\s*=\s*Object\.freeze\(\[(.*?)\]\)', r_text, re.S)
        assert m, 'Missing CANONICAL_AGENTS in identity-resolver.mjs'
        resolver_agents = set(re.findall(r"'([a-z0-9-]+)'", m.group(1)))
        assert resolver_agents == set(AGENTS), f'identity-resolver.mjs roster mismatch: {resolver_agents ^ set(AGENTS)}'
    for retired in ('tools/goal_loop.py', 'tools/test_goal_loop.py'):
        assert not (BASE / retired).exists(), f'Retired V1 file must not exist: {retired}'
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
    print('PyYAML syntax check:', 'enabled' if 'yaml' in sys.modules else 'not installed; strict Skill frontmatter subset checked')
    print('Scope: static package check only; not a live OpenCode/LLM or OS permission test.')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as e:
        print(f'FAIL: {type(e).__name__}: {e}',file=sys.stderr)
        raise SystemExit(1)
