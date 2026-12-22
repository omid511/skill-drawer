"""Versioned skill sources. The normal review queue owns every activation."""
from __future__ import annotations

from difflib import unified_diff
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from . import catalog, package_audit, package_trust, staging, upstream
from .drawer import (_format_frontmatter, _parse_frontmatter, _validate_slug, discover_skills,
                     drawer_root, find_broken_links, load_skill_file, rebuild_indexes)
from .graph import SkillGraph
from .neighborhood import _atomic_write
from .package_merge import merge_text, replace_section, section
from .package_sources import MissingBundles


def add_commands(commands):
    def command(name, help, *, write=False, aliases=()):
        parser = commands.add_parser(name, help=help, aliases=aliases)
        parser.set_defaults(package_write=write, operation=name)
        if write:
            parser.add_argument('--dry-run', action='store_true', help='preview without changing the drawer')
        return parser

    command('list', 'list active, unmanaged and pending skills', aliases=['ls'])
    doctor = command('doctor', 'check installed digests, dependencies, links, integrations and source snapshots')
    doctor.add_argument('--skill', help='check only this active skill and its prerequisites')
    command('why', 'show sources and reverse dependencies').add_argument('slug')
    command('discover', 'locate existing agent skill installations')
    for name in ('add', 'track', 'info', 'manifest'):
        p = command(name, {'add': 'stage a new skill', 'track': 'record a source for an active guide',
                           'info': 'inspect an installed skill or a remote source without installing',
                           'manifest': 'print the exact source manifest for detached signing'}[name],
                    write=name in ('add', 'track'))
        if name == 'track':
            p.add_argument('slug')
            p.add_argument('--into', help='merge into this heading instead of the same upstream heading')
            p.add_argument('--body', action='store_true', help='merge the upstream body instead of watching for drift')
            p.add_argument('--accept-version', help='acknowledge this exact reviewed version of a watch-only source')
        elif name == 'add':
            selection = p.add_mutually_exclusive_group()
            selection.add_argument('--name', help='local name, including for plain text and web pages')
            selection.add_argument('--all', action='store_true', help='stage every skill in the source')
            p.add_argument('--list', action='store_true', help='only list available skill names')
            p.add_argument('--description', help='set the local retrieval description')
        p.add_argument('source', help='skill name (add/info), owner/repo, GitHub or skills.sh URL, public web page, ZIP or local directory')
        p.add_argument('--skill', help='choose a skill in a collection')
        p.add_argument('--ref', help='branch, tag, commit or content digest')
        p.add_argument('--section', help='follow only the contents of a Markdown or HTML heading')
        p.add_argument('--snapshot', type=Path, help='read exported page text or HTML from this file on each check')
    for name in ('outdated', 'update'):
        p = command(name, 'check upstream changes' if name == 'outdated' else 'merge upstream changes into review proposals',
                    write=name == 'update', aliases=['check'] if name == 'outdated' else [])
        p.add_argument('slug', nargs='?', help='skill or upstream skill name (default: all)')
        p.add_argument('--source', help='only this recorded source')
        p.add_argument('--diff', action='store_true', help='include the upstream text diff')
        if name == 'update':
            p.add_argument('--trust-text', action='store_true', help='also publish clean text-only updates from trusted sources')
            p.add_argument('--semantic', action='store_true', help='reconcile watched upstream changes with local prose')
            p.add_argument('--probe', action='append', default=[], help='require retrieval on this test prompt (repeatable)')
            p.add_argument('--model-backend', choices=('omp', 'agy', 'openai', 'google', 'openrouter', 'api'),
                           help='send source and local text to this reviewer for semantic edits (requires --semantic)')
    for name in ('pin', 'unpin', 'rollback', 'remove'):
        p = command(name, {'pin': 'freeze the current version', 'unpin': 'resume tracking changes',
                           'rollback': 'stage the previous snapshot, including after removal',
                           'remove': 'archive a managed skill without deleting its original'}[name], write=True)
        p.add_argument('slug')
    for name in ('lock', 'restore'):
        p = command(name, 'export a portable lock and objects' if name == 'lock' else 'stage exact locked content offline',
                    write=True, aliases=['install'] if name == 'restore' else [])
        p.add_argument('file', type=Path, nargs='?', default=Path('skills.lock.json'))


def _index(state):
    root = state / 'skill-packages'
    if staging._directory(root) and (root / 'index.json').exists():
        return _read(root / 'index.json')
    return {'packages': {}, 'history': {}}


def _read(path):
    stream, _ = staging._open_regular(path)
    with stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError(f'invalid package data: {path}')
    return data


