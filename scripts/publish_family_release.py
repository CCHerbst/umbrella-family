#!/usr/bin/env python3
"""Test, build, and publish a new beta to the existing download-only repository.

Usage: python scripts/publish_family_release.py --version 6.8.01+family.11 --publish
Requires gh auth and Python with requests/Pillow installed for the test suite.
No source commits or source-repository pushes are made by this command.
"""
import argparse
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from build_family_release import ROOT, PUBLIC_REPO, build, release_number


def run(*args, cwd=ROOT):
    subprocess.run(args, cwd=cwd, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', required=True)
    parser.add_argument('--publish', action='store_true', help='Explicitly authorize a public push')
    args = parser.parse_args()
    release_number(args.version)
    for module in ('requests', 'PIL'):
        if importlib.util.find_spec(module) is None:
            parser.error('Install requests and Pillow in your test environment before releasing')
    run(sys.executable, '-m', 'unittest', 'discover', '-s', 'tests')
    folder = Path(tempfile.mkdtemp(prefix='umbrella-family-release-'))
    site = folder / 'site'
    build(site, args.version)
    print('Validated build: %s' % site, flush=True)
    if not args.publish:
        print('Not published. Add --publish to push a new release.')
        return
    clone = folder / 'distribution'
    run('gh', 'repo', 'clone', PUBLIC_REPO, str(clone))
    head = subprocess.run(['git', 'rev-parse', '--verify', 'HEAD'], cwd=clone,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if head.returncode:
        run('git', 'symbolic-ref', 'HEAD', 'refs/heads/main', cwd=clone)
    branch = subprocess.check_output(['git', 'branch', '--show-current'], cwd=clone).decode().strip()
    if branch != 'main':
        raise SystemExit('Expected distribution default branch main; inspect before publishing')
    release = clone / 'release.json'
    if release.exists():
        old_version = json.loads(release.read_text())['version']
        if release_number(args.version) <= release_number(old_version):
            raise SystemExit('Use a strictly newer beta version; published releases are immutable')
    for path in site.rglob('*'):
        if not path.is_file():
            continue
        destination = clone / path.relative_to(site)
        if path.suffix == '.zip' and destination.exists() and destination.read_bytes() != path.read_bytes():
            raise SystemExit('Refusing to overwrite a published ZIP: ' + str(destination))
    # Overlay rather than delete: preserve historical ZIPs and corresponding source.
    shutil.copytree(site, clone, dirs_exist_ok=True)
    run('git', 'add', '--all', cwd=clone)
    run('git', '-c', 'user.name=Umbrella Family releases', '-c',
        'user.email=umbrella-family@users.noreply.github.com', 'commit', '-m',
        'Publish Umbrella Family beta ' + args.version, cwd=clone)
    run('git', 'push', 'origin', 'main', cwd=clone)
    print('Pushed release. Check the GitHub Pages deployment and hosted checksums before announcing it.')


if __name__ == '__main__':
    main()
