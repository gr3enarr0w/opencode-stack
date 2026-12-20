"""Conservative, auditable matching of route IDs to benchmark evidence."""

import re


def _normalize_separators(name):
    return re.sub(r'[-_. ]+', '-', name.lower()).strip('-')


def normalized(name):
    name = name.lower()
    if name.startswith('opencode-go-'):
        name = name[len('opencode-go-'):]
    return _normalize_separators(name)


def resolve(name, intelligence, aliases=None, *, observed_model=None,
            operator_prefixes=None):
    """Resolve a model ID, requiring a current observation for rolling aliases."""
    if operator_prefixes is None:
        operator_prefixes = {}
    if not isinstance(operator_prefixes, dict):
        raise ValueError('Operator prefixes must be a dict')
    seen = set()
    for prefix, source in operator_prefixes.items():
        if (
            not isinstance(prefix, str)
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*-', prefix)
            or prefix.lower() in seen
            or not isinstance(source, str)
            or not source.strip()
        ):
            raise ValueError('Expected unique operator prefixes ending in a dash and a source')
        seen.add(prefix.lower())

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
    elif observed_model is not None and (name in intelligence or entry):
        target = name if name in intelligence else entry['target']
        if not isinstance(observed_model, str) or normalized(observed_model) != normalized(target):
            return {'status': 'observation_mismatch', 'target': None, 'candidates': [target]}
    if expected is None and name in intelligence:
        return {'status': 'exact', 'target': name, 'candidates': [name]}
    if entry:
        return {'status': 'evidence_alias', 'target': entry['target'],
                'source': entry['source'], 'candidates': [entry['target']]}

    direct = normalized(name)
    stripped = {}
    for prefix in sorted(operator_prefixes, key=lambda p: (-len(p), p.lower(), p)):
        head = name[:len(prefix)]
        if head.isascii() and head.lower() == prefix.lower():
            # Normalize the remainder without stripping another prefix.
            remainder = _normalize_separators(name[len(prefix):])
            if remainder:
                stripped.setdefault(remainder, prefix)

    candidates = []
    selected_prefix = None
    for key in intelligence:
        identity = normalized(key)
        if identity == direct or identity in stripped:
            candidates.append(key)
            selected_prefix = None if identity == direct else stripped[identity]
    candidates.sort()
    if len(candidates) > 1:
        return {'status': 'ambiguous', 'target': None, 'candidates': candidates}
    # Check the resolved release, allowing an observation to repeat the original
    # route ID. A conflicting observation can veto a match but never select one.
    if observed_model is not None:
        accepted = {direct}
        if len(candidates) == 1:
            accepted.add(normalized(candidates[0]))
        if not isinstance(observed_model, str) or normalized(observed_model) not in accepted:
            return {'status': 'observation_mismatch', 'target': None,
                    'candidates': candidates or [name]}
    if len(candidates) == 1:
        result = {'status': 'normalized', 'target': candidates[0], 'candidates': candidates}
        if selected_prefix is not None:
            result.update(prefix=selected_prefix, source=operator_prefixes[selected_prefix])
        return result
    return {'status': 'unmatched', 'target': None, 'candidates': []}
