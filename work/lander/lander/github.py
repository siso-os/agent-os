"""Every GitHub call of the landing path, through `gh`. Each one is counted; tests swap the whole class."""
import json
import re
import subprocess

VIEW = 'number,url,state,isDraft,headRefOid,baseRefName,mergeable,mergeStateStatus,mergedAt,mergeCommit,statusCheckRollup'
JOB = re.compile(r'/actions/runs/\d+/job/(\d+)')


class GitHubError(RuntimeError):
    @property
    def rate_limited(self):
        return 'rate limit' in str(self).lower()


class GitHub:
    def __init__(self):
        self.calls = 0

    def gh(self, *args, stdin=None):
        self.calls += 1
        try:
            done = subprocess.run(['gh', *args], input=stdin, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise GitHubError(f'gh {args[0]} {args[1]}: {error}') from error
        if done.returncode:
            raise GitHubError(f'gh {args[0]} {args[1]}: {(done.stderr or done.stdout).strip()[:400]}')
        return done.stdout

    def view(self, repo, pr):
        return json.loads(self.gh('pr', 'view', str(pr), '--repo', repo, '--json', VIEW))

    def required(self, repo, base):
        """The checks GitHub's rulesets and branch protection demand before a merge into `base`."""
        names = set()
        for path, pick in ((f'repos/{repo}/rules/branches/{base}', self._from_rules),
                           (f'repos/{repo}/branches/{base}/protection/required_status_checks', self._from_protection)):
            try:
                names |= pick(json.loads(self.gh('api', path)))
            except GitHubError as error:
                # 404: no such rule. "Upgrade": a private repo on GitHub Free cannot have one. Anything else is unknown.
                if 'HTTP 404' not in str(error) and 'Upgrade to' not in str(error):
                    raise
        return sorted(names)

    @staticmethod
    def _from_rules(rules):
        return {check['context'] for rule in rules if rule['type'] == 'required_status_checks'
                for check in rule['parameters']['required_status_checks']}

    @staticmethod
    def _from_protection(body):
        return set(body.get('contexts', []))

    def parents(self, repo, sha):
        return [p['sha'] for p in json.loads(self.gh('api', f'repos/{repo}/commits/{sha}'))['parents']]

    def job_log(self, repo, url):
        """The log of the Actions job a check points at, or None when it points elsewhere.
        Without the flag gh prints nothing of a log that holds colour codes."""
        job = JOB.search(url or '')
        return self.gh('api', f'repos/{repo}/actions/jobs/{job.group(1)}/logs', '--allow-escape-sequences') if job else None

    def merge(self, repo, pr, sha):
        self.gh('pr', 'merge', str(pr), '--repo', repo, '--squash', '--match-head-commit', sha, '--delete-branch')

    def update_branch(self, repo, pr, sha):
        self.gh('api', '-X', 'PUT', f'repos/{repo}/pulls/{pr}/update-branch', '-f', f'expected_head_sha={sha}')

    def find_pr(self, repo, branch):
        rows = json.loads(self.gh('pr', 'list', '--repo', repo, '--head', branch, '--state', 'open',
                                  '--json', 'number,url,body,baseRefName,isCrossRepository'))
        return next((row for row in rows if not row['isCrossRepository']), None)

    def create_pr(self, repo, branch, base, title, body):
        url = self.gh('pr', 'create', '--repo', repo, '--head', branch, '--base', base, '--title', title,
                      '--body-file', '-', stdin=body).strip().splitlines()[-1]
        return {'number': int(url.rsplit('/', 1)[1]), 'url': url}

    def edit_pr(self, repo, pr, title, body):
        self.gh('pr', 'edit', str(pr), '--repo', repo, '--title', title, '--body-file', '-', stdin=body)