def _save(state, index):
    root = state / 'skill-packages'
    staging._directory(root)
    root.mkdir(exist_ok=True, mode=0o700)
    _atomic_write(root / 'index.json', staging._json(index))


def _objects(state):
    return state / 'skill-packages' / 'objects'


def _object(root, digest):
    if not re.fullmatch('[a-f0-9]{64}', digest):
        raise ValueError('invalid package digest')
    path = root / digest
    if staging._bundle(path) != digest:
        raise ValueError(f'changed package snapshot: {digest}')
    return path


def _store(root, bundle, digest):
    if not re.fullmatch('[a-f0-9]{64}', digest):
        raise ValueError('invalid package digest')
    staging._directory(root)
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    target = root / digest
    if staging._directory(target):
        return _object(root, digest)
    with TemporaryDirectory(dir=root) as tmp:
        draft = Path(tmp) / 'bundle'
        draft.mkdir()
        if staging._bundle(bundle, draft) != digest:
            raise ValueError('bundle changed while saving snapshot')
        draft.rename(target)
    return target


def _active(state):
    root = drawer_root(state)
    if not staging._directory(root / 'drawers'):
        return {}
    records, _ = discover_skills([root])
    result = {r.slug: r for r in records}
    if len(result) != len(records):
        raise ValueError('duplicate active skill names')
    return result


def _requires(rec):
    names = rec.frontmatter.get('requires') or []
    return [_validate_slug(x.strip().lower()) for x in ([names] if isinstance(names, str) else names)]


def _deps(state, active, replacement=None):
    deps = {slug: set(_requires(rec)) for slug, rec in active.items()}
    if replacement:
        deps[replacement['slug']] = set(replacement['requires'])
    with SkillGraph(state, read_only=True) as graph:
        for src, dst in graph.db.execute("SELECT src,dst FROM edges WHERE origin IN ('explicit','manual') AND relation='requires'"):
            if src in deps:
                deps[src].add(dst)
    return deps


def _order(recipes, available):
    ordered = []
    visiting = set()
    done = set(available) - recipes.keys()

    def visit(name):
        if name in done:
            return
        if name in visiting:
            raise ValueError(f'dependency cycle at {name}')
        if name not in recipes:
            raise ValueError(f'missing required skill: {name}')
        visiting.add(name)
        for dep in recipes[name]:
            visit(dep)
        visiting.remove(name)
        done.add(name)
        ordered.append(name)

    for name in recipes:
        visit(name)
    return ordered


def _validate_package(pkg):
    for field in ('slug', 'domain', 'subcategory'):
        _validate_slug(pkg[field])
    if pkg['slug'] == 'skill-drawer' or not isinstance(pkg['origins'], list) or not pkg['origins']:
        raise ValueError('invalid package identity or missing origins')
    for edge in pkg['origins']:
        if (edge['mode'] not in ('bundle', 'section', 'watch') or not isinstance(edge['source'], str)
                or not re.fullmatch('[0-9a-f]{40}|[0-9a-f]{64}', edge['version'])):
            raise ValueError('invalid package origin')
        _validate_slug(edge['skill'])


def check_package(state, inputs):
    pkg = inputs['package']
    _validate_package(pkg)
    reports = [package_trust.verify(edge) for edge in pkg['origins']]
    if reports != inputs.get('trust', reports):
        raise ValueError('source trust policy changed; discard and stage again')
    current = _index(state)['packages'].get(pkg['slug'])
    if current not in (inputs['previous'], pkg):
        raise ValueError('package metadata changed during review')
    for edge in pkg['origins']:
        _object(_objects(state), edge['digest'])
    _object(_objects(state), pkg['digest'])
    active = _active(state)
    deps = _deps(state, active, pkg)
    _order({name: deps[name] for name in _closure(deps, pkg['slug'])}, ())


def _closure(deps, name):
    seen = set()
    stack = [name]
    while stack:
        item = stack.pop()
        if item not in seen:
            if item not in deps:
                raise ValueError(f'missing required skill: {item}')
            seen.add(item)
            stack.extend(deps[item])
    return seen


def activated(state, ticket):
    inputs = ticket['inputs']
    pkg = inputs['package']
    slug = ticket['slug']
    index = _index(state)
    if index['packages'].get(slug) == pkg:
        return
    if inputs['previous']:
        index['history'].setdefault(slug, []).append(inputs.get('rollback', inputs['previous']))
    index['packages'][slug] = pkg
    _save(state, index)


def _guide(bundle):
    return (bundle / 'SKILL.md').read_bytes().decode('utf-8-sig').replace('\r\n', '\n')


