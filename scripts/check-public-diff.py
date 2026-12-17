#!/usr/bin/env python3
"""Reject common private data in staged additions; never print matching text."""
import re
import subprocess
import sys


RULES = {
    'private network address': r'\b(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})\b',
    'hardware address': r'\b(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}\b',
    'device identifier': r'/dev/serial/' + r'by-id/[^\s\x22\x27]+',
    'personal filesystem path': r'(?:/(?:home|Users)/[^/\s\x22\x27]+|[A-Z]:[\\/]Users[\\/][^\\/\s\x22\x27]+)',
    'private key': r'-----BEGIN (?:OPENSSH |RSA |EC |DSA )?PRIVATE KEY-----',
    'access token': r'\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-(?:proj-)?[A-Za-z0-9_-]{20,})\b',
    'credential assignment': r'(?i)\b(?:password|passwd|api_key|access_token|client_secret)\s*[:=]\s*[\x22\x27][^\x22\x27]{4,}[\x22\x27]',
}
EMAIL = re.compile(r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}')
PRIVATE_NAMES = {'PI-PROJECT.md', 'PI-ACCESS.md', '.env'}


def findings(text):
    found = [label for label, rule in RULES.items() if re.search(rule, text)]
    for match in EMAIL.finditer(text):
        domain = match.group().rsplit('@', 1)[1].lower()
        if domain not in {'example.invalid', 'example.com', 'example.org', 'example.net'}:
            found.append('email address')
            break
    return found


def main():
    names = subprocess.check_output(
        ['git', 'diff', '--cached', '--name-only', '-z', '--diff-filter=ACMR']
    ).decode().split('\0')
    failures = []
    for name in filter(None, names):
        if name.rsplit('/', 1)[-1] in PRIVATE_NAMES or name.startswith(('.local/', '.ssh/', '.codex/', '.venv/', 'logs/', 'captures/', 'deployment/')):
            failures.append((name, 'private runtime file'))
            continue
        blob = subprocess.check_output(['git', 'show', ':' + name])
        if b'\0' in blob:
            failures.append((name, 'binary addition requires separate privacy review'))
            continue
        diff = subprocess.check_output([
            'git', 'diff', '--cached', '--no-ext-diff', '--no-color',
            '--unified=0', '--', name,
        ]).decode(errors='replace')
        additions = '\n'.join(line[1:] for line in diff.splitlines()
                              if line.startswith('+') and not line.startswith('+++'))
        failures.extend((name, label) for label in findings(additions))
    for name, label in failures:
        print(f'Privacy check: {name}: {label}; matching content withheld.', file=sys.stderr)
    if failures:
        return 1
    print('Staged additions passed the public-data check.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
