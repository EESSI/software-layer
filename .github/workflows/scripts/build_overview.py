#!/usr/bin/env python3
"""
Create an overview of which targets have been built for a pull request, based on the job comments
posted by the build bots.

This script does not talk to GitHub itself: the workflow (check_build_overview.yml) collects the input,
and updates the check run with the result.

Each expected target (EESSI version, CPU target, optional accelerator target) gets exactly one state,
determined by the most recently submitted job for it:

  current  : successful build of the latest commit of the pull request
  older    : successful build of an earlier commit (or of an unknown commit)
  building : job is queued or running
  failed   : job did not succeed
  missing  : no job at all

Expected targets are derived from the easystack files that are changed by the pull request.

Job comments are only trusted if their author is a bot (GitHub App) account, since anyone can post a
comment that looks like a job comment. Additional accounts can be trusted with --extra-accounts.
"""
import argparse
import json
import re
import sys
import tomllib

# These regular expresions need to be updated if bot comment format changes
NAME = r'[A-Za-z0-9_./-]+'
# Captures the EESSI version
INSTANCE_RE = re.compile(rf'^New job on instance `{NAME}` for repository `eessi\.io-(\d+\.\d+)-software`')
# Captures the CPU targets (and optional accelerators)
BUILD_FOR_RE = re.compile(rf'^Building for: `({NAME})`(?:.*accelerator `([A-Za-z0-9_./+-]+)`)?')
# Captures the commit SHA used to build from
COMMIT_RE = re.compile(r'^Commit SHA: `?([0-9a-f]{40})`?')
# Captures the job state (submitted etc) and final status (SUCCESS/FAILED)
JOB_ROW_RE = re.compile(r'^\|[^|]*\|(submitted|received|released|running|finished)\|(.*)\|\s*$')

# maximum length of the summary of a check run
MAX_SUMMARY_LENGTH = 65535

# states, in the order in which they are listed in the summary
STATES = ['failed', 'missing', 'building', 'older', 'current']
ICONS = {'failed': ':x:', 'missing': ':grey_question:', 'building': ':hourglass:', 'older': ':warning:',
         'current': ':white_check_mark:'}


def parse_job_comment(comment):
    """
    Parse a job comment of a build bot; returns None if the comment is not a job comment.
    A single job can build for multiple accelerator targets.
    """
    lines = (comment.get('body') or '').splitlines()
    instance = INSTANCE_RE.match(lines[0]) if lines else None
    if not instance:
        return None

    job = {
        'version': instance.group(1),
        'cpu': None,
        'accels': [None],
        'commit': None,
        'finished': False,
        'success': False,
        'url': comment['html_url'],
        'created_at': comment['created_at'],
        'author': comment['user']['login'],
        'by_bot': comment['user']['type'] == 'Bot',
    }
    for line in lines[1:]:
        build_for = BUILD_FOR_RE.match(line)
        commit = COMMIT_RE.match(line)
        row = JOB_ROW_RE.match(line)
        if build_for:
            job['cpu'] = build_for.group(1)
            if build_for.group(2):
                job['accels'] = build_for.group(2).split('+')
        elif commit:
            job['commit'] = commit.group(1)
        elif row and row.group(1) == 'finished':
            job['finished'] = True
            summary = re.search(r'<summary>(.*?)</summary>', row.group(2))
            # Typically we have "SUCCESS" in the summary.group(2), but if there was no summary match,
            # just fallback to trying to match the whole row.group(2).
            job['success'] = 'SUCCESS' in (summary.group(1) if summary else row.group(2))

    return job if job['cpu'] else None


