"""Local-only intake context; tickets never enter reviewer packets."""

import json
from hashlib import sha256

from .staging import _activation_identity, _base, _bundle, _directory, _evidence, _identity, _json, _open_regular, _target


class _Jobs(dict):
    def __init__(self, mode):
        super().__init__()
        self.mode = mode
        self.stages = {}
        self.blocked = {}


def _procedure(rec):
    return rec.body.partition('\n')[2].strip() if rec.body.startswith('# ') else rec.body.strip()


def _script_guide(rec):
    return '## Source Cues' in rec.body.splitlines()


def _check_target(state, ticket, active):
    target = _target(state, ticket)
    if active and active.path.parent != target:
        raise ValueError('proposal conflicts with an active guide in another location')
    if _base(target) != ticket['base_digest']:
        raise ValueError('proposal target changed since staging')


def _activated(state, ticket):
    """Distinguish a verified cleanup retry from a normal or superseded approval."""
    target = _target(state, ticket)
    activation = _activation_identity(_evidence(state, ticket['revision']) / 'activation.json')
    if activation is None:
        return False
    if _identity(target) != activation or _base(target) != ticket['bundle_digest']:
        raise ValueError('activated proposal target changed; cannot finish publication')
    return True


def _declares_conflict(rec, others):
    targets = rec.frontmatter.get('conflicts_with', ())
    if isinstance(targets, str):
        targets = [targets]
    return isinstance(targets, list) and any(str(target).strip().lower() in others for target in targets)


def _approved_guides(state, guides):
    """Recognize unchanged approved bundles regardless of the approval path."""
    root = state / 'skill-sources'
    if not guides or not _directory(root):
        return set()
    approved = set()
    digests = {}
    for retained in root.iterdir():
        completed = retained / 'completed'
        if not _directory(completed):
            continue
        # completed is renamed from skill-proposals/<slug>; the enclosing directory is the revision.
        try:
            stream, _ = _open_regular(completed / 'ticket.json')
            with stream:
                ticket = json.load(stream)
            if ticket.pop('revision') != retained.name or sha256(_json(ticket)).hexdigest() != retained.name:
                continue
            slug = ticket['slug']
            rec = guides.get(slug)
            if not rec or slug in approved or rec.path.parent != _target(state, ticket):
                continue
            if slug not in digests:
                digests[slug] = _bundle(rec.path.parent)
            if ticket['bundle_digest'] == digests[slug]:
                approved.add(slug)
        except (OSError, KeyError, TypeError, ValueError):
            continue
    return approved
