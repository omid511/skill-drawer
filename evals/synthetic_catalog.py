"""Create a new, isolated parcel dispatch catalog for the example manifests."""

import json
import sys
from pathlib import Path

from skill_drawer.drawer import rebuild_indexes
from skill_drawer.graph import SkillGraph
from tests.test_graph import _write_drawer_skill

# Direct trigger, scoped cue, and a check the agent should apply.
GUIDES = {
    'parcel-plan': ('plan dispatch', 'schedule pickups', 'Check the depot cutoff before assigning a van.'),
    'parcel-weigh': ('weigh parcel', 'measure mass', 'Subtract the empty crate tare.'),
    'parcel-label': ('print label', 'mark carton', 'Keep the barcode clear of seams.'),
    'parcel-sort': ('sort shipments', 'allocate lanes', 'Group consignments by postcode.'),
    'parcel-seal': ('seal package', 'tape edges', 'Close the central seam before the ends.'),
    'parcel-track': ('track delivery', 'locate shipment', 'Compare the latest scan with the depot log.'),
    'parcel-audit': ('audit manifest', 'reconcile totals', 'Flag duplicate tracking numbers.'),
}


def create(state):
    state.mkdir(mode=0o700)
    for slug, (trigger, cue, check) in GUIDES.items():
        fields = {'sources': ['synthetic'], 'tags': ['trigger:' + trigger]}
        if slug == 'parcel-plan':
            fields['branches'] = [f'{key}: {item[0]}' for key, item in GUIDES.items() if key != slug]
            fields['handoffs'] = [f'{key}: {item[1]}' for key, item in GUIDES.items()]
        guide = _write_drawer_skill(
            state, 'agent-ops', 'verification-testing', slug,
            description=f'Use to {trigger} at a depot.', body=check + ' See references/check.md.',
            extra_fm=''.join(f'{key}: {json.dumps(value)}\n' for key, value in fields.items()))
        refs = guide.parent / 'references'
        refs.mkdir()
        (refs / 'check.md').write_text(f'{check} Record the consignment ID.\n', encoding='utf-8')
    rebuild_indexes(state)
    with SkillGraph(state) as graph:
        graph.sync()


if __name__ == '__main__':
    create(Path(sys.argv[1]))
