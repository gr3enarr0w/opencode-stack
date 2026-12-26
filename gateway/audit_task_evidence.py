"""Audit saved benchmark evidence and TaskMeter JSONL; never rank routes."""
import argparse
import json
import math
import re
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from score_personal_usage import compare

TOKEN_FIELDS = ('prompt_tokens', 'output_tokens', 'cache_read_input_tokens',
                'cache_write_input_tokens', 'reasoning_tokens')
MONEY_FIELDS = ('recorded_cost_usd', 'allowance_usd', 'billed_usd', 'list_cost_usd')
FIELDS = TOKEN_FIELDS + MONEY_FIELDS
FAILURE_SIGNALS = {'repeated_tool_failure', 'check_failed_after_repair'}
INFERENCE_PATHS = {
    '/chat/completions', '/responses', '/messages',
    '/v1/chat/completions', '/v1/responses', '/v1/messages',
}
SAFE_LABEL = re.compile(r'[A-Za-z0-9_.:/-]{1,160}')


def endpoint_path(value):
    if not isinstance(value, str):
        return None
    try:
        path = urlsplit(value).path
    except ValueError:
        return None
    return path if path in INFERENCE_PATHS else None


def safe_label(value):
    if not isinstance(value, str) or not SAFE_LABEL.fullmatch(value):
        return None
    if value.startswith('/') or '//' in value or ':/' in value:
        return None
    return value


def measure(rows):
    totals = {}
    for field in FIELDS:
        values = [r.get(field) for r in rows]
        if any(v is not None and (type(v) not in (int, float) or not math.isfinite(v) or v < 0) for v in values):
            raise ValueError('Invalid ' + field)
        if field in TOKEN_FIELDS and any(v is not None and type(v) is not int for v in values):
            raise ValueError('Token counts must be integers')
        total = sum((Decimal(str(v)) for v in values if v is not None), Decimal(0))
        totals[field] = {'known_sum': (None if all(v is None for v in values) else
                                        float(total) if field in MONEY_FIELDS else int(total)),
                         'missing_count': sum(v is None for v in values)}
    return totals


