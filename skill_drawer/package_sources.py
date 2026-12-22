"""Fetch inert skill bundles into a caller-owned empty scratch directory."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha1, sha256
from http.client import HTTPException, HTTPSConnection
from io import BytesIO
import ipaddress
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import socket
import ssl
import stat
from threading import Thread, Timer
from time import monotonic
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
import zipfile
import zlib


_MAX_BYTES = 32 * 1024 * 1024
_MAX_ENTRIES = 12_000
_DOT_ROOTS = {'.agent', '.agents', '.claude', '.codex', '.cursor', '.github',
              '.gemini', '.opencode', '.roo', '.skills', '.windsurf'}
_MAX_DEPTH = 32
_TIMEOUT = 30
_OMIT = {'__pycache__', 'node_modules', 'id_rsa', 'id_ed25519', 'credentials.json'}
_REPO_PART = re.compile(r'[A-Za-z0-9_.-]+\Z')
_SHA = re.compile(r'[a-fA-F0-9]{40}\Z')
_CATALOG_HOSTS = {'skills.sh', 'www.skills.sh'}
_FAKE_IP = ipaddress.IPv4Network('198.18.0.0/15')


def _text(source, dest, payload, media_type, ref):
    from .web_text import readable

    content = readable(payload, media_type)
    version = sha256(content).hexdigest()
    _check_digest(ref, version)
    bundle = dest / 'skill'
    bundle.mkdir()
    (bundle / 'SKILL.md').write_bytes(content)
    return source, version, [bundle]


def page_snapshot(source, path, dest, ref):
    from .staging import _open_regular

    source = _url(source)
    stream, _ = _open_regular(path)
    with stream:
        payload = stream.read(_MAX_BYTES + 1)
    if len(payload) > _MAX_BYTES:
        raise ValueError('snapshot exceeds size limit')
    return _text(source, dest, payload, 'text/html' if path.suffix.lower() in {'.html', '.htm'} else '', ref)


def _remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError('skill source deadline exceeded')
    return seconds


def _parts(name):
    parts = tuple(name.split('/'))
    if (len(parts) > _MAX_DEPTH or any(
            part in ('', '.', '..') or ':' in part or '\\' in part
            or any(ord(char) < 32 for char in part) for part in parts)):
        raise ValueError(f'unsafe source path: {name!r}')
    return parts


def _url(url):
    if any(ord(char) < 33 or ord(char) == 127 for char in url) or '\\' in url:
        raise ValueError('invalid HTTPS source URL')
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
            or parsed.password is not None):
        raise ValueError('source URL must use HTTPS without credentials')
    host = parsed.hostname.encode('idna').decode('ascii').rstrip('.')
    if (not host or '%' in host or
            (host == 'localhost' or host.endswith(('.localhost', '.local', '.internal')))):
        raise ValueError('source host is not public')
    # Reject numeric non-public hosts even before DNS or a remote format dispatch.
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not _public(address):
            raise ValueError('source host is not public')
    port = parsed.port
    authority = f'[{host}]' if ':' in host else host
    if port not in (None, 443):
        authority += f':{port}'
    return urlunsplit(('https', authority, parsed.path or '/', parsed.query, ''))


def _public(address):
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return _public(address.ipv4_mapped)
        # Accept global unicast, not transition/special-use addresses.
        if address not in ipaddress.IPv6Network('2000::/3') or address.sixtofour or address.teredo:
            return False
    return address.is_global and not address.is_multicast and not address.is_reserved


def _resolve(host, port, deadline):
    result = Queue(maxsize=1)

    def lookup():
        try:
            result.put(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM,
                                          proto=socket.IPPROTO_TCP))
        except OSError as exc:
            result.put(exc)

    Thread(target=lookup, daemon=True).start()
    try:
        addresses = result.get(timeout=_remaining(deadline))
    except Empty as exc:
        raise TimeoutError('skill source DNS deadline exceeded') from exc
    if isinstance(addresses, OSError):
        raise addresses
    resolved = [ipaddress.ip_address(info[4][0]) for info in addresses]
    if not resolved or not all(map(_public, resolved)):
        from . import settings

        # Some VPNs synthesize DNS answers in the benchmarking range. Never accept IP literals.
        if not (resolved and port == 443 and re.search(r'\.[a-z][a-z0-9-]*$', host)
                and all(address in _FAKE_IP for address in resolved) and settings.load()['fake_ip_dns']):
            raise ValueError('source host did not resolve exclusively to public addresses')
    return addresses


class _PinnedHTTPS(HTTPSConnection):
    def __init__(self, host, port, deadline):
        super().__init__(host, port, context=ssl.create_default_context())
        self.deadline = deadline
        self.addresses = _resolve(host, port, deadline)
        self.timer = None

    def connect(self):
        for family, kind, proto, _, endpoint in self.addresses:
            try:
                sock = socket.socket(family, kind, proto)
                with sock:
                    sock.settimeout(min(5, _remaining(self.deadline)))
                    sock.connect(endpoint)
                    sock.settimeout(min(5, _remaining(self.deadline)))
                    self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                break
            except ssl.SSLError:
                raise
            except OSError as exc:
                error = exc
        else:
            raise error

        def interrupt(sock):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        self.timer = Timer(max(0, self.deadline - monotonic()), interrupt, (self.sock,))
        self.timer.daemon = True
        self.timer.start()


class _DownloadLimit(ValueError):
    pass


def _download(url, deadline, limit):
    retried = False
    for _ in range(6):
        url = _url(url)
        parsed = urlsplit(url)
        connection = _PinnedHTTPS(parsed.hostname, parsed.port or 443, deadline)
        try:
            target = urlunsplit(('', '', parsed.path, parsed.query, ''))
            connection.request('GET', target, headers={'User-Agent': 'skill-drawer',
                                                        'Accept-Encoding': 'identity'})
            with connection.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader('Location')
                    if not location:
                        raise OSError('source redirect has no destination')
                    url = urljoin(url, location)
                    continue
                if response.status != 200:
                    raise _HTTPStatus(response.status)
                if response.length is not None and response.length > limit:
                    raise _DownloadLimit('skill source exceeds download size limit')
                content = response.read(limit + 1)
                _remaining(deadline)
                if len(content) > limit:
                    raise _DownloadLimit('skill source exceeds download size limit')
                if response.length not in (None, 0):
                    raise OSError('incomplete skill source response')
                return content, (response.getheader('Content-Type') or '').partition(';')[0].lower()
        except (BrokenPipeError, ConnectionResetError):
            if retried:
                raise
            retried = True
        except HTTPException as exc:
            raise OSError('invalid skill source HTTP response') from exc
        finally:
            connection.close()
            if connection.timer is not None:
                connection.timer.cancel()
    raise ValueError('too many skill source redirects')


class _HTTPStatus(OSError):
    def __init__(self, status):
        super().__init__(f'skill source returned HTTP {status}')
        self.status = status


def _omitted(name):
    return name in _OMIT or Path(name).suffix.lower() in {'.pem', '.p12', '.pfx', '.key'}


from ._platform import (
    HAS_DIR_FD,
    assert_no_symlink_ancestors,
    open_regular_nofollow,
    safe_chmod,
    system_canonical,
)


def _visible(parts):
    return all(not _omitted(part) and (not part.startswith('.') or part in _DOT_ROOTS)
               for part in parts)


@contextmanager
def _directory(path, parent=None):
    if not HAS_DIR_FD:
        target = (parent / path) if isinstance(parent, Path) else Path(path)
        yield assert_no_symlink_ancestors(target)
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _local_dir(parts, parent=None):
    if not HAS_DIR_FD:
        yield assert_no_symlink_ancestors(Path(*parts))
        return
    # Walk ancestors without following a symlink, including after enumeration.
    with _directory(parts[0], parent) as fd:
        if len(parts) == 1:
            yield fd
        else:
            with _local_dir(parts[1:], fd) as child:
                yield child


def _local_files(root, deadline):
    entries = 0

    def scan(fd, prefix):
        nonlocal entries
        with os.scandir(fd) as children:
            for child in children:
                _remaining(deadline)
                entries += 1
                if entries > _MAX_ENTRIES:
                    raise ValueError('skill source exceeds entry limit')
                path = prefix + _parts(child.name)
                if len(path) > _MAX_DEPTH:
                    raise ValueError('skill source exceeds directory depth limit')
                info = child.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    raise ValueError(f'symlink in skill source: {child.name!r}')
                if not _visible((child.name,)):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    with _directory(child.name, fd) as subdir:
                        yield from scan(subdir, path)
                elif stat.S_ISREG(info.st_mode):
                    yield path, info.st_size, info.st_mode, path
                else:
                    raise ValueError(f'non-regular object in skill source: {child.name!r}')

    def read(path, size):
        if not HAS_DIR_FD:
            target = assert_no_symlink_ancestors(root.joinpath(*path))
            stream, _ = open_regular_nofollow(target)
            with stream as file:
                return file.read(size + 1)
        with _local_dir(system_canonical(root).parts + path[:-1]) as parent:
            fd = os.open(path[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, 'rb') as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    raise ValueError('non-regular local skill file')
                return file.read(size + 1)

    with _local_dir(system_canonical(root).parts) as fd:
        files = list(scan(fd, ()))
    return files, read


def _zip_files(archive, github, deadline):
    rows = archive.infolist()
    if len(rows) > _MAX_ENTRIES:
        raise ValueError('skill archive exceeds entry limit')
    seen = {}
    for row in rows:
        _remaining(deadline)
        is_dir = row.is_dir()
        name = row.orig_filename
        path = _parts(name[:-1] if is_dir else name)
        mode = row.external_attr >> 16
        if stat.S_IFMT(mode) not in (0, stat.S_IFDIR if is_dir else stat.S_IFREG):
            raise ValueError(f'non-regular object in skill archive: {name!r}')
        if path in seen:
            raise ValueError(f'duplicate skill archive path: {name!r}')
        seen[path] = is_dir
    wrapper = None
    if github:
        roots = {path[0] for path in seen}
        if len(roots) != 1 or seen.get((next(iter(roots)),)) is False:
            raise ValueError('unexpected GitHub archive layout')
        wrapper = next(iter(roots))
    files = []
    for path, row in zip(seen, rows):
        if any(seen.get(path[:i]) is False for i in range(1, len(path))):
            raise ValueError('conflicting file and directory in skill archive')
        if not seen[path]:
            path = path[1:] if wrapper else path
            files.append((path, row.file_size, row.external_attr >> 16, row))
    return files


class MissingBundles(ValueError):
    """A readable source no longer contains the requested bundle selector."""
    def __init__(self):
        super().__init__('no bundle directories containing SKILL.md found in source')
        self.version = None
        self.guides = []
        self.incomplete = False


def _select(files, name, *, prefix, slug, exact):
    files = sorted((row for row in files if row[0][:len(prefix)] == prefix
                    and _visible(row[0][len(prefix):])), key=lambda row: row[0])
    roots = {path[:-1] for path, *_ in files if path[-1] == 'SKILL.md'}
    chosen = {root for root in roots if (not exact or root == prefix)
              and (slug is None or (root[-1] if root else name) == slug)}
    if not chosen:
        raise MissingBundles()
    if slug is not None and len(chosen) > 1:
        raise ValueError('skill slug matches more than one bundle directory')
    selected = []
    total = 0
    for path, size, mode, handle in files:
        for depth in range(len(path) - 1, len(prefix) - 1, -1):
            root = path[:depth]
            if root in roots:
                relative = path[depth:]
                if root in chosen and not any(part.startswith('.') for part in relative):
                    total += size
                    if total > _MAX_BYTES:
                        raise ValueError('skill bundles exceed content size limit')
                    selected.append((path, size, mode, handle))
                break
    return selected, chosen


def _materialize(files, read, dest, name, deadline, *, prefix=(), slug=None, exact=False):
    selected, chosen = _select(files, name, prefix=prefix, slug=slug, exact=exact)
    # Keep relative source topology without putting files directly in scratch root.
    base = dest / name
    digest = sha256()
    for path, size, mode, handle in selected:
        if isinstance(handle, zipfile.ZipInfo) and handle.compress_type not in (
                zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise ValueError('unsupported skill zip compression method')
        _remaining(deadline)
        content = read(handle, size)
        if size != len(content):
            raise ValueError('skill file size changed during fetch')
        executable = mode & 0o111
        digest.update(os.fsencode('/'.join(path)) + b'\0' + bytes([executable]))
        digest.update(size.to_bytes(8, 'big'))
        digest.update(content)
        target = base.joinpath(*path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('xb') as file:
            file.write(content)
        safe_chmod(target, 0o644 | executable)
    return digest.hexdigest(), sorted(base.joinpath(*root) for root in chosen)


def _github(source, ref, deadline):
    parsed = urlsplit(source)
    parts = tuple(unquote(part) for part in parsed.path.strip('/').split('/'))
    is_catalog = parsed.hostname in _CATALOG_HOSTS
    if len(parts) < 2 or not all(_REPO_PART.fullmatch(p) and p not in ('.', '..')
                                 for p in parts[:2]):
        raise ValueError('invalid GitHub owner/repository')
    owner, repo = (part.lower() for part in parts[:2])
    if not is_catalog:
        repo = repo.removesuffix('.git')
        if repo in ('', '.', '..'):
            raise ValueError('invalid GitHub repository')
    canonical = f'https://github.com/{owner}/{repo}'
    api = f'https://api.github.com/repos/{owner}/{repo}/commits'
    slug = None
    prefix = ()
    mode = None
    if is_catalog:
        if len(parts) != 3:
            raise ValueError('skills.sh sources must specify owner/repository/slug')
        slug, = _parts(parts[2])
        canonical = f'https://skills.sh/{owner}/{repo}/{quote(slug, safe="")}'
    elif len(parts) > 2:
        mode = parts[2]
        if mode not in ('tree', 'blob') or len(parts) < (5 if mode == 'blob' else 4):
            raise ValueError('unsupported GitHub skill source URL')
        if mode == 'blob' and parts[-1] != 'SKILL.md':
            raise ValueError('GitHub blob skill sources must point to SKILL.md')

    def resolve(revision):
        if revision is not None:
            _parts(revision)
        endpoint = api + ('?per_page=1' if revision is None else '/' + quote(revision, safe=''))
        try:
            value = json.loads(_download(endpoint, deadline, 1024 * 1024)[0])
        except (UnicodeError, RecursionError) as exc:
            raise ValueError('invalid GitHub commit response') from exc
        if revision is None:
            value = value[0] if isinstance(value, list) and value else None
        sha = value.get('sha') if isinstance(value, dict) else None
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            raise ValueError('GitHub did not return a full commit SHA')
        return sha.lower()

    if mode:
        rest = parts[3:]
        if len(rest) > _MAX_DEPTH + 1:
            raise ValueError('GitHub source selector exceeds depth limit')
        if '/' in rest[0] or _SHA.fullmatch(rest[0]) or len(rest) == 1 or (mode == 'blob' and len(rest) == 2):
            embedded, tail = rest[0], rest[1:]
            version = resolve(ref if ref is not None else embedded)
        else:
            # Unescaped slash refs in native GitHub URLs are ambiguous; use longest real ref.
            for split in range(len(rest) - (mode == 'blob'), 0, -1):
                embedded, tail = '/'.join(rest[:split]), rest[split:]
                try:
                    original = resolve(embedded)
                except _HTTPStatus as exc:
                    if exc.status not in (404, 422):
                        raise
                else:
                    version = original if ref in (None, embedded) else resolve(ref)
                    break
            else:
                raise ValueError('GitHub source ref could not be resolved')
        if tail:
            prefix = tuple(_parts('/'.join(tail)))
            if prefix != tail:
                raise ValueError('invalid encoded GitHub source path')
        # A SHA in the canonical selector is unambiguous and survives deleted branches.
        canonical += f'/{mode}/{version}' + ''.join('/' + quote(part, safe='') for part in tail)
        if mode == 'blob':
            prefix = prefix[:-1]
    else:
        version = resolve(ref)
    archive = f'https://codeload.github.com/{owner}/{repo}/zip/{version}'
    return canonical, version, archive, repo, prefix, slug, mode


def _github_subset(url, dest, name, version, prefix, slug, mode, deadline, prior=None):
    """A large repository may contain a small skill. Read only blobs from the resolved commit."""
    owner, repo = urlsplit(url).path.split('/')[1:3]
    endpoint = f'https://api.github.com/repos/{owner}/{repo}/git/trees/{version}?recursive=1'
    tree = json.loads(_download(endpoint, deadline, _MAX_BYTES)[0])
    if tree.get('truncated') or tree.get('sha') != version:
        raise ValueError('incomplete GitHub tree; use a local checkout')
    files = []
    blobs = {}
    for row in tree['tree']:
        if row['type'] == 'tree' or (prefix and not row['path'].startswith('/'.join(prefix) + '/')
                                     and not row['path'].endswith('/SKILL.md') and row['path'] != 'SKILL.md'):
            continue
        path = _parts(row['path'])
        blobs[row['path']] = row['sha']
        files.append((path, row.get('size', 0), int(row['mode'], 8), row['path']))
    options = dict(prefix=prefix, slug=slug, exact=mode == 'blob')
    depth = None
    base = f'https://raw.githubusercontent.com/{owner}/{repo}/{version}/'

    def download(row):
        path, size, _, key = row
        header = f'blob {size}\0'.encode()
        if prior is not None and depth is not None:
            local = prior.joinpath(*path[depth:])
            if local.is_file() and local.stat().st_size == size:
                data = local.read_bytes()
                if sha1(header + data).hexdigest() == blobs[key]:
                    return data
        data = _download(base + quote(key), deadline, size)[0]
        if sha1(header + data).hexdigest() != blobs[key]:
            raise ValueError(f'GitHub blob does not match commit: {key}')
        return data

    try:
        selected, roots = _select(files, name, **options)
    except MissingBundles as missing:
        if prior is not None:
            missing.version = version
            # Only inspect bounded, commit-verified guide text, never install a fallback.
            remaining = 2 * 1024 * 1024
            for row in files:
                path, size, mode_bits, key = row
                if path[-1] != 'SKILL.md' or not _visible(path):
                    continue
                if not stat.S_ISREG(mode_bits) or not 0 <= size <= remaining or len(missing.guides) >= 24:
                    missing.incomplete = True
                    continue
                remaining -= size
                missing.guides.append((key, download(row).decode('utf-8-sig')))
        raise
    if len(selected) > 512 or any(not stat.S_ISREG(row[2]) for row in selected):
        raise ValueError('too many files or non-regular file in selected GitHub bundle')
    depth = len(next(iter(roots))) if len(roots) == 1 else None

    with ThreadPoolExecutor(max_workers=6) as pool:
        contents = {row[3]: pool.submit(download, row) for row in selected}
        _, bundles = _materialize(selected, lambda handle, size: contents[handle].result(), dest, name, deadline, **options)
    return bundles


def _check_digest(ref, version):
    if ref is not None and ref != version:
        raise ValueError('source content does not match the requested digest')


def fetch(source: str, dest: Path, *, ref: str | None = None,
          known_commit: str | None = None, prior: Path | None = None) -> tuple[str, str, list[Path]]:
    """Return canonical source, version and bundles; omit downloads for an unchanged Git commit."""
    deadline = monotonic() + _TIMEOUT
    if not source or ref == '':
        raise ValueError('empty skill source or ref')
    if dest.is_symlink() or not dest.is_dir() or next(dest.iterdir(), None) is not None:
        raise ValueError('skill destination must be an existing empty scratch directory')
    github = False
    prefix = ()
    slug = None
    mode = None
    if '://' not in source:
        if source.lower().startswith(('github.com/', 'skills.sh/', 'www.skills.sh/')):
            source = 'https://' + source
        else:
            local = Path(os.path.abspath(Path(source).expanduser()))
            if os.path.lexists(local) or not re.fullmatch(r'[\w.-]+/[\w.-]+', source, re.ASCII) or source.startswith('.'):
                if '..' in Path(source).parts:
                    raise ValueError('local skill source cannot contain parent traversal')
                files, read = _local_files(local, deadline)
                version, bundles = _materialize(files, read, dest, local.name or 'skills', deadline)
                _check_digest(ref, version)
                return str(local), version, bundles
            source = 'https://github.com/' + source
    canonical = _url(source)
    parsed = urlsplit(canonical)
    if (parsed.hostname in _CATALOG_HOSTS and len(parsed.path.strip('/').split('/')) == 3
            or parsed.hostname == 'github.com' and re.fullmatch(
                r'/[^/]+/[^/]+(?:/tree/.+|/blob/.+/SKILL\.md)?/?', parsed.path)):
        if parsed.port is not None:
            raise ValueError('GitHub and skills.sh require the standard HTTPS port')
        canonical, version, url, name, prefix, slug, mode = _github(canonical, ref, deadline)
        if known_commit == version:
            return canonical, version, []
        if prior is not None and (prefix or slug):
            return canonical, version, _github_subset(url, dest, name, version, prefix, slug, mode, deadline, prior)
        github = True
    else:
        url = canonical
        name = 'skill'
    try:
        payload, media_type = _download(url, deadline, _MAX_BYTES)
    except _DownloadLimit:
        if not github:
            raise
        return canonical, version, _github_subset(url, dest, name, version, prefix, slug, mode, deadline)
    stream = BytesIO(payload)
    if not github:
        if not zipfile.is_zipfile(stream):
            return _text(canonical, dest, payload, media_type, ref)
        version = sha256(payload).hexdigest()
        _check_digest(ref, version)
    try:
        with zipfile.ZipFile(stream) as archive:
            files = _zip_files(archive, github, deadline)

            def read(row, size):
                with archive.open(row) as file:
                    return file.read(size + 1)

            _, bundles = _materialize(files, read, dest, name, deadline,
                                      prefix=prefix, slug=slug, exact=mode == 'blob')
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, zlib.error) as exc:
        raise ValueError('invalid or unsupported skill zip archive') from exc
    return canonical, version, bundles