def _slug(text):
    return re.sub('[^a-z0-9]+', '-', text.lower()).strip('-')[:64].rstrip('-')


def _source(source, ref, snapshot, scratch, *, known_commit=None, prior=None):
    from .package_sources import fetch, page_snapshot
    dest = scratch / 'source'
    dest.mkdir()
    if snapshot:
        canonical, version, bundles = page_snapshot(source, Path(snapshot), dest, ref)
    else:
        canonical, version, bundles = fetch(source, dest, ref=ref, known_commit=known_commit, prior=prior)
    # Keep the moving tree selector, not the resolved commit URL, for subsequent updates.
    if canonical.startswith('https://github.com/') and ('/tree/' in canonical or '/blob/' in canonical):
        canonical = source.split('#')[0].split('?')[0]
    found = {}
    paths = {}
    for bundle in bundles:
        raw = _guide(bundle)
        fm, _ = _parse_frontmatter(raw)
        name = fm.get('name') or bundle.name
        if name == 'skill' and not fm.get('name'):
            tail = Path(urlsplit(canonical).path).stem
            name = tail if tail and tail.lower() != 'skill' else urlsplit(canonical).hostname
        slug = _slug(str(name)) or 'web-' + sha256(canonical.encode()).hexdigest()[:10]
        if slug in found:
            raise ValueError(f'ambiguous source skill name: {slug}; use a narrower URL')
        found[slug] = bundle
        paths[slug] = Path(*bundle.relative_to(dest).parts[1:], 'SKILL.md').as_posix()
    return canonical, version, found, paths


def _edge(source, version, name, bundle, args, mode, paths):
    return dict(source=source, version=version, skill=name, path=paths[name], digest=staging._bundle(bundle), mode=mode,
                ref=args.ref, section=args.section, into=getattr(args, 'into', None) or (args.section if args.operation == 'track' else None),
                snapshot=str(args.snapshot.absolute()) if args.snapshot else None)


def _single(found, name):
    if name is None and len(found) == 1:
        return next(iter(found))
    if name not in found:
        raise ValueError('choose --skill from: ' + ', '.join(found))
    return name


def _prepare(bundle, edge, slug, description, dest):
    dest.mkdir(parents=True)
    raw = _guide(bundle)
    meta, body = _parse_frontmatter(raw)
    if edge['mode'] == 'section':
        body = section(raw, edge['section'])
        meta = {}
    else:
        staging._bundle(bundle, dest)
    if not body.strip():
        raise ValueError(f'empty skill body: {slug}')
    desc = description or meta.get('description') or next((line.strip('# ') for line in body.splitlines() if line.strip('# ')), slug)[:280]
    # Preserve upstream YAML (including nested metadata) instead of reserializing the drawer's subset.
    fields = {'name': slug, 'description': desc}
    if not meta.get('sources'):
        fields['sources'] = [edge['source'].split('?')[0]]
    if meta:
        header, rest = re.split(r'(?m)^---[ \t]*\r?$', raw, maxsplit=2)[1:]
        for field in ('name', 'description'):
            if meta.get(field) == fields[field]:
                del fields[field]
            else:
                header = re.sub(rf'(?m)^{field}:.*\n(?:[ \t]+.*\n)*', '', header)
        raw = '---\n' + _format_frontmatter(fields)[4:-3] + header.lstrip('\r\n') + '---' + rest
    else:
        raw = _format_frontmatter(fields) + '\n\n' + body
    (dest / 'SKILL.md').write_text(raw.replace('\r\n', '\n'), encoding='utf-8', newline='\n')
    return dest


def _risks(rec, old, findings=None):
    if findings is None:
        findings = package_audit.scan(rec, old)
    risks = list(dict.fromkeys(row['rule'] for row in findings))
    if any(find_broken_links(rec).values()):
        risks.append('check broken or escaping local links')
    return risks


def _authorized(inputs):
    if inputs.get('semantic', {}).get('review_only'):
        return False
    old = inputs['previous']['origins']
    changed = [report for edge, report in zip(inputs['package']['origins'], inputs['trust'], strict=True)
               if edge not in old]
    return package_trust.automatic(changed, inputs['trust_text'])


