"""Validate and deterministically export reviewed skill-routing JSONL records."""
import argparse
import json
import re
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path

CLASSES = {'single', 'complementary', 'alternative', 'incompatible', 'no-skill'}
SPLITS = {'train', 'validation', 'held-out'}


def read_jsonl(path):
    rows = []
    for number, line in enumerate(Path(path).read_text(encoding='utf-8').splitlines(), 1):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f'{path}:{number}: {exc}') from exc
    return rows


def normalized(task):
    return ' '.join(re.findall(r'\w+', task.casefold()))


def validate(rows, threshold=0.9):
    ids = set()
    scenarios = {}
    groups = {split: [] for split in SPLITS}
    for row in rows:
        required = (
            'id', 'task', 'split', 'class', 'expected_skills', 'expected_mode',
            'rejection_reasons', 'source', 'skill_families', 'stage',
        )
        if not isinstance(row, dict) or any(key not in row for key in required):
            raise ValueError('Missing required fields')
        strings = ('id', 'task', 'source', 'split', 'class', 'expected_mode', 'stage')
        if not all(isinstance(row[key], str) and row[key].strip() for key in strings):
            raise ValueError('Record identifiers, task, source, split, class, mode and stage must be non-empty strings')
        record_id = row['id']
        if record_id in ids:
            raise ValueError(f'Duplicate id: {record_id}')
        ids.add(record_id)
        split, label = row['split'], row['class']
        if split not in SPLITS or label not in CLASSES:
            raise ValueError(f'{record_id}: invalid split or class')
        for key in ('expected_skills', 'rejection_reasons', 'skill_families', 'rejected_skills'):
            if key == 'rejected_skills' and key not in row:
                continue
            values = row[key]
            if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
                raise ValueError(f'{record_id}: {key} must be a list of non-empty strings')
            if len(values) != len(set(values)):
                raise ValueError(f'{record_id}: duplicate {key}')
        if set(row['expected_skills']) & set(row.get('rejected_skills', [])):
            raise ValueError(f'{record_id}: expected and rejected skills overlap')
        expected_mode = 'any' if label == 'alternative' else 'all'
        if row['expected_mode'] != expected_mode:
            raise ValueError(f'{record_id}: {label} requires expected_mode={expected_mode}')
        count = len(row['expected_skills'])
        if ((label == 'no-skill' and count != 0) or
                (label == 'single' and count != 1) or
                (label in {'alternative', 'complementary'} and count < 2) or
                (label == 'incompatible' and (count < 1 or not row['rejection_reasons']))):
            raise ValueError(f'{record_id}: invalid expected skills or rejection reasons for {label}')
        if count and not row['skill_families']:
            raise ValueError(f'{record_id}: expected skills require declared families')
        if 'scenario_id' in row:
            scenario = row['scenario_id']
            if not isinstance(scenario, str) or not scenario.strip():
                raise ValueError(f'{record_id}: scenario_id must be a non-empty string')
            if scenarios.setdefault(scenario, split) != split:
                raise ValueError(f'Cross-split leakage: scenario {scenario}')
        task = normalized(row['task'])
        groups[split].append((record_id, task, set(row['skill_families']), set(row['expected_skills']) | set(row.get('rejected_skills', []))))

    leaks = []
    for left, right in (('train', 'validation'), ('train', 'held-out'), ('validation', 'held-out')):
        for right_id, right_task, right_families, right_skills in groups[right]:
            matcher = SequenceMatcher(None, '', right_task)
            for left_id, left_task, left_families, left_skills in groups[left]:
                families = sorted(left_families & right_families)
                skills = sorted(left_skills & right_skills)
                overlap = bool(families or skills)
                total = len(left_task) + len(right_task)
                if not overlap and total and 2 * min(len(left_task), len(right_task)) < threshold * total:
                    continue
                matcher.set_seq1(left_task)
                if not overlap and matcher.quick_ratio() < threshold:
                    continue
                # SequenceMatcher can choose different blocks in reverse. Split
                # assignment must not determine whether a pair passes the cutoff.
                similarity = max(matcher.ratio(), SequenceMatcher(None, right_task, left_task).ratio())
                if overlap or similarity >= threshold:
                    leaks.append({'ids': [left_id, right_id], 'overlapping_families': families,
                                  'overlapping_skills': skills, 'task_similarity': round(similarity, 4)})
    return sorted(leaks, key=lambda leak: leak['ids'])


def export(rows, output):
    leaks = validate(rows)
    if leaks:
        raise ValueError('Cross-split leakage: ' + json.dumps(leaks, sort_keys=True))
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    coverage = {}
    for split in sorted(SPLITS):
        selected = sorted((r for r in rows if r['split'] == split), key=lambda r: r['id'])
        (output / f'{split}.jsonl').write_text(''.join(json.dumps(r, sort_keys=True, ensure_ascii=False) + '\n' for r in selected), encoding='utf-8')
        counts = Counter(r['class'] for r in selected)
        coverage[split] = {c: counts[c] for c in sorted(CLASSES)}
    (output / 'coverage.json').write_text(json.dumps(coverage, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    return coverage


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', action='append', required=True, help='Reviewed JSONL input (repeatable)')
    parser.add_argument('--output', required=True)
    parser.add_argument('--skillret', help='Directory containing pinned SkillRet JSONL files')
    args = parser.parse_args()
    rows = [row for path in args.input for row in read_jsonl(path)]
    if args.skillret:
        from skill_sources import skillret_rows
        rows.extend(skillret_rows(args.skillret))
    print(json.dumps(export(rows, args.output), indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
