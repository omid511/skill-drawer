"""Local policies and detached OpenSSH signatures for immutable source bundles."""
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
import tomllib

from . import settings, staging
from ._platform import HAS_POSIX_PERMS


_LIMIT = 16384


def policies():
    path = settings.path().with_name('trust.toml')
    try:
        stream, mode = staging._open_regular(path)
    except FileNotFoundError:
        return {}
    with stream:
        if HAS_POSIX_PERMS and mode & 0o022:
            raise ValueError('trust.toml must not be writable by group or others')
        data = tomllib.load(stream)
    sources = data.get('sources', {})
    if data.keys() - {'sources'} or not isinstance(sources, dict):
        raise ValueError('expected [sources."SOURCE"] policies in trust.toml')
    signing = {'publisher', 'key', 'signature'}
    for source, policy in sources.items():
        if (not source or not isinstance(policy, dict) or policy.keys() - signing - {'mode'}
                or policy.get('mode') not in ('deny', 'review', 'auto-text')
                or not all(isinstance(v, str) and v.isprintable() and v.strip() for v in policy.values())):
            raise ValueError(f'invalid trust policy for {source}')
        if signing.intersection(policy) and (not signing.issubset(policy)
                or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._@+-]{0,127}', policy['publisher'])
                or not re.fullmatch(r'ssh-ed25519 [A-Za-z0-9+/=]+(?: .*)?', policy['key'])
                or not (Path(policy['signature']).is_absolute() or policy['signature'].startswith('https://'))):
            raise ValueError(f'invalid publisher, key or signature location for {source}')
    return sources


def policy_for(source):
    policy = policies().get(source, {})
    if policy.get('mode') == 'deny':
        raise ValueError(f'source denied by trust policy: {source}')
    return policy


def manifest(edge):
    return {key: edge[key] for key in ('source', 'skill', 'version', 'digest')}


def attach(edge):
    """Only a local policy can select a signature file or endpoint, never a lockfile."""
    edge.pop('signature', None)
    policy = policy_for(edge['source'])
    if 'key' in policy:
        location = policy['signature'].replace('{skill}', edge['skill']).replace('{version}', edge['version'])
        if location.startswith('https://'):
            from .package_sources import _download
            raw, _ = _download(location, monotonic() + 10, _LIMIT)
        else:
            stream, _ = staging._open_regular(Path(location))
            with stream:
                raw = stream.read(_LIMIT + 1)
        edge['signature'] = raw.decode('ascii')
    return verify(edge, policy)


def verify(edge, policy=None):
    if policy is None:
        policy = policy_for(edge['source'])
    report = dict(source=edge['source'], skill=edge['skill'], mode=policy.get('mode', 'default'), verified=False)
    if 'key' not in policy:
        return report
    signature = edge.get('signature')
    if not isinstance(signature, str) or not signature.isascii() or not 0 < len(signature) <= _LIMIT:
        raise ValueError('missing or invalid publisher signature')
    publisher = policy['publisher']
    # Match the CLI's printed manifest including its trailing newline.
    message = (json.dumps(manifest(edge), ensure_ascii=False) + '\n').encode()
    with TemporaryDirectory() as tmp:
        signers, sig = Path(tmp) / 'allowed', Path(tmp) / 'signature'
        signers.write_text(f"{publisher} {policy['key']}\n", encoding='utf-8')
        sig.write_bytes(signature.encode('ascii'))
        try:
            result = subprocess.run(['ssh-keygen', '-Y', 'verify', '-n', 'skill-drawer', '-I', publisher,
                                     '-f', signers, '-s', sig], input=message, timeout=5,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError('publisher verification requires working OpenSSH ssh-keygen') from exc
        if result.returncode:
            raise ValueError(f'invalid source signature for {publisher}')
    return dict(report, verified=True, publisher=publisher)


def automatic(reports, requested):
    return bool(reports) and all(r['mode'] == 'auto-text' or (requested and r['mode'] == 'default') for r in reports)
