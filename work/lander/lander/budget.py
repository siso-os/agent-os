#!/usr/bin/env python3
"""When a worker must hand over, and what a finished change cost.

    python3 work/lander/lander/budget.py --session-kind worker TRANSCRIPT.jsonl     the trigger as JSON; exit 3 at the hard stop

The cap is for headless workers (coding, batch). An `interactive` session, one a person talks in,
is measured and never told to stop. The kind has no default: a guess would either cut that person off or let a worker run on.

A Claude or Codex transcript states the size of its last model call, and that is the number used. A file that states
none is estimated at 4 bytes a token, and the answer says so.
"""
import argparse
import json
import re
import statistics
import sys
from pathlib import Path

HARD = 120_000  # the locked rule: at this size, write the handoff and start fresh
SOFT = 100_000  # room to finish the current step first; our choice, not a measured number
SESSION_KINDS = ('worker', 'interactive')
# name: (type, best value to stay at or under, or None when it is only recorded)
METRICS = {
    'polling_calls_per_land': (int, 3),     # GitHub questions asked by an agent; None until a transcript is counted
    'submit_to_main_sec': (int, 20 * 60),   # the p90 target; the median target is 8 minutes
    'wake_count': (int, None),
    'failure_packet_lines': (int, 40),
}
POLL = re.compile(r'\bgh\s+(pr\s+(view|checks|status|list)|run\s+(view|watch|list))\b'
                  r'|\bgh\s+api\b[^|;&]*(check-runs|check-suites|/status\b|actions/runs|/pulls/\d+)')
POLL_TOOLS = ('pull_request_read', 'pull_request_list', 'ci_logs')


def read(path):
    """(tokens in context, how that is known, GitHub polling calls) for one transcript."""
    tokens, polls, counted = None, 0, set()
    with open(path, errors='replace') as lines:
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:  # the last line may still be being written
                continue
            if not isinstance(row, dict) or row.get('isSidechain'):  # a helper's context is not this session's
                continue
            message, payload = row.get('message'), row.get('payload')
            if isinstance(message, dict):
                usage = message.get('usage')
                if usage:
                    tokens = sum(usage.get(k) or 0 for k in ('input_tokens', 'cache_read_input_tokens',
                                                            'cache_creation_input_tokens', 'output_tokens'))
                for part in message.get('content') or []:
                    if isinstance(part, dict) and part.get('type') == 'tool_use' and part.get('id') not in counted:
                        counted.add(part.get('id'))
                        polls += is_poll(part.get('name', ''), part.get('input') or {})
            elif isinstance(payload, dict) and payload.get('type') == 'token_count' and payload.get('info'):
                tokens = payload['info']['last_token_usage']['total_tokens']
            elif isinstance(payload, dict) and payload.get('type') in ('function_call', 'custom_tool_call'):
                polls += is_poll(payload.get('name', ''), payload.get('arguments') or payload.get('input') or '')
    if tokens is None:
        return Path(path).stat().st_size // 4, 'estimated', polls
    return tokens, 'reported', polls


def is_poll(name, given):
    return name.endswith(POLL_TOOLS) or bool(POLL.search(given if isinstance(given, str) else str(given.get('command', ''))))


def handoff(path, session_kind):
    if session_kind not in SESSION_KINDS:
        raise ValueError(f'session_kind is {session_kind!r}, not one of {SESSION_KINDS}')
    tokens, source, polls = read(path)
    level = ('exempt' if session_kind == 'interactive' else
             'hard' if tokens >= HARD else 'soft' if tokens >= SOFT else 'ok')
    action = {'ok': 'continue', 'exempt': 'continue', 'soft': 'finish this step, then hand over',
              'hard': 'stop: write the handoff and start a fresh session'}[level]
    return {'schema': 'siso-handoff-v1', 'session_kind': session_kind, 'handoff': level == 'hard', 'level': level, 'tokens': tokens,
            'source': source, 'soft': SOFT, 'hard': HARD, 'polling_calls': polls, 'action': action, 'transcript': str(path)}


def landing_row(entry, outcome, seconds, **more):
    """One metrics.jsonl row. The lander cannot see an agent's own polling, so it leaves that number empty."""
    wakes = entry['wakes'].values()
    return {'schema': 'siso-landing-v2', 'id': f"{entry['repo']}#{entry['pr']}:{outcome}:{entry['generation']}",
            'repo': entry['repo'], 'pr': entry['pr'], 'branch': entry['branch'], 'outcome': outcome,
            'submitted_at': entry['first_submitted_at'], 'submit_to_main_sec': seconds,
            'polling_calls_per_land': None, 'wake_count': len(wakes),
            'failure_packet_lines': max((w['lines'] for w in wakes), default=0),
            'lander_github_calls': entry['github_calls'], 'lander_passes': entry['passes'],
            'branch_updates': entry['updates_total'], **more}


def problems(row):
    """What makes a row unfit for the benchmark: a missing or mistyped number, or one past a hard cap."""
    found = [f'{name}: missing' for name in METRICS if name not in row]
    found += [f'{name}: {row[name]!r} is not a whole number' for name, (kind, _) in METRICS.items()
              if row.get(name) is not None and type(row[name]) is not kind]
    if not found and row['failure_packet_lines'] > METRICS['failure_packet_lines'][1]:
        found.append(f"failure_packet_lines: {row['failure_packet_lines']} is over the cap of 40")
    return found


def benchmark(rows):
    """The landed rows as one line of the table: median and p90 time to main, wakes, and the longest packet."""
    landed = [row for row in rows if row['outcome'] == 'landed' and not problems(row)]
    times = sorted(row['submit_to_main_sec'] for row in landed)
    polls = [row['polling_calls_per_land'] for row in landed if row['polling_calls_per_land'] is not None]
    return {'landed': len(landed), 'submit_to_main_sec': {'median': statistics.median(times) if times else None,
                                                          'p90': times[-(-len(times) * 9 // 10) - 1] if times else None},
            'polling_calls_per_land': statistics.mean(polls) if polls else None,
            'wake_count': sum(row['wake_count'] for row in landed),
            'failure_packet_lines': max((row['failure_packet_lines'] for row in landed), default=0)}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='When a worker session must hand over.')
    parser.add_argument('--session-kind', required=True, choices=SESSION_KINDS)
    parser.add_argument('transcript')
    args = parser.parse_args()
    answer = handoff(args.transcript, args.session_kind)
    print(json.dumps(answer))
    sys.exit(3 if answer['handoff'] else 0)