def expected_targets(changed_files, targets):
    """
    Determine which targets are expected to be built, based on the changed easystack files.
    Returns a set of (version, cpu, accelerator) tuples, accelerator being None for CPU-only builds.
    """
    expected = set()
    for path in changed_files:
        match = re.match(r'^easystacks/software\.eessi\.io/(\d+\.\d+)/(.*)\.yml$', path)
        # Skip if this is not an easystack file (doesn't match the above pattern) or if the version captured is not
        # present in the provided targets list
        if not match or match.group(1) not in targets['cpu_targets']:
            continue
        # Get the version of EESSI from this easystack's file path
        version = match.group(1)
        # match.group(2) is e.g. accel/nvidia/foo, this splits it into a list
        dirs = match.group(2).split('/')[:-1]

        # Flattens the CPU targets into one list, in the TOML they are grouped by family
        # {'aarch64': ['aarch64/a64fx', ...], 'x86_64': ['x86_64/amd/zen2', ...]}
        cpus = [cpu for family in targets['cpu_targets'][version].values() for cpu in family]

        # restrict the CPU targets if the location of the easystack file says so:
        # arch_specific/<family>/ or additional_arch/<family>/<microarchitecture>/
        if 'arch_specific' in dirs[:-1]:
            family = dirs[dirs.index('arch_specific') + 1]
            # Keep only CPU targets matching the arch_specific family
            cpus = [cpu for cpu in cpus if cpu.startswith(f'{family}/')]
        elif 'additional_arch' in dirs:
            extra = dirs[dirs.index('additional_arch') + 1:][:2]
            # If there were 2 directory levels after additional_arch, they were family and microarchitecture
            # In that case, keep only CPU targets matching the specific family + microarchitecture
            cpus = [cpu for cpu in cpus
                    if len(extra) == 2 and cpu.startswith(f'{extra[0]}/') and cpu.endswith(f'/{extra[1]}')]

        if 'accel' in dirs[:-1]:
            # This is an accelerator build, get the list of target accelerators for this EESSI version (accel_targets)
            # Then, add the EESSI version, CPU and accelerator names as a tuple to 'expected'
            vendor = dirs[dirs.index('accel') + 1]
            accel_targets = targets['accelerator_targets'].get(version, {})
            # Then, for every CPU, get a CPU specific list - or otherwise the default
            for cpu in cpus:
                for accel in accel_targets.get(cpu, accel_targets.get('default', [])):
                    # Retain only the accelerators from accel_targets that match the vendor in the easystack directory
                    # path
                    if accel.startswith(f'{vendor}/'):
                        expected.add((version, cpu, accel))
        else:
            # This is not an accelerator build, just add al the CPU targets we have collected
            expected.update((version, cpu, None) for cpu in cpus)

    return expected