def _stage(state, pkg, candidate, previous, old, dry, *, trust=None, semantic=None, upstream_findings=()):
    from . import approval
    rec = staging._record(candidate, pkg)
    if not rec.description or not rec.body.strip():
        raise ValueError('missing skill description or body')
    pkg = dict(pkg, digest=staging._bundle(candidate), requires=_requires(rec))
    _validate_package(pkg)
    reports = [package_trust.verify(edge) for edge in pkg['origins']]
    findings = package_audit.scan(rec, old)
    findings.extend(upstream_findings)
    risks = _risks(rec, old, findings)
    result = dict(slug=rec.slug, package=pkg, risks=risks, findings=findings, trust=reports, staged=False)
    if semantic:
        result['semantic'] = semantic
    if dry:
        return result
    _store(_objects(state), candidate, pkg['digest'])
    if old:
        actual = staging._bundle(old.path.parent)
        _store(_objects(state), old.path.parent, actual)
    inputs = dict(package=pkg, previous=previous, risks=risks, findings=findings, trust=reports, trust_text=bool(trust))
    if semantic:
        inputs['semantic'] = semantic
    if old and previous and actual != previous['digest']:
        inputs['rollback'] = dict(previous, digest=actual, requires=_requires(old))
    result.update(staging.stage(state, rec, kind='package', force=bool(old), inputs=inputs))
    if trust is not None and old and not risks and _authorized(inputs):
        check = approval.inspect(state, result['revision'])
        if (not check['approval_blocker'] and check['risks'] == ['replaces an active bundle']
                and len(check['files']) == 1 and _same_header(rec, old)):
            reason = 'Explicit --trust-text update' if trust else 'Source policy permits clean text updates'
            result.update(approval.approve(state, result['revision'], reason, trusted_update=True))
            result['staged'] = False
    return result


def _same_header(rec, old):
    return rec.raw.removesuffix(section(rec.raw, None)) == old.raw.removesuffix(section(old.raw, None))


def _add(state, args, index, active, scratch):
    op = args.operation
    if op == 'info' and args.source in active:
        rec = active[args.source]
        pkg = index['packages'].get(rec.slug)
        return dict(slug=rec.slug, installed=True, description=rec.description, package=pkg,
                    trust=[package_trust.verify(e) for e in pkg['origins']] if pkg else [],
                    findings=package_audit.scan(rec, None))
    listing = None
    if op == 'add' and args.source in active and not Path(args.source).exists():
        raise ValueError(f'already installed: {args.source}; use track or update')
    if (op in ('add', 'info') and re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', args.source)
            and not Path(args.source).is_symlink() and not Path(args.source).exists()):
        if args.snapshot:
            raise ValueError('use an explicit page URL with --snapshot')
        listing = catalog.resolve(args.source, active)
        if args.skill and args.skill != args.source:
            raise ValueError('catalog name does not match --skill')
        args.skill = args.source
        args.source = listing['url']
    if op != 'manifest':
        package_trust.policy_for(args.source)
    source, version, found, paths = _source(args.source, args.ref, args.snapshot, scratch)
    if op in ('info', 'manifest'):
        name = _single(found, args.skill)
        edge = _edge(source, version, name, found[name], args, 'bundle', paths)
        if op == 'manifest':
            return package_trust.manifest(edge)
        report = package_trust.attach(edge)
        rec = load_skill_file(found[name] / 'SKILL.md')
        return dict(slug=name, installed=name in active, listing=listing, description=rec.description,
                    origin=edge, trust=report, findings=package_audit.scan(rec, None))
    package_trust.policy_for(source)
    if args.operation == 'track':
        if args.slug not in active:
            raise ValueError(f'not an active skill: {args.slug}')
        old = active[args.slug]
        name = _single(found, args.skill)
        mode = 'section' if args.body or args.section or args.into else 'watch'
        edge = _edge(source, version, name, found[name], args, mode, paths)
        report = package_trust.attach(edge)
        if mode == 'section':
            section(_guide(found[name]), edge['section'])
            section(old.raw, edge['into'])
        actual = staging._bundle(old.path.parent)
        pkg = index['packages'].get(args.slug, dict(slug=old.slug, domain=old.domain, subcategory=old.subcategory,
                                                   digest=actual, requires=_requires(old), pinned=False, origins=[]))
        previous = next((e for e in pkg['origins'] if (e['source'], e['skill'], e['section'], e['into']) ==
                         (source, name, edge['section'], edge['into'])), None)
        if args.accept_version:
            if not previous or previous['mode'] != 'watch' or mode != 'watch':
                raise ValueError('only an existing watch-only source can be acknowledged')
            if version != args.accept_version or previous['snapshot'] != edge['snapshot'] or previous['ref'] != edge['ref']:
                raise ValueError('source changed since review; check outdated --diff again')
            pkg['origins'].remove(previous)
        elif previous:
            raise ValueError('source is already tracked; use update')
        if not args.dry_run:
            _store(_objects(state), found[name], edge['digest'])
            _store(_objects(state), old.path.parent, actual)
            pkg['origins'].append(edge)
            index['packages'][old.slug] = pkg
            _save(state, index)
        return dict(slug=old.slug, origin=edge, tracked=not args.dry_run, trust=report)
    if args.list:
        return dict(source=source, version=version, skills=sorted(found))
    if args.all and (args.skill or args.section):
        raise ValueError('choose --all or one skill/section')
    names = list(found) if args.all else [_single(found, args.skill)]
    plans = {}
    for name in names:
        primary = not args.all and name == names[0]
        slug = _validate_slug((args.name if primary else None) or name)
        if slug in active or slug in index['packages']:
            raise ValueError(f'already installed: {slug}; use track or update')
        edge = _edge(source, version, name, found[name], args, 'section' if primary and args.section else 'bundle', paths)
        package_trust.attach(edge)
        description = args.description if primary else None
        candidate = _prepare(found[name], edge, slug, description, scratch / 'draft' / slug)
        rec = load_skill_file(candidate / 'SKILL.md')
        pkg = dict(slug=slug, domain=rec.domain, subcategory=rec.subcategory, requires=_requires(rec), pinned=False,
                   origins=[edge], description=description)
        _validate_package(pkg)
        plans[slug] = pkg, candidate, found[name]
        for dep in pkg['requires']:
            if dep not in active and dep not in names and dep in found:
                names.append(dep)
    results = []
    for slug in _order({k: p[0]['requires'] for k, p in plans.items()}, active):
        pkg, candidate, original = plans[slug]
        if not args.dry_run:
            _store(_objects(state), original, pkg['origins'][0]['digest'])
        results.append(_stage(state, pkg, candidate, None, None, args.dry_run))
    return {'skills': results, **({'listing': listing} if listing else {})}


