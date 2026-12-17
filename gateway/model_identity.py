"""Conservative, auditable matching of route IDs to benchmark evidence."""

import re


def normalized(name):
    name = name.lower()
    if name.startswith('opencode-go-'):
        name = name[len('opencode-go-'):]
    return re.sub(r'[-_. ]+', '-', name).strip('-')


def resolve(name, intelligence, aliases=None, *, observed_model=None):
    """Resolve a model ID, requiring a current observation for rolling aliases."""
    aliases = aliases or {}
    entry = aliases.get(name)
    if name in aliases and (
        not isinstance(entry, dict)
        or not isinstance(entry.get('source'), str)
        or not entry['source'].strip()
        or not isinstance(entry.get('target'), str)
        or entry['target'] not in intelligence
    ):
        raise ValueError('Alias requires a source and an existing intelligence target')
    expected = entry.get('observed_model') if entry else None
    if expected is not None and (not isinstance(expected, str) or not expected.strip()):
        raise ValueError('Alias requires a nonempty observed model ID')
    if normalized(name).endswith('-latest') or expected is not None:
        if expected is None or observed_model != expected:
            return {'status': 'rolling_alias_unverified', 'target': None, 'candidates': []}
    elif name in intelligence:
        return {'status': 'exact', 'target': name, 'candidates': [name]}
    if entry:
        return {'status': 'evidence_alias', 'target': entry['target'],
                'source': entry['source'], 'candidates': [entry['target']]}
    candidates = sorted(key for key in intelligence if normalized(key) == normalized(name))
    if len(candidates) == 1:
        return {'status': 'normalized', 'target': candidates[0], 'candidates': candidates}
    return {'status': 'ambiguous' if candidates else 'unmatched',
            'target': None, 'candidates': candidates}