def target_state(job, head_sha):
    """Determine the state of a target, based on the most recent job for it (None if there is no job)."""
    if job is None:
        return 'missing'
    if not job['finished']:
        return 'building'
    # Job is finished, not succesful
    if not job['success']:
        return 'failed'
    # Job is finished, succesful, but could be outdated
    return 'current' if job['commit'] == head_sha else 'older'


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--targets', required=True, help="TOML file with supported targets")
    parser.add_argument('--targets-relation', required=True,
                        help="how the commit that provided the targets file relates to the main branch "
                             "(status of the GitHub compare API: identical, behind, ahead or diverged, "
                             "or same-targets if the targets file is the same as the one on the main branch)")
    parser.add_argument('--targets-commit', required=True,
                        help="software-layer-scripts commit that provided the targets file")
    parser.add_argument('--comments', required=True,
                        help="JSON file with the PR comments (list of comments, or list of pages of comments)")
    parser.add_argument('--changed-files', required=True, help="file listing the files changed by the PR")
    parser.add_argument('--head-sha', required=True, help="latest commit of the PR")
    parser.add_argument('--repo', default='EESSI/software-layer', help="repository of the PR, used for links")
    parser.add_argument('--extra-accounts', default='',
                        help="space-separated list of accounts to trust in addition to bot accounts")
    parser.add_argument('--summary', required=True, help="file to append the Markdown summary to")
    parser.add_argument('--check-run', required=True, help="file to write the check run update (JSON) to")
    parser.add_argument('--run-url', required=True, help="URL of the workflow run, which shows the full table")
    args = parser.parse_args()

    # Open the three inputs: list of EESSI build targets (TOML), the list of files changed in the PR (plain text)
    # and the PR comments (json)
    with open(args.targets, 'rb') as fh:
        targets = tomllib.load(fh)
    with open(args.changed_files) as fh:
        changed_files = fh.read().splitlines()
    with open(args.comments) as fh:
        comments = json.load(fh)
    # gh --slurp returns a list of pages, each a list of comments. This flattens it
    if comments and isinstance(comments[0], list):
        comments = [comment for page in comments for comment in page]

    extra_accounts = args.extra_accounts.split()
    jobs, ignored_accounts = [], set()
    # Map parses comments one-by-one, filter drops the 'None's: comments that weren't bot reports
    for job in filter(None, map(parse_job_comment, comments)):
        # Only retain comments made by bots, if the author is listed in extra_accounts
        if job['by_bot'] or job['author'] in extra_accounts:
            jobs.append(job)
        else:
            ignored_accounts.add(job['author'])

    # keep only the most recently submitted job for each target (sorted by the time the comment was created)
    latest = {}
    for job in sorted(jobs, key=lambda job: job['created_at']):
        for accel in job['accels']:
            latest[(job['version'], job['cpu'], accel)] = job

    expected = expected_targets(changed_files, targets)
    # without changed easystack files there is no way to tell what is expected,
    # so just report on what has been built, which is provided by set(latest)
    # (and never report success in that case)
    known_expectation = bool(expected)
    rows = expected if known_expectation else set(latest)
    states = {target: target_state(latest.get(target), args.head_sha) for target in rows}
    counts = {state: list(states.values()).count(state) for state in STATES}

    # Build the summary status reported for the check
    details = [f"{counts[state]} {state}" for state in ['failed', 'missing', 'older', 'building'] if counts[state]]
    title = ', '.join([f"{counts['current']}/{len(states)} current"] + details)
    if not known_expectation:
        title = f"no easystacks changed: {title}"

    # the check run stays in progress as long as something is being built; 'action_required' means that there
    # is nothing to wait for, but that the overview is not complete either
    conclusion = None
    if not counts['building']:
        if counts['failed']:
            conclusion = 'failure'
        elif known_expectation and counts['current'] == len(states):
            conclusion = 'success'
        else:
            conclusion = 'action_required'

    # The PR author could modify the targets file through an unmerged commit. Never report success in that case,
    # but change the conclusion to action_required - a reviewer should first check and merge that commit
    unmerged_targets = args.targets_relation not in ('identical', 'behind', 'same-targets')
    if unmerged_targets:
        title = f"{title}, software-layer-scripts commit not on main"
        if conclusion == 'success':
            conclusion = 'action_required'

    # Builds a markdown table based on the information gathered so far
    def table(selection, state_of):
        lines = ["| State | EESSI | CPU target | Accelerator | Built from |", "|---|---|---|---|---|"]
        order = sorted(selection, key=lambda t: (STATES.index(state_of[t]), t[0], t[1], t[2] or ''))
        for target in order:
            version, cpu, accel = target
            job = latest.get(target)
            built_from = ''
            if job:
                commit = job['commit']
                built_from = f"[{commit[:7] if commit else 'unknown commit'}]({job['url']})"
                if commit and commit != args.head_sha:
                    url = f"https://github.com/{args.repo}/compare/{commit}...{args.head_sha}"
                    built_from += f" ([changes since]({url}))"
            lines.append(f"| {ICONS[state_of[target]]} {state_of[target]} | {version} | {cpu} | "
                         f"{accel or '-'} | {built_from} |")
        return lines

    # Build the actual summary that we will pass to the check
    summary = [f"Latest commit: `{args.head_sha}`", "", title, ""]
    if unmerged_targets:
        url = f"https://github.com/EESSI/software-layer-scripts/commit/{args.targets_commit}"
        summary += [f":warning: `bot/software_layer_scripts_commit` points to [`{args.targets_commit[:7]}`]({url}), "
                    "which is not on the `main` branch of software-layer-scripts and has a different list of targets. "
                    "The list of expected targets used by this build overview comes from that commit. However, since "
                    "it is not part of main, it is treated as untrusted, and we report 'action required'. Please make "
                    "sure to merge that commit first.", ""]
    # Build the table of expected targets and their build status
    if states:
        summary += table(states, states)
    # Build a table of targets that were unexpected, i.e. that are not on the targets list
    unexpected = set(latest) - rows
    if unexpected:
        unexpected_states = {target: target_state(latest[target], args.head_sha) for target in unexpected}
        summary += ["", "### Builds for targets that are not expected", ""]
        summary += table(unexpected, unexpected_states)
    # If any job comments matched the bot's job pattern, but came from invalid accounts, put it in the report
    if ignored_accounts:
        summary += ["", "Job comments from these accounts were ignored: "
                    + ', '.join(f"`{account}`" for account in sorted(ignored_accounts))]

    # Truncate if needed
    summary = '\n'.join(summary) + '\n'
    if len(summary) > MAX_SUMMARY_LENGTH:
        note = f"\n\n(table truncated, see the [summary of the workflow run]({args.run_url}) for the full table)\n"
        short_summary = summary[:MAX_SUMMARY_LENGTH - len(note)].rsplit('\n', 1)[0] + note
    else:
        short_summary = summary

    check_run = {'status': 'in_progress', 'output': {'title': title, 'summary': short_summary}}
    if conclusion:
        check_run.update({'status': 'completed', 'conclusion': conclusion})

    # Append the summary to the workflow's run page, in case it is truncated
    with open(args.summary, 'a') as fh:
        fh.write(f"## Build overview\n\n{summary}")
    # Write the json that will be used to update the check
    with open(args.check_run, 'w') as fh:
        json.dump(check_run, fh)
    print(f"{conclusion or 'in progress'}: {title}")


if __name__ == '__main__':
    sys.exit(main())