def _merge_bundle(base, draft, incoming):
    """Merge files independently. Never guess at a binary edit, delete/edit or mode conflict."""
    from .approval import _files
    before, local, after = map(_files, (base, draft, incoming))
    for name in sorted(before.keys() | after.keys()):
        a, b, c = before.get(name), local.get(name), after.get(name)
        if a == c or b == c:
            continue
        path = draft / name
        if (a or c)['type'] == 'directory':
            if c is None:
                continue
            if b is None and a is None:
                path.mkdir()
                continue
            raise ValueError(f'conflicting directory: {name}')
        if b == a:
            if c is None:
                path.unlink()
                continue
            if c['type'] != 'file':
                raise ValueError(f'file type changed: {name}')
            path.write_bytes((incoming / name).read_bytes())
            from ._platform import safe_chmod
            safe_chmod(path, 0o600 | c['executable'])
        elif all(x and x['type'] == 'file' for x in (a, b, c)) and a['executable'] == c['executable']:
            values = [(d / name).read_bytes() for d in (base, draft, incoming)]
            if any(b'\0' in v or v.count(b'\n') > 20000 for v in values):
                raise ValueError(f'conflicting binary or large file: {name}')
            path.write_bytes(merge_text(*(v.decode().replace('\r\n', '\n') for v in values)).encode())
        else:
            raise ValueError(f'conflicting changes to {name}')
    for name in sorted(before.keys() - after.keys(), reverse=True):
        path = draft / name
        if before[name]['type'] == 'directory' and path.is_dir() and not any(path.iterdir()):
            path.rmdir()