def report(roster, evidence, attempts, token_mix=None, outcomes=()):
    coverage = compare(roster, evidence, token_mix)
    coverage['models'].sort(key=lambda model: model['alias'])
    roster_rows = roster['data'] if isinstance(roster, dict) else roster
    expected = {r['id']: r.get('variant') for r in roster_rows if isinstance(r, dict)}
    variants = Counter()
    for model in coverage['models']:
        quality = model['quality'] or {}
        variant = quality.get('variant')
        version = quality.get('index_version', evidence.get('intelligence_index_version'))
        requested = expected.get(model['alias'])
        status = ('unscored' if quality.get('index') is None else
                  'unspecified' if not variant or not requested else
                  'exact' if variant == requested else 'mismatch')
        variants[version, variant, status] += 1
        model['benchmark_evidence'] = {
            'requested_variant': requested, 'variant_match': status,
            'variant': quality.get('variant'), 'index_version': quality.get('index_version', evidence.get('intelligence_index_version')),
            'source_date': quality.get('source_date', evidence.get('as_of')),
            'sample_count': quality.get('sample_count'), 'source': quality.get('source'),
            'index': quality.get('index'), 'match_status': model['identity_match']['status']}
    coverage['variant_coverage'] = [
        dict(index_version=version, variant=variant, status=status, count=count)
        for (version, variant, status), count in variants.items()]
    verified = {}
    for record in outcomes:
        if not record.get('task') or record['task'] in verified:
            raise ValueError('Expected one outcome per unique task')
        verified[record['task']] = record
    tasks = defaultdict(list)
    timings = defaultdict(list)
    for row in attempts:
        if not row.get('task') or not row.get('task_hash'):
            raise ValueError('Each attempt must have a task and task_hash')
        tasks[(row['task_hash'], row['task'])].append(row)
        seconds = row.get('response_time_seconds')
        if seconds is not None:
            if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
                raise ValueError('Invalid response_time_seconds')
            # Never pool measurements across unknown hosts or model identities.
            endpoint, model = endpoint_path(row.get('endpoint')), safe_label(row.get('backend'))
            if not endpoint or not model:
                continue
            key = (endpoint, model, safe_label(row.get('deployment')),
                   safe_label(row.get('reasoning_effort')), row.get('prompt_tokens'))
            timings[key].append((row.get('at'), seconds))
    result = []
    task_counts = Counter(task for _, task in tasks)
    for (owner, task), rows in sorted(tasks.items()):
        if task in verified and task_counts[task] != 1:
            raise ValueError('Ambiguous task ID in verification records')
        signals = [r.get('outcome_signal') for r in rows if r.get('kind') == 'primary' and r.get('outcome_signal')]
        last = signals[-1] if signals else None
        outcome = 'verified_success_signal' if last == 'verified_success' else ('failure_signal' if last in FAILURE_SIGNALS else 'unknown')
        record = verified.get(task, {})
        if record:
            if record.get('execution') == 'succeeded' and record.get('observed_check') == 'passed':
                outcome = 'verified_success'
            elif record.get('execution') == 'failed' or record.get('observed_check') == 'failed':
                outcome = 'failed'
            else:
                outcome = 'unknown'
        result.append({'task_hash': owner, 'task': task, 'attempts': len(rows), 'totals': measure(rows),
                       'outcome': outcome, 'outcome_signals': signals,
                       'statuses': [r.get('status') for r in rows],
                       'observations': [{
                           'at': r.get('at'), 'kind': r.get('kind'), 'status': r.get('status'),
                           'model': safe_label(r.get('model')),
                           'backend': safe_label(r.get('backend')),
                           'deployment': safe_label(r.get('deployment')),
                           'reasoning_effort': safe_label(r.get('reasoning_effort')),
                           'fallback_depth': r.get('fallback_depth'),
                           'prompt_tokens': r.get('prompt_tokens'),
                           'response_time_seconds': r.get('response_time_seconds'),
                           'endpoint': endpoint_path(r.get('endpoint'))} for r in rows]})
    latency = []
    for key, samples in timings.items():
        dates = sorted(at for at, _ in samples if isinstance(at, str))
        latency.append(dict(zip(('endpoint', 'model', 'deployment', 'effort', 'input_tokens'), key),
                            sample_count=len(samples), window_start=dates[0] if dates else None,
                            window_end=dates[-1] if dates else None,
                            missing_timestamps=len(samples)-len(dates),
                            mean_seconds=sum(v for _, v in samples)/len(samples)))
    totals = measure(attempts)
    cost = totals['recorded_cost_usd']
    passed = sum(t['outcome'] == 'verified_success' for t in result)
    unmatched_outcomes = len(set(verified) - set(task_counts))
    complete = (passed and not unmatched_outcomes and not cost['missing_count'] and
                all(t['outcome'] in ('verified_success', 'failed') for t in result))
    return {'benchmark': coverage, 'tasks': result, 'overall_totals': totals,
            'verified_tasks': passed, 'unmatched_outcomes': unmatched_outcomes,
            'recorded_usd_per_verified_task': cost['known_sum'] / passed if complete else None,
            'ungrouped_timing_count': sum(r.get('response_time_seconds') is not None and
                                          (not endpoint_path(r.get('endpoint')) or not safe_label(r.get('backend')))
                                          for r in attempts),
            'response_times': latency, 'missing_response_time_count': sum(r.get('response_time_seconds') is None for r in attempts),
            'note': ('Known sums exclude missing measurements. Cost per verified task requires at least one verified task, '
                     'usage for every outcome, a recorded cost for every attempt, and a verified success or failure '
                     'for every task with usage. Recorded amounts are not confirmed provider debits. '
                     'Outcome signals are client-reported; HTTP success is not task verification. '
                     'Response-time groups keep only validated endpoint paths and safe labels, with missing '
                     'deployment, effort, input size or timestamps left null. Cross-host latency and outcome '
                     'rates are not scored. No route scoring is performed.')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--roster', type=Path, required=True)
    parser.add_argument('--evidence', type=Path, required=True)
    parser.add_argument('--attempts', type=Path, required=True)
    parser.add_argument('--outcomes', type=Path, help='Optional OpenCode task outcome JSONL')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--uncached-input-tokens', type=int)
    parser.add_argument('--output-tokens', type=int)
    args = parser.parse_args()
    if (args.uncached_input_tokens is None) != (args.output_tokens is None):
        parser.error('Pass both token counts or neither')
    mix = None if args.uncached_input_tokens is None else {'input': args.uncached_input_tokens, 'output': args.output_tokens}
    rows = [json.loads(line) for line in args.attempts.read_text().splitlines() if line.strip()]
    outcomes = [json.loads(line) for line in args.outcomes.read_text().splitlines() if line.strip()] if args.outcomes else []
    result = report(json.loads(args.roster.read_text()), json.loads(args.evidence.read_text()), rows, mix, outcomes)
    with args.output.open('x') as f:
        json.dump(result, f, indent=2, allow_nan=False)
        f.write('\n')


if __name__ == '__main__':
    main()
