#!/usr/bin/env python3
"""Validate skill and agent manifests plus requirement pins across the suite.

Stdlib only, so it runs before any component's dependencies are installed.

Checks:
  * every skills/<dir>/SKILL.md and agents/agents/*.md has YAML frontmatter
    with a non-empty ``name`` and ``description``
  * skill names are lowercase-hyphenated and match their directory
  * no two skills (or two agents) share a name
  * no package is pinned to two different exact versions (``==``) across the
    requirements files; other differing specifiers (``>=2.25`` vs ``>=2.31``)
    are reported as warnings

Exit codes: 0 = clean, 1 = errors found (or warnings with --strict),
2 = bad usage / root not found.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

NAME_RE = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*$')
FRONTMATTER_RE = re.compile(r'\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)', re.DOTALL)
REQ_RE = re.compile(r'^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(\[[^\]]*\])?\s*([^;#]*)')
MAX_DESCRIPTION = 1024


def parse_frontmatter(text: str) -> dict | None:
    """Return the frontmatter mapping, or None when the file has none.

    Only reads the header block. Handles the flat ``key: value`` form these
    manifests use; quoted values are unquoted.
    """
    match = FRONTMATTER_RE.match(text)
    if not match:
        return None
    data: dict[str, str] = {}
    for raw in match.group(1).splitlines():
        line = raw.rstrip()
        if not line or line.lstrip().startswith('#') or line.startswith((' ', '\t')):
            continue
        key, sep, value = line.partition(':')
        if not sep:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
            value = value[1:-1]
        data[key.strip()] = value
    return data


def read_header(path: Path, limit: int = 16384) -> str:
    with path.open('r', encoding='utf-8', errors='replace') as handle:
        return handle.read(limit)


def check_manifests(paths, kind, root, problems, expect_dir_name):
    seen: dict[str, list[str]] = defaultdict(list)
    count = 0
    for path in paths:
        count += 1
        rel = str(path.relative_to(root))
        meta = parse_frontmatter(read_header(path))
        if meta is None:
            problems.append({'file': rel, 'kind': kind, 'problem': 'missing frontmatter'})
            continue
        name = meta.get('name', '')
        description = meta.get('description', '')
        if not name:
            problems.append({'file': rel, 'kind': kind, 'problem': 'missing name'})
        if not description:
            problems.append({'file': rel, 'kind': kind, 'problem': 'missing description'})
        elif len(description) > MAX_DESCRIPTION:
            problems.append({'file': rel, 'kind': kind,
                             'problem': f'description longer than {MAX_DESCRIPTION} characters'})
        if name:
            if not NAME_RE.match(name):
                problems.append({'file': rel, 'kind': kind,
                                 'problem': f'name {name!r} is not lowercase-hyphenated'})
            if expect_dir_name and name != path.parent.name:
                problems.append({'file': rel, 'kind': kind,
                                 'problem': f'name {name!r} does not match directory {path.parent.name!r}'})
            seen[name].append(rel)
    for name, files in sorted(seen.items()):
        if len(files) > 1:
            problems.append({'file': ', '.join(files), 'kind': kind,
                             'problem': f'duplicate name {name!r}'})
    return count


def requirement_files(root: Path) -> list[Path]:
    files = sorted((root / 'requirements').glob('*.txt')) if (root / 'requirements').is_dir() else []
    files += sorted(p for p in root.glob('*/*/requirements.txt'))
    files += sorted(p for p in root.glob('*/requirements.txt'))
    unique = []
    for path in files:
        if path not in unique and '.git' not in path.parts and 'node_modules' not in path.parts:
            unique.append(path)
    return unique


def check_pins(root: Path, problems: list) -> int:
    pins: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    files = requirement_files(root)
    for path in files:
        rel = str(path.relative_to(root))
        for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(('#', '-')):
                continue
            match = REQ_RE.match(stripped)
            if not match:
                continue
            name = re.sub(r'[-_.]+', '-', match.group(1)).lower()
            spec = re.sub(r'\s+', '', match.group(3))
            if spec:
                pins[name][spec].append(rel)
    for name, specs in sorted(pins.items()):
        if len(specs) > 1:
            detail = '; '.join(f'{spec} in {", ".join(sorted(set(where)))}'
                               for spec, where in sorted(specs.items()))
            exact = [spec for spec in specs if spec.startswith('==')]
            severity = 'error' if exact else 'warning'
            label = 'conflicting pins' if exact else 'differing specifiers'
            problems.append({'file': 'requirements', 'kind': 'requirements',
                             'severity': severity,
                             'problem': f'{label} for {name}: {detail}'})
    return len(files)


def validate(root: Path) -> dict:
    problems: list[dict] = []
    skills = sorted((root / 'skills').glob('*/SKILL.md'))
    agents = sorted((root / 'agents' / 'agents').glob('*.md'))
    counts = {
        'skills': check_manifests(skills, 'skill', root, problems, expect_dir_name=True),
        'agents': check_manifests(agents, 'agent', root, problems, expect_dir_name=False),
        'requirement_files': check_pins(root, problems),
    }
    for problem in problems:
        problem.setdefault('severity', 'error')
    errors = sum(p['severity'] == 'error' for p in problems)
    return {'root': str(root), 'checked': counts, 'problems': problems,
            'errors': errors, 'warnings': len(problems) - errors, 'ok': errors == 0}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--root', default=str(Path(__file__).resolve().parents[1]),
                        help='suite checkout to validate (default: this repo)')
    parser.add_argument('--format', choices=['text', 'json'], default='text')
    parser.add_argument('--strict', action='store_true', help='treat warnings as errors')
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f'error: {root} is not a directory', file=sys.stderr)
        return 2
    report = validate(root)
    if args.format == 'json':
        print(json.dumps(report, indent=2))
    else:
        c = report['checked']
        print(f"Checked {c['skills']} skills, {c['agents']} agents, "
              f"{c['requirement_files']} requirement files")
        for p in report['problems']:
            print(f"  {p['severity']}: [{p['kind']}] {p['file']}: {p['problem']}")
        print(f"{report['errors']} error(s), {report['warnings']} warning(s)")
    failed = report['errors'] or (args.strict and report['warnings'])
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