def _refresh(state, args, pkg, active, scratch, cache, runner):
    slug = pkg['slug']
    if slug not in active:
        raise ValueError('managed skill missing from active drawer')
    old = active[slug]
    dry = args.operation == 'outdated' or args.dry_run
    plan = dict(slug=slug, pinned=pkg['pinned'], changes=[], status='current')
    edges = list(pkg['origins'])
    reconciled = []
    upstream_findings = []
    review_only = False
    draft = scratch / slug
    for i, edge in enumerate(edges):
        if args.source and edge['source'] != args.source:
            continue
        if args.slug and args.slug not in (slug, edge['skill']):
            continue
        package_trust.policy_for(edge['source'])
        key = edge['source'], edge['ref'], edge['snapshot']
        prior = _object(_objects(state), edge['digest'])
        cached = cache.get(key)
        before = _guide(prior)
        name = edge['skill']
        change = dict(source=edge['source'], skill=name, section=edge['section'], into=edge['into'],
                      previous=edge['version'], mode=edge['mode'])
        event = None
        try:
            if cached is None or (not cached[2] and cached[1] != edge['version']):
                folder = scratch / f'.fetch-{slug}-{i}'
                folder.mkdir()
                cache[key] = _source(*key, folder, known_commit=edge['version'], prior=prior)
            _, version, found, paths = cache[key]
        except MissingBundles as missing:
            version = missing.version
            candidates = ((_slug(str(_parse_frontmatter(raw)[0].get('name') or Path(path).parent.name)),
                           path, raw) for path, raw in missing.guides)
            event = upstream.lineage(edge, before, candidates, incomplete=missing.incomplete)
        else:
            if not found:  # unchanged Git commit
                continue
            bundle = found.get(name)
            moved = bundle and edge.get('path', paths[name]) != paths[name]
            if bundle:
                digest = staging._bundle(bundle)
                if not moved and digest == edge['digest']:
                    continue
                after = _guide(bundle)
            if not bundle or moved or len(found) > 1:
                candidates = ((n, paths[n], _guide(b)) for n, b in found.items())
                evidence = upstream.lineage(edge, before, candidates)
                if not bundle or moved or evidence['event'] == 'split':
                    event = evidence
        change['version'] = version
        if edge['mode'] == 'section':
            before = section(before, edge['section'])
            if not event:
                try:
                    after = section(after, edge['section'])
                except ValueError as exc:
                    event = dict(event='section-unavailable', error=str(exc))
                else:
                    if before == after:
                        continue
        change['impact'] = upstream.impact(edge, old.raw, before, None if event else after)
        if event:
            change.update(event)
            plan['changes'].append(change)
            continue
        updated = dict(edge, digest=digest, version=version, path=paths[name])
        report = package_trust.attach(updated)
        change['trust'] = report
        prior_rec, next_rec = (load_skill_file(p / 'SKILL.md') for p in (prior, bundle))
        change['findings'] = package_audit.scan(next_rec, prior_rec)
        if args.diff:
            if edge['mode'] != 'section':
                from .approval import _files
                left, right = _files(prior), _files(bundle)
                change['files'] = sorted(path for path in left.keys() | right.keys() if left.get(path) != right.get(path))
            change['diff'] = list(unified_diff(before.splitlines(), after.splitlines(), lineterm=''))
        plan['changes'].append(change)
        if pkg['pinned'] or args.operation == 'outdated' or (edge['mode'] == 'watch' and not args.semantic):
            continue
        if edge['mode'] != 'bundle':
            upstream_findings.extend(dict(row, source=edge['source'], skill=edge['skill']) for row in change['findings'])
        if (edge.get('snapshot') or not _same_header(next_rec, prior_rec)
                or any(p.name != 'SKILL.md' for p in bundle.iterdir())):
            review_only = True
        if not draft.exists():
            draft.mkdir()
            staging._bundle(old.path.parent, draft)
        if edge['mode'] == 'watch':
            from .semantic_update import reconcile
            from .approval import _files
            left, right = _files(prior), _files(bundle)
            if any(left.get(p) != right.get(p) for p in left.keys() | right.keys() if p != 'SKILL.md'):
                raise ValueError('supporting files changed; reconcile watched source manually')
            if not _same_header(next_rec, prior_rec):
                raise ValueError('watched source header changed; review manually')
            revised, evidence = reconcile(before, after, _guide(draft), runner)
            (draft / 'SKILL.md').write_bytes(revised.encode())
            review_only |= evidence['review_only']
            reconciled.append(dict(source=edge['source'], **evidence))
            change['reconciled'] = True
        elif edge['mode'] == 'section':
            text = _guide(draft)
            local = section(text, edge['into'])
            merged = merge_text(before, local, after)
            (draft / 'SKILL.md').write_bytes(replace_section(text, edge['into'], merged).encode())
        else:
            work = scratch / f'.merge-{slug}-{i}'
            base, new = [_prepare(b, edge, slug, pkg.get('description'), work / label / slug)
                         for b, label in ((prior, 'old'), (bundle, 'new'))]
            _merge_bundle(base, draft, new)
        edges[i] = updated
        if not dry:
            _store(_objects(state), bundle, digest)
    if plan['changes']:
        plan['status'] = 'pinned' if pkg['pinned'] else 'outdated'
        plan['manual'] = [c['source'] for c in plan['changes'] if 'event' in c or
                          (c['mode'] == 'watch' and not c.get('reconciled'))]
        if any('event' in c for c in plan['changes']):
            if not pkg['pinned']:
                plan['status'] = 'needs-review'
            return plan
    if draft.exists():
        semantic = None
        if reconciled or args.probe:
            from .semantic_update import routes
            rec = staging._record(draft, pkg)
            if not _same_header(rec, old):
                raise ValueError('cannot validate body-only retrieval with changed metadata')
            checks = routes(state, old, rec, args.probe)
            semantic = dict(sources=reconciled, routes=checks, review_only=review_only or
                            not any(slug in check['after'] for check in checks))
        proposal = _stage(state, dict(pkg, origins=edges), draft, pkg, old, dry,
                          trust=None if review_only else args.trust_text, semantic=semantic, upstream_findings=upstream_findings)
        plan.update(proposal, status='preview' if dry else 'staged' if proposal['staged'] else 'updated')
    return plan


def _transfer(state, args, index, active):
    path = args.file.absolute()
    objects = path.with_name(path.name + '.d')
    if args.operation == 'lock':
        packages = {}
        for slug, pkg in index['packages'].items():
            rec = active[slug]
            digest = staging._bundle(rec.path.parent)
            packages[slug] = dict(pkg, requires=_requires(rec), digest=digest)
            if not args.dry_run:
                _store(objects, rec.path.parent, digest)
                for edge in pkg['origins']:
                    _store(objects, _object(_objects(state), edge['digest']), edge['digest'])
        if not args.dry_run:
            if path.exists() and _read(path).get('format') != 'skdr-1':
                raise ValueError('not a Skill Drawer lockfile')
            _atomic_write(path, staging._json(dict(format='skdr-1', packages=packages)))
        return dict(lock=str(path), objects=str(objects), skills=sorted(packages))
    data = _read(path)
    if data.get('format') != 'skdr-1' or not isinstance(data.get('packages'), dict):
        raise ValueError('invalid Skill Drawer lockfile')
    packages = data['packages']
    pending = {}
    for slug, pkg in packages.items():
        _validate_package(pkg)
        if pkg['slug'] != slug:
            raise ValueError('locked name does not match package')
        candidate = _object(objects, pkg['digest'])
        rec = staging._record(candidate, pkg)
        if _requires(rec) != pkg['requires']:
            raise ValueError('locked dependencies do not match guide')
        for edge in pkg['origins']:
            _object(objects, edge['digest'])
            package_trust.verify(edge)
        if slug in active:
            if staging._bundle(active[slug].path.parent) != pkg['digest'] or index['packages'].get(slug) != pkg:
                raise ValueError(f'installed skill differs from lock: {slug}')
        else:
            pending[slug] = pkg['requires']
    results = []
    for slug in _order(pending, active):
        pkg = packages[slug]
        if not args.dry_run:
            for edge in pkg['origins']:
                _store(_objects(state), objects / edge['digest'], edge['digest'])
        results.append(_stage(state, pkg, objects / pkg['digest'], index['packages'].get(slug), None, args.dry_run))
    return dict(lock=str(path), skills=results)


def _discover():
    from .integrations import _agy_roots, _roots
    roots = _roots()
    locations = [(agent, root) for agent, root in roots.items() if agent != 'agy']
    locations.extend(('agy', root) for root in _agy_roots(Path.home().resolve()))
    return [dict(agent=agent, name=path.parent.name, source=str(path.parent.resolve()))
            for agent, root in locations for path in sorted((root / 'skills').glob('*/SKILL.md'))
            if path.is_file() and path.parent.name != 'skill-drawer']


def _diagnose(state, packages, active, deps, skill):
    from . import integrations, settings
    from .requirements import check
    if skill:
        if skill not in active:
            raise ValueError(f'not an active skill: {skill}')
        selected = _closure(deps, skill)
        packages = {n: p for n, p in packages.items() if n in selected}
        active = {n: r for n, r in active.items() if n in selected}
        deps = {n: deps[n] for n in active}
    requirements = {}
    problems = []
    for slug, pkg in packages.items():
        try:
            _validate_package(pkg)
            for edge in pkg['origins']:
                package_trust.verify(edge)
            if slug not in active or staging._bundle(active[slug].path.parent) != pkg['digest']:
                problems.append(f'{slug}: missing or locally modified')
            for digest in {pkg['digest'], *(e['digest'] for e in pkg['origins'])}:
                _object(_objects(state), digest)
        except (ValueError, OSError) as exc:
            problems.append(f'{slug}: {exc}')
    for slug, rec in active.items():
        rows = check(rec.frontmatter)
        if rows or skill:
            requirements[slug] = rows
        for row in rows:
            if row['status'] != 'ready':
                problems.append(f"{slug}: {row['status']} {row['kind']} {row['name']}")
        if any(find_broken_links(rec).values()):
            problems.append(f'{slug}: broken local links')
    try:
        _order(deps, ())
    except ValueError as exc:
        problems.append(str(exc))
    if skill:
        return dict(skill=skill, failed=problems, requirements=requirements)
    config = settings.load()
    agents = integrations.detect()
    status = integrations.status(config['agents'] or agents, integrations.default_executable(), state, config['auto_preflight'])
    return dict(failed=problems, requirements=requirements, agents=agents, conflicts=status['conflicts'],
                integration_changes=status['changes'])


def run_package(state, args):
    op = args.operation
    if op == 'discover':
        return {'skills': _discover()}
    index = _index(state)
    packages = index['packages']
    active = _active(state)
    if op == 'list':
        return dict(skills=[dict(slug=name, path=str(rec.path), package=packages.get(name)) for name, rec in active.items()],
                    pending=[dict(slug=t['slug'], revision=t['revision']) for t, _ in staging.pending(state)])
    if op in ('add', 'track', 'info', 'manifest'):
        with TemporaryDirectory() as tmp:
            return _add(state, args, index, active, Path(tmp))
    if op in ('lock', 'restore'):
        return _transfer(state, args, index, active)
    if op in ('update', 'outdated'):
        results, failed, cache = [], [], {}
        runner = None
        if op == 'update' and args.model_backend:
            if not args.semantic or not args.slug:
                raise ValueError('--model-backend requires --semantic and a specific skill')
            try:
                from .reviewer import Reviewer
                runner = Reviewer(state, args.model_backend, 1)
            except ImportError as exc:
                raise ValueError('model reconciliation requires saved-sync installed alongside Skill Drawer') from exc
        with TemporaryDirectory() as tmp:
            for name, pkg in packages.items():
                if runner is not None and name != args.slug:
                    continue
                if not any((not args.slug or args.slug in (name, e['skill'])) and
                           (not args.source or args.source == e['source']) for e in pkg['origins']):
                    continue
                try:
                    results.append(_refresh(state, args, pkg, active, Path(tmp), cache, runner))
                except (ValueError, OSError, KeyError, RuntimeError) as exc:
                    failed.append(dict(slug=name, error=str(exc)))
        if not (results or failed) and (args.slug or args.source):
            raise ValueError('no matching tracked source or skill')
        return dict(skills=results, failed=failed, **({'model_usage': runner.usage()} if runner else {}))
    deps = _deps(state, active)
    if op == 'doctor':
        return _diagnose(state, packages, active, deps, args.skill)
    slug = _validate_slug(args.slug)
    pkg = packages.get(slug)
    dependents = sorted(name for name, targets in deps.items() if slug in targets)
    if op == 'why':
        derived = sorted(name for name, p in packages.items() if any(e['skill'] == slug for e in p['origins']) and name != slug)
        if slug not in active and not derived and not pkg:
            raise ValueError('unknown skill')
        with SkillGraph(state, read_only=True) as graph:
            links = [dict(row) for row in graph.db.execute(
                "SELECT src,relation,dst,reason FROM edges WHERE (src=? OR dst=?) AND origin!='inferred'", (slug, slug))]
        return dict(slug=slug, package=pkg, requires=sorted(deps.get(slug, ())), required_by=dependents, derived=derived, links=links)
    if any(t['slug'] == slug for t, _ in staging.pending(state)):
        raise ValueError('resolve the pending proposal first')
    if op == 'rollback':
        history = index['history'].get(slug)
        if not history:
            raise ValueError('no previous package version')
        if slug in active and not pkg:
            raise ValueError('refusing to overwrite an unmanaged skill')
        prior = history[-1]
        return _stage(state, prior, _object(_objects(state), prior['digest']), pkg, active.get(slug), args.dry_run)
    if not pkg or slug not in active:
        raise ValueError('not an active managed skill')
    if op in ('pin', 'unpin'):
        pkg['pinned'] = op == 'pin'
        if not args.dry_run:
            _save(state, index)
        return dict(slug=slug, pinned=pkg['pinned'])
    if dependents:
        raise ValueError('required by: ' + ', '.join(dependents))
    target = staging._target(state, pkg)
    if active[slug].path.parent != target or staging._base(target) != pkg['digest']:
        raise ValueError('refusing to remove a moved or locally modified skill')
    from .discovery import guard_change
    guard_change(state, removed=[slug])
    if not args.dry_run:
        from tempfile import mkdtemp
        archive = drawer_root(state) / 'archive'
        staging._directory(archive)
        archive.mkdir(mode=0o700, exist_ok=True)
        backup = Path(mkdtemp(dir=archive, prefix='remove-')) / slug
        target.rename(backup)
        index['history'].setdefault(slug, []).append(packages.pop(slug))
        try:
            _save(state, index)
        except OSError:
            backup.rename(target)
            raise
        rebuild_indexes(state)
        with SkillGraph(state) as graph:
            graph.sync()
    return dict(slug=slug, removed=not args.dry_run)
