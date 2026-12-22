"""Typed Skill Graph with bounded 1-hop progressive disclosure.

Hybrid design:
  - Drawer Tree (Tier 0/1) provides the clean domain entry point (no blank-canvas paralysis).
  - Skill Graph (SQLite) models cross-domain bridges (`also_in`), workflow chains (`requires`,
    `precedes`, `complements`), collisions (`overlaps_with`, `conflicts_with`), and lifecycle
    replacements (`supersedes`).
  - `walk_skill_graph` enforces strict progressive disclosure: bounded hops, hard token budget,
    automatic `supersedes` redirect, and `conflicts_with` suppression so the full graph is never
    dumped into an agent's context.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import shlex
import sqlite3
import sys
import time
from collections import defaultdict
from functools import cache, lru_cache
from pathlib import Path

from .evidence import _Evidence
from .query import (_CONVERSATIONAL_TERMS, _PROHIBITION, _TASK_BREAK, _QUERY_EXCLUSION,
                    _action_terms, _context_terms, _explicit_terms, _strip_input_artifact_refs,
                    _strip_scoped_exclusions, _token_lemmas, _workflow_request)
from .drawer import (
    DOMAINS,
    SkillRecord,
    _jaccard,
    _parse_frontmatter,
    _terms,
    _validate_slug,
    audit_skill,
    discover_skills,
    drawer_root,
    estimate_tokens,
    find_broken_links,
    load_skill_file,
)

RELATIONS = frozenset({
    "requires",       # src needs dst loaded/run before it
    "precedes",       # src naturally leads into dst
    "complements",    # src pairs cleanly with dst (low overlap)
    "conflicts_with", # mutually exclusive — never load both together
    "overlaps_with",  # detected trigger/content collision (merge/narrow candidate)
    "supersedes",     # src replaces dst (dst is an archive candidate)
})

_SYMMETRIC = frozenset({"complements", "conflicts_with", "overlaps_with"})
_EXCLUDED_USE = re.compile(
    r"(?:^|(?<=[.!?;])\s+)(?:not for|(?:do not|don['’]t|never) use (?:for|when))\b",
    re.IGNORECASE,
)
_TERM_SEPARATORS = str.maketrans("-_", "  ")
_EXCLUSION_CLAUSES = re.compile(r"[,;]|\bor\b", re.IGNORECASE)
_SAVED_LOOKUP = re.compile(r"\b(?:what|which|where|find|pull|look up|retrieve|looking for|was there)\b", re.I)
_SAVED_CUE = re.compile(r"\b(?:saved|saves|bookmarks?|bookmarked|did (?:i|we) save)\b", re.I)
_SAVED_STATE = re.compile(r"\b(?:is|are|was|were|been|gets?|got)\s+(?:successfully\s+)?saved\b", re.I)
_RECOMMENDATION = re.compile(r"\b(?:recommend|suggest|choose|compare|pick|alternatives?|options?)\b", re.I)
_REQUEST = re.compile(
    r"^(?:(?:also|please|help me|can you|could you|i need to|i want to)\s+)*"
    r"(?:how to|build|choose|create|design|make|plan|map|rewrite|translate|review|audit|constrain|fix|run|test|check|verify)\b", re.I,
)
_PROCEDURE = re.compile(
    r"\b(?:compare|evaluate|choose between|weigh|integrate|implement|configure|walk me through|"
    r"how (?:do|can|should|would) (?:we|i|you))\b", re.I,
)
_TASK_ASIDE = re.compile(
    r"^there (?:is|are) no\b|\b(?:i|we) (?:may|might|could)\b.*\blater\b", re.IGNORECASE,
)
_TOPIC_ONLY = {"frontend", "backend", "ui"}
_LIGHT_TERMS = frozenset(
    "add another away back best bring build change clean close come create down end first fresh get give go "
    "good have help just keep last less list little look make more move need new next one only open other part "
    "place play produce put quick remain right run see send set short show simple start stay take tell try "
    "turn up use want work".split()
)
_PROD_ACTIONS = frozenset(
    "add adjust animate annotate arrange assemble audition bake balance beat block bounce build burn callout "
    "capture choreograph chime circle clip closer combine compile compose convert create crop cut decide "
    "decelerate define design draft draw drop duck ease edit embed encode enlarge expand explain export "
    "extract fade film focus follow frame give glide grab highlight hold illustrate include isolate label lay "
    "layer loop lower magnify make mark mix morph move narrate order organize organise outline overlay pace "
    "package pan pick pin pitch place plan play point polish pop present prioritize prioritise produce propose "
    "punch push recommend record reframe remove render reorder reshoot reveal ring rotate scale screencast "
    "script sequence set settle shape shave shoot shorten show sketch slice slide slow soften sound spin "
    "spotlight spring stamp stitch storyboard structure subtitle suggest swap sway sweep swing sync "
    "synchronize time tighten tone track transition trim tuck turn underline underscore write zoom".split()
)
_NON_PROD_VERBS = frozenset(
    "count debug diagnose fix inspect investigate list sort sum tally troubleshoot zip".split()
)
_STAGE_EXCLUSION_TERMS = frozenset(
    "animation audio caption captions capture code diagram diagrams edit editing export exporting footage "
    "generate generating graphic graphics implement implementing mix mixing motion music overlay overlays "
    "page pages record recording screencast sequence sequences streaming subtitle subtitles transcription video".split()
)
_GENERIC_TECH_TERMS = frozenset(
    "action api app application array audit backend bash build check checkbox class cli click code column "
    "command component config configure content copy create css csv custom data date debug deploy design "
    "dev developer doc docs document docker dom draft edit editor email engineer engineering error feature "
    "file fix form frontend function git github guide handle help html http https implement input issue "
    "js json library line link list local log message method mode module network node number object output "
    "package page pipeline plan pr prevent process product project python query react readme regex repo "
    "repository request rest review route row run script server service setup shell site software sql state "
    "string style system table task tech technical test text time toggle tool type typescript ui update url "
    "user video web workflow write writing xml yaml".split()
)
_CONCEPTUAL_ONLY = re.compile(
    r"\bno\s+tool\s+recommendations?\b|"
    r"^(?:in\s+[^,]{1,40},\s+)?what(?:'s|’s|\s+is)\s+the\s+difference\s+between\b",
    re.I,
)


def _h1_title(raw: str | None) -> str:
    if not raw:
        return ""
    _, body = _parse_frontmatter(raw)
    for line in body.splitlines():
        s = line.strip()
        if s.startswith("# "):
            return s[2:].strip()
    return ""


def _lemmatized_groups(text: str) -> list[set[str]]:
    groups = []
    for word in text.translate(_TERM_SEPARATORS).split():
        terms = _context_terms(word.replace("|", " "))
        if terms:
            groups.append(terms)
    return groups


def _scope_terms(text: str) -> set[str]:
    text = re.sub(r"\ba/b\b", "ab", text, flags=re.I)
    # Match singular/plural scope phrases such as rectangular button(s).
    terms = _terms(text.translate(_TERM_SEPARATORS)) - _CONVERSATIONAL_TERMS
    terms.update(re.findall(r"\b(?:make|need|want)\b", text.lower()))
    return {term.removesuffix("s") if len(term) > 3 and not term.endswith("ss") else term for term in terms}


def _handoff_terms(query: str, scope: set[str]) -> set[str]:
    """Match authored action verbs and attached units only inside a workflow."""
    terms = _explicit_terms(query.translate(_TERM_SEPARATORS), scope)
    terms.update(_scope_terms(" ".join(re.findall(r"\b\d+(?:\.\d+)?([a-z]{2,})\b", query, re.I))))
    if re.search(r"\b\d+(?:\.\d+)?[ -]?(?:s|secs?)\b", query, re.I):
        terms.add("second")
    # Infer actions at clause starts or in a requested output ("a coating for ..."),
    # not from a source noun like "the existing coating".
    for stem in re.findall(r"(?:(?:^|[.!?;:,\n]|\b(?:and|then|please|try|by|for|to|about)\b)\s*"
                           r"|\b(?:want|need|like|make|create|produce|give me|send me)\s+(?:an?\s+)?"
                           r"(?:(?:new|fresh|another|second|replacement)\s+(?:[a-z-]+\s+)?)?)"
                           r"([a-z]{3,}?)(?:ing|ed)\b", query.lower()):
        terms.update((stem, stem + "e"))
        if stem[-1] == stem[-2]:
            terms.add(stem[:-1])
        elif stem.endswith("i"):
            terms.add(stem[:-1] + "y")
    return terms


def _trigger_groups(text: str) -> list[set[str]]:
    # Each word is required; alternatives within a word share one position.
    groups = []
    for word in text.translate(_TERM_SEPARATORS).split():
        word = word.replace("|", " ")
        terms = _explicit_terms(word, _scope_terms(word))
        if terms:
            groups.append(terms)
    return groups


def _saved_lookup(query: str) -> bool:
    # A result like “the form is saved” is not a request for saved references.
    return bool(_SAVED_LOOKUP.search(query) and _SAVED_CUE.search(_SAVED_STATE.sub("", query)))


def _intent_queries(clauses: list[str], query: str) -> tuple[str, str]:
    """Keep independent instructions out of the saved search and vice versa."""
    if not _saved_lookup(query):
        return query, query
    procedures, search = [], []
    for clause in clauses:
        if _REQUEST.match(clause.strip()) or _PROCEDURE.search(clause):
            procedures.append(clause)
        else:
            search.append(clause)
    if not procedures:
        return "", query
    lookup = ". ".join(search)
    # A follow-up like "compare them" still needs its antecedent.
    generic = {"compare", "evaluate", "weigh", "option", "alternative", "them", "those", "these"}
    if _SAVED_CUE.search(lookup) and any(len(_scope_terms(p) - generic) >= 2 for p in procedures):
        return ". ".join(procedures), lookup
    return query, query


_OPTIONAL_SECTION = re.compile(r"^<!-- when: ([^\n]+) -->\n(.*?)^<!-- end -->\n?", re.M | re.S)


def _guide_body(body: str, query: str | None) -> str:
    if "<!-- when:" not in body:
        return body.strip()
    scope = _scope_terms(_QUERY_EXCLUSION.sub(" ", query)) if query else None

    def select(section: re.Match) -> str:
        if scope is None or not scope.isdisjoint(_scope_terms(section[1])):
            return section[2]
        return ""

    return _OPTIONAL_SECTION.sub(select, body).strip()


@lru_cache(maxsize=256)
def _rank_inputs(slug: str, description: str, tags_json: str, subcategory: str, curated_only: bool):
    """Cache catalog metadata only, never prompts or selections."""
    excluded = _EXCLUDED_USE.search(description)
    exclusions = []
    if excluded:
        if curated_only:
            text = description[excluded.end():].split(".", 1)[0]
            exclusions = [part for clause in _EXCLUSION_CLAUSES.split(text)
                          if len(part := _scope_terms(clause)) >= 2]
        description = description[:excluded.start()]
    tags = json.loads(tags_json)
    cues = [_trigger_groups(tag[8:]) for tag in tags if tag.startswith("trigger:")]
    titles = [_scope_terms(tag[6:]) for tag in tags if tag.startswith("title:")]
    keywords = " ".join(tag.removeprefix("trigger:") for tag in tags if not tag.startswith("title:"))
    triggers = f"{slug} {description}" if curated_only else f"{slug} {description} {keywords}"
    return (_terms(triggers.translate(_TERM_SEPARATORS)), _terms(slug), _terms(description),
            _terms(f"{keywords} {subcategory}"), exclusions, cues, titles)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS skills (
    slug TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    domain TEXT NOT NULL,
    subcategory TEXT NOT NULL,
    description TEXT NOT NULL,
    tokens INTEGER NOT NULL,
    lines INTEGER NOT NULL,
    health_score INTEGER NOT NULL,
    invocation TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    sources_json TEXT NOT NULL,
    scripts_json TEXT NOT NULL,
    references_json TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    path TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    last_used_at INTEGER NOT NULL DEFAULT 0,
    use_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS edges (
    src TEXT NOT NULL,
    dst TEXT NOT NULL,
    relation TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 1.0,
    reason TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'inferred',
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (src, dst, relation),
    FOREIGN KEY (src) REFERENCES skills(slug) ON DELETE CASCADE,
    FOREIGN KEY (dst) REFERENCES skills(slug) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bridges (
    slug TEXT NOT NULL,
    domain TEXT NOT NULL,
    score REAL NOT NULL,
    origin TEXT NOT NULL DEFAULT 'inferred',
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (slug, domain),
    FOREIGN KEY (slug) REFERENCES skills(slug) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS maintenance_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ran_at INTEGER NOT NULL,
    mode TEXT NOT NULL,
    skills_before INTEGER NOT NULL,
    skills_after INTEGER NOT NULL,
    tokens_before INTEGER NOT NULL,
    tokens_after INTEGER NOT NULL,
    avg_health_before REAL NOT NULL,
    avg_health_after REAL NOT NULL,
    overlaps_found INTEGER NOT NULL,
    actions_applied_json TEXT NOT NULL,
    pending_queue_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(src, relation);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst, relation);
CREATE INDEX IF NOT EXISTS idx_bridges_domain ON bridges(domain);
"""


class SkillGraph:
    # Only populated on an isolated prospective catalog after evidence validation.
    _draft: SkillRecord | None = None

    def __init__(self, state: Path, *, read_only: bool = False):
        self.state = state
        self.root = drawer_root(state)
        self.path = self.root / "skill-graph.sqlite3"
        self.read_only = read_only

    def __enter__(self) -> SkillGraph:
        if self.path.is_symlink():
            raise RuntimeError("skill graph database must not be symlinked")
        empty = self.read_only and not self.path.exists()
        if self.read_only and not empty:
            self.db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
        else:
            if not empty:
                self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
            self.db = sqlite3.connect(":memory:" if empty else self.path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        if not self.read_only or empty:
            self.db.executescript(_SCHEMA)
        return self

    def __exit__(self, *_) -> None:
        self.db.close()

    def _secondary_domains(self, rec: SkillRecord) -> list[tuple[str, float, str]]:
        """Detect explicit (`also_domains`) and inferred secondary domain bridges."""
        out: dict[str, tuple[float, str]] = {}
        raw_also = rec.frontmatter.get("also_domains")
        if isinstance(raw_also, list):
            for dom in raw_also:
                d = str(dom).strip().lower()
                if d and d != rec.domain and d in DOMAINS:
                    out[d] = (1.0, "explicit")

        name_t = _terms(rec.slug)
        desc_t = _terms(rec.description)
        body_t = _terms(rec.body[:2000])
        for dom_key, spec in DOMAINS.items():
            if dom_key == rec.domain or dom_key in out:
                continue
            kw = set(spec["keywords"]) | {w for _, words in spec["subcategories"].values() for w in words}
            score = 3.0 * len(name_t & kw) + 2.0 * len(desc_t & kw) + 0.4 * len(body_t & kw)
            if score >= 5.5:
                out[dom_key] = (round(min(0.95, score / 12.0), 3), "inferred")
        return [(dom, sc, org) for dom, (sc, org) in sorted(out.items(), key=lambda kv: (-kv[1][0], kv[0]))[:2]]

    def sync(self) -> dict:
        """Sync active Skill Drawer records into SQLite, preserving usage stats & explicit edges."""
        drawers_dir = self.root / "drawers"
        records, _ = discover_skills([self.root]) if drawers_dir.is_dir() else ([], {})
        return self._sync_records(records)

    def _sync_records(self, records: list[SkillRecord]) -> dict:
        now = int(time.time())
        active_slugs = {r.slug for r in records}

        with self.db:
            # Preserve existing created_at, last_used_at, use_count
            prior = {
                row["slug"]: dict(row)
                for row in self.db.execute("SELECT slug, created_at, last_used_at, use_count FROM skills")
            }
            for rec in records:
                aud = audit_skill(rec)
                old = prior.get(rec.slug)
                self.db.execute(
                    """
                    INSERT INTO skills (
                        slug, name, domain, subcategory, description, tokens, lines, health_score,
                        invocation, tags_json, sources_json, scripts_json, references_json, sha256,
                        path, status, created_at, updated_at, last_used_at, use_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)
                    ON CONFLICT(slug) DO UPDATE SET
                        name=excluded.name,
                        domain=excluded.domain,
                        subcategory=excluded.subcategory,
                        description=excluded.description,
                        tokens=excluded.tokens,
                        lines=excluded.lines,
                        health_score=excluded.health_score,
                        invocation=excluded.invocation,
                        tags_json=excluded.tags_json,
                        sources_json=excluded.sources_json,
                        scripts_json=excluded.scripts_json,
                        references_json=excluded.references_json,
                        sha256=excluded.sha256,
                        path=excluded.path,
                        status='active',
                        updated_at=excluded.updated_at
                    """,
                    (
                        rec.slug, rec.name, rec.domain, rec.subcategory, rec.description,
                        rec.tokens, rec.lines, aud["score"], rec.invocation,
                        json.dumps(rec.tags, ensure_ascii=False),
                        json.dumps(rec.sources, ensure_ascii=False),
                        json.dumps(rec.scripts, ensure_ascii=False),
                        json.dumps(rec.references, ensure_ascii=False),
                        rec.sha256, str(rec.path),
                        old["created_at"] if old else now, now,
                        old["last_used_at"] if old else 0,
                        old["use_count"] if old else 0,
                    ),
                )

            # Mark removed/archived skills as archived (retain history/use_count, drop active edges)
            for slug in set(prior) - active_slugs:
                self.db.execute("UPDATE skills SET status='archived', updated_at=? WHERE slug=?", (now, slug))
                self.db.execute("DELETE FROM edges WHERE src=? OR dst=?", (slug, slug))
                self.db.execute("DELETE FROM bridges WHERE slug=?", (slug,))

            # Rebuild declarations as well as inferred edges; retain manual graph links.
            self.db.execute("DELETE FROM bridges")
            self.db.execute("DELETE FROM edges WHERE origin IN ('inferred', 'branch', 'declaration') "
                            "OR (origin='explicit' AND reason='frontmatter')")

            for rec in records:
                for dom, score, origin in self._secondary_domains(rec):
                    self.db.execute(
                        "INSERT INTO bridges VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT(slug, domain) DO UPDATE SET score=excluded.score, updated_at=excluded.updated_at",
                        (rec.slug, dom, score, origin, now),
                    )
                # Explicit frontmatter edges (requires, precedes, complements, conflicts_with, supersedes)
                for rel in RELATIONS:
                    targets = rec.frontmatter.get(rel)
                    if isinstance(targets, str):
                        targets = [targets]
                    if isinstance(targets, list):
                        for raw_dst in targets:
                            dst = str(raw_dst).strip().lower()
                            if dst in active_slugs and dst != rec.slug:
                                self._upsert_edge(rec.slug, dst, rel, 1.0, "frontmatter", "declaration", now)
                # Conditional pointers are directed, never inferred or traversed by BFS.
                branches = rec.frontmatter.get("branches")
                if isinstance(branches, list):
                    for branch in branches:
                        dst, _, condition = str(branch).partition(":")
                        dst = dst.strip()
                        condition = " ".join(condition.split())
                        if dst in active_slugs and dst != rec.slug and condition:
                            self._upsert_edge(rec.slug, dst, "branch", 1.0, condition[:100], "branch", now)

            # Infer pairwise overlaps, conflicts, and sparse top-3 complements per skill (keeps edges O(N))
            feats = [
                (_terms(r.slug), _terms(r.description), _terms(" ".join(r.headings)), _terms(r.body[:2500]))
                for r in records
            ]
            complement_candidates: dict[str, list[tuple[float, str, str]]] = defaultdict(list)
            for i in range(len(records)):
                for j in range(i + 1, len(records)):
                    a, b = records[i], records[j]
                    na, da, ha, ba = feats[i]
                    nb, db, hb, bb = feats[j]
                    same_sub = a.domain == b.domain and a.subcategory == b.subcategory
                    same_dom = a.domain == b.domain
                    sim = (
                        0.22 * _jaccard(na, nb)
                        + 0.38 * _jaccard(da, db)
                        + 0.12 * _jaccard(ha, hb)
                        + 0.28 * _jaccard(ba, bb)
                        + (0.12 if same_sub else (0.05 if same_dom else 0.0))
                    )
                    sim = min(1.0, round(sim, 3))
                    shared_sources = set(a.sources) & set(b.sources)

                    if sim >= 0.45 and same_sub:
                        self._upsert_edge(a.slug, b.slug, "conflicts_with", sim,
                                          f"high overlap ({sim}) in {a.domain}/{a.subcategory}", "inferred", now)
                        self._upsert_edge(a.slug, b.slug, "overlaps_with", sim,
                                          f"overlap similarity {sim}", "inferred", now)
                    elif sim >= 0.25:
                        self._upsert_edge(a.slug, b.slug, "overlaps_with", sim,
                                          f"overlap similarity {sim}", "inferred", now)
                    elif shared_sources or (same_dom and not same_sub and _jaccard(da, db) >= 0.08):
                        reason = f"shared source {', '.join(sorted(shared_sources))}" if shared_sources else f"companion in {a.domain}"
                        weight = round(max(0.35, sim), 3)
                        complement_candidates[a.slug].append((weight, b.slug, reason))
                        complement_candidates[b.slug].append((weight, a.slug, reason))

            # Keep only top-3 complements per node so graph density never explodes as skills accumulate
            for src_slug, cands in complement_candidates.items():
                cands.sort(key=lambda item: (-item[0], item[1]))
                for weight, dst_slug, reason in cands[:3]:
                    self._upsert_edge(src_slug, dst_slug, "complements", weight, reason, "inferred", now)

        return self.stats()

    def _upsert_edge(self, src: str, dst: str, relation: str, weight: float, reason: str,
                     origin: str, now: int) -> None:
        pairs = [(src, dst), (dst, src)] if relation in _SYMMETRIC else [(src, dst)]
        for s, d in pairs:
            self.db.execute(
                """
                INSERT INTO edges (src, dst, relation, weight, reason, origin, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(src, dst, relation) DO UPDATE SET
                    weight=excluded.weight, reason=excluded.reason, origin=excluded.origin, updated_at=excluded.updated_at
                WHERE excluded.origin='manual' OR edges.origin NOT IN ('explicit', 'manual', 'declaration')
                """,
                (s, d, relation, weight, reason, origin, now),
            )

    def add_link(self, src: str, relation: str, dst: str, *, reason: str = "") -> dict:
        src = _validate_slug(src, "source skill")
        dst = _validate_slug(dst, "target skill")
        if src == dst:
            raise ValueError("cannot link a skill to itself")
        if relation not in RELATIONS:
            raise ValueError(f"relation must be one of: {', '.join(sorted(RELATIONS))}")
        for slug in (src, dst):
            row = self.db.execute("SELECT slug FROM skills WHERE slug=? AND status='active'", (slug,)).fetchone()
            if not row:
                raise ValueError(f"active skill not found in graph: {slug} (run `skill-drawer graph build` first)")
        now = int(time.time())
        with self.db:
            self._upsert_edge(src, dst, relation, 1.0, reason.strip() or "manual link", "manual", now)
            if relation in {"supersedes", "conflicts_with"}:
                from .discovery import guard_links
                guard_links(self)
        return {"linked": True, "src": src, "relation": relation, "dst": dst, "symmetric": relation in _SYMMETRIC}

    def remove_link(self, src: str, relation: str, dst: str) -> dict:
        if relation not in RELATIONS:
            raise ValueError(f"relation must be one of: {', '.join(sorted(RELATIONS))}")
        pairs = [(src, dst), (dst, src)] if relation in _SYMMETRIC else [(src, dst)]
        removed = 0
        with self.db:
            for s, d in pairs:
                removed += self.db.execute(
                    "DELETE FROM edges WHERE src=? AND dst=? AND relation=?", (s, d, relation)
                ).rowcount
            if removed and relation in {"supersedes", "conflicts_with"}:
                from .discovery import guard_links
                guard_links(self)
        return {"unlinked": removed > 0, "removed_edges": removed, "src": src, "relation": relation, "dst": dst}

    def stats(self) -> dict:
        active = self.db.execute("SELECT count(*), coalesce(sum(tokens),0), coalesce(avg(health_score),100) FROM skills WHERE status='active'").fetchone()
        archived = self.db.execute("SELECT count(*) FROM skills WHERE status='archived'").fetchone()[0]
        rel_counts = dict(self.db.execute("SELECT relation, count(*) FROM edges GROUP BY relation"))
        bridges = self.db.execute("SELECT count(*) FROM bridges").fetchone()[0]
        domains = dict(self.db.execute("SELECT domain, count(*) FROM skills WHERE status='active' GROUP BY domain"))
        return {
            "graph_db": str(self.path),
            "active_skills": active[0],
            "archived_skills": archived,
            "total_tokens": active[1],
            "avg_health_score": round(float(active[2]), 1) if active[0] else 100.0,
            "bridges": bridges,
            "domains": domains,
            "edges_by_relation": rel_counts,
        }

    def _resolve_supersedes(self, slug: str, eligible) -> tuple[str, list[str]]:
        """Follow any incoming `supersedes` chain (newer --supersedes--> older) to the active canonical skill."""
        chain = [slug]
        seen = {slug}
        cur = slug
        while True:
            replacements = self.db.execute(
                "SELECT e.src FROM edges e JOIN skills s ON s.slug=e.src "
                "WHERE e.dst=? AND e.relation='supersedes' AND s.status='active' "
                "ORDER BY e.updated_at DESC, e.src", (cur,),
            ).fetchall()
            next_slug = next((row["src"] for row in replacements if eligible(row["src"])), None)
            if next_slug is None or next_slug in seen:
                break
            cur = next_slug
            chain.append(cur)
        return cur, chain

    def _mark_used(self, slugs: list[str]) -> None:
        if slugs:
            now = int(time.time())
            with self.db:
                self.db.executemany(
                    "UPDATE skills SET use_count = use_count + 1, last_used_at = ? WHERE slug = ?",
                    ((now, slug) for slug in slugs),
                )

    def walk(
        self,
        query_or_slug: str,
        *,
        domain: str | None = None,
        hops: int = 1,
        max_nodes: int = 4,
        token_budget: int = 1_800,
        mark_used: bool = False,
        curated_only: bool = False,
    ) -> dict:
        """Return a bounded walk of currently deliverable guides."""
        return self._walk(query_or_slug, domain=domain, hops=hops, max_nodes=max_nodes,
                          token_budget=token_budget, mark_used=mark_used, curated_only=curated_only)

    def _walk(self, query_or_slug: str, *, domain: str | None, hops: int,
              max_nodes: int, token_budget: int, mark_used: bool, curated_only: bool,
              texts: dict[str, str] | None = None, preview: SkillRecord | None = None,
              trace: dict | None = None, workflow: str | None = None) -> dict:
        hops = max(0, min(hops, 2))
        max_nodes = max(1, min(max_nodes, 8))
        token_budget = max(300, min(token_budget, 8_000))

        # Load active skills + cross-domain bridges
        exact = query_or_slug.strip().lower()
        active = "SELECT * FROM skills WHERE status='active' AND "
        if curated_only:
            active += "invocation='model' AND sources_json <> '[]'"
        else:
            active += "(invocation='model' OR slug=?)"
        all_rows = {
            row["slug"]: row
            for row in self.db.execute(active, () if curated_only else (exact,))
        }
        if trace is not None:
            for row in self.db.execute("SELECT slug, invocation FROM skills WHERE status='active'"):
                if row["slug"] not in all_rows:
                    trace[row["slug"]] = dict(reason="manual-only" if row["invocation"] != "model" else "unsourced")
            for slug in all_rows:
                trace[slug] = dict(reason="no matching task")
        # Body-only proposal: simulate allocation and ranking without publishing or writing the index.
        if preview is not None and preview.slug in all_rows:
            all_rows[preview.slug] = dict(all_rows[preview.slug], tokens=preview.tokens,
                                          health_score=audit_skill(preview)['score'])
        if not all_rows:
            return {"query": query_or_slug, "domain": domain or "all", "nodes": [], "suppressed_conflicts": [], "budget": {"limit": token_budget, "allocated_full_tokens": 0}}

        domain_bridges: dict[str, set[str]] = defaultdict(set)
        if domain or hops or not curated_only:
            for row in self.db.execute("SELECT slug, domain FROM bridges"):
                domain_bridges[row["slug"]].add(row["domain"])

        evidence = _Evidence(self.state)

        @cache
        def candidate(slug: str) -> str | None:
            if self._draft is not None and slug == self._draft.slug:
                return self._draft.raw
            row = all_rows.get(slug)
            if row is None:
                row = self.db.execute("SELECT path, sha256, sources_json FROM skills WHERE slug=?", (slug,)).fetchone()
            if row is None or (result := evidence.read(Path(row["path"]))) is None:
                return None
            raw, bound = result
            if ((curated_only or bound or row["sources_json"] != "[]")
                    and hashlib.sha256(raw.encode()).hexdigest()[:16] != row["sha256"]):
                return None
            return preview.raw if preview is not None and preview.slug == slug else raw

        @cache
        def route(slug: str) -> tuple[str, list[str]] | None:
            if slug not in all_rows or candidate(slug) is None:
                if trace is not None:
                    trace[slug]["reason"] = "missing or stale evidence"
                return None
            # Stale evidence doesn't shadow a predecessor; invocation policy still applies.
            canon, chain = self._resolve_supersedes(slug, lambda dst: candidate(dst) is not None)
            if all(dst in all_rows for dst in chain):
                return canon, chain
            if trace is not None:
                trace[slug]["reason"] = "ineligible redirect"

        @cache
        def branches(slug: str) -> dict[str, str]:
            return {dst: reason for dst, reason in self.db.execute(
                "SELECT dst, reason FROM edges WHERE src=? AND relation='branch' ORDER BY dst", (slug,)
            ) if dst in all_rows and all_rows[dst]["invocation"] == "model"
                and all_rows[dst]["sources_json"] != "[]" and (resolved := route(dst)) and resolved[0] == dst}

        # A scoped dispatch asks for one operation, not a catalog-wide search.
        scoped = curated_only and workflow is not None
        root_route = route(workflow) if scoped and workflow in all_rows else None
        current_root = root_route and root_route[0] == workflow
        allowed = branches(workflow) if current_root else {}
        meta = _parse_frontmatter(candidate(workflow))[0] if current_root else {}
        cues = meta.get("handoffs")
        if not isinstance(cues, list):
            cues = []
        action_mode = meta.get("handoff-mode") == "action"
        rankable = [(slug, row, bool(domain and row["domain"] != domain))
                    for slug, row in all_rows.items()
                    if (not scoped or slug in allowed)
                    and (not domain or row["domain"] == domain or domain in domain_bridges.get(slug, ()))]

        requested = exclusions_scope = None

        def cue_hits(groups: list[set[str]], explicit: set[str]) -> set[str]:
            if len(groups) < 2 or any(group.isdisjoint(explicit) for group in groups):
                return set()
            hits = {term for group in groups for term in group if term in explicit}
            return set() if requested is not None and hits.isdisjoint(requested) else hits

        def scoped_match(output: str, request: str, context: str, full: str, root: str) -> list[tuple[float, str, set[str]]]:
            """Unified scoped scorer combining workflow cues and specialist capability profiles."""
            act_tokens = _token_lemmas(request)
            out_tokens = _token_lemmas(output)
            ctx_tokens = _token_lemmas(context)
            action_set = {m for lset in act_tokens.values() for m in lset}
            output_set = {m for lset in out_tokens.values() for m in lset}
            context_set = {m for lset in ctx_tokens.values() for m in lset}
            full_excl_scope = _scope_terms(full) | _action_terms(full)
            req_clean = _strip_input_artifact_refs(request)
            req_excl_scope = _scope_terms(req_clean) | _action_terms(req_clean)
            candidates = [root, *allowed.keys()]

            # Parse workflow handoff cues grouped by target specialist.
            handoff_by_target: dict[str, list[list[set[str]]]] = defaultdict(list)
            for cue in cues:
                target, _, pattern = cue.partition(":")
                target = target.strip()
                if target != root and target not in allowed:
                    continue
                groups = _lemmatized_groups(pattern)
                if len(groups) >= 2:
                    handoff_by_target[target].append(groups)

            # Build capability profiles for every eligible specialist in the workflow.
            profiles: dict[str, dict] = {}
            df: dict[str, int] = defaultdict(int)
            for slug in candidates:
                row = all_rows[slug]
                exclusions = _rank_inputs(slug, row["description"], row["tags_json"], row["subcategory"], True)[4]
                if any(
                    exclusion <= (req_excl_scope if (exclusion & _STAGE_EXCLUSION_TERMS) else full_excl_scope)
                    for exclusion in exclusions
                ):
                    if trace is not None:
                        trace[slug] = dict(reason="excluded by description", workflow=root)
                    continue
                pos_desc = _EXCLUDED_USE.split(row["description"], 1)[0]
                h1 = _h1_title(candidate(slug))
                branch_label = allowed.get(slug, "")
                slug_terms = _context_terms(slug.translate(_TERM_SEPARATORS)) - _TOPIC_ONLY
                branch_terms = _context_terms(branch_label) - _TOPIC_ONLY
                desc_terms = _context_terms(f"{pos_desc} {h1}", include_past=False) - _TOPIC_ONLY
                tags = json.loads(row["tags_json"])
                tag_groups = [_lemmatized_groups(tag[8:]) for tag in tags if tag.startswith("trigger:")]
                tag_groups = [gs for gs in tag_groups if len(gs) >= 2]
                # Detect tool-gated triggers (e.g. every trigger requires a single brand/tool token like "remotion").
                tool_gate: set[str] = set()
                if tag_groups and len(tag_groups[0][0]) <= 2:
                    common_first = set.intersection(*(gs[0] for gs in tag_groups))
                    if common_first and common_first <= slug_terms:
                        tool_gate = common_first
                cue_terms = {t for gs in handoff_by_target.get(slug, ()) for g in gs for t in g}
                tag_terms = {t for gs in tag_groups for g in gs for t in g}
                profile_terms = slug_terms | branch_terms | desc_terms | tag_terms | cue_terms
                for term in profile_terms:
                    df[term] += 1
                profiles[slug] = dict(
                    slug_terms=slug_terms,
                    branch_terms=branch_terms,
                    desc_terms=desc_terms,
                    cap_terms=slug_terms | branch_terms | desc_terms,
                    tag_groups=tag_groups,
                    tool_gate=tool_gate,
                    handoff_groups=handoff_by_target.get(slug, ()),
                )

            if not profiles:
                return []

            def term_weight(term: str) -> float:
                base = 1.0 / (1.0 + 0.45 * max(0, df.get(term, 1) - 1))
                return base * 0.25 if term in _LIGHT_TERMS else base

            def dedup_score(matched_lemmas: set[str], tokens_map: dict[str, set[str]]) -> tuple[float, set[str]]:
                total = 0.0
                surface: set[str] = set()
                for tok, lset in tokens_map.items():
                    overlap = lset & matched_lemmas
                    if overlap:
                        surface.add(tok)
                        if lset & _LIGHT_TERMS:
                            total += min(term_weight(m) for m in (lset & _LIGHT_TERMS))
                        else:
                            total += max(term_weight(m) for m in overlap)
                return total, surface

            # Determine whether the request expresses a production/planning action (not pure debug/sort/nouns).
            has_prod_action = bool(action_set & _PROD_ACTIONS)
            first_word = next(iter(re.findall(r"[a-z]+", request.lower())), "")
            pure_non_prod = first_word in _NON_PROD_VERBS and not (action_set & (_PROD_ACTIONS - _LIGHT_TERMS))
            if pure_non_prod and action_mode:
                return []

            # In non-action workflows, honor output/request precedence over source-only context.
            output_ctx = output_set
            request_ctx = action_set

            scored: list[tuple[float, str, set[str], int, bool]] = []
            for slug, prof in profiles.items():
                # Channel 1: Authored workflow handoff cues (accumulate ALL satisfied cues; no flat 2.5 cap).
                all_cue_hits: set[str] = set()
                best_groups = 0
                primary_hit = False
                for groups in prof["handoff_groups"]:
                    if action_mode and groups[0].isdisjoint(action_set):
                        continue
                    if any(g.isdisjoint(context_set) for g in groups):
                        continue
                    hits = {t for g in groups for t in (g & context_set)}
                    _, cue_surf = dedup_score(hits, ctx_tokens)
                    if len(cue_surf) < 2 or hits.isdisjoint(action_set):
                        continue
                    all_cue_hits.update(hits)
                    if len(groups) > best_groups:
                        best_groups = len(groups)
                    if not groups[0].isdisjoint(output_set):
                        primary_hit = True

                # Channel 2: Specialist capability profile (description + H1 + branch + trigger tags).
                trigger_hits: set[str] = set()
                for gs in prof["tag_groups"]:
                    if not any(g.isdisjoint(context_set) for g in gs):
                        th = {t for g in gs for t in (g & context_set)}
                        _, th_surf = dedup_score(th, ctx_tokens)
                        if len(th_surf) >= 2 and not th.isdisjoint(action_set):
                            trigger_hits.update(th)

                cap_hits = prof["cap_terms"] & context_set
                cap_non_light = {t for t in (cap_hits | trigger_hits) if t not in _LIGHT_TERMS}
                cap_weight, cap_surf = dedup_score(cap_non_light, ctx_tokens)
                _, cap_act_surf = dedup_score(cap_non_light, act_tokens)

                cap_qualified = False
                if action_mode:
                    if has_prod_action:
                        gate = prof["tool_gate"]
                        if gate and gate.isdisjoint(context_set):
                            cap_qualified = False
                        elif trigger_hits and cap_weight >= 1.35:
                            cap_qualified = True
                        elif len(cap_surf) >= 2 and len(cap_act_surf) >= 1 and cap_weight >= 1.50:
                            cap_qualified = True
                else:
                    # Non-action workflow: preserve rank() semantics on branch specialists (not root without cue).
                    if slug != root:
                        if prof["tag_groups"]:
                            if trigger_hits and not trigger_hits.isdisjoint(action_set):
                                cap_qualified = True
                        else:
                            raw_cap = (prof["slug_terms"] | prof["desc_terms"]) & context_set
                            _, raw_surf = dedup_score(raw_cap, ctx_tokens)
                            if len(raw_surf) >= 2 and not raw_cap.isdisjoint(action_set):
                                cap_qualified = True
                                cap_non_light = raw_cap

                if not all_cue_hits and not cap_qualified:
                    if trace is not None and "score" not in trace[slug]:
                        _, dbg_surf = dedup_score(cap_hits, ctx_tokens)
                        trace[slug] = dict(reason="workflow cue not met", workflow=root, matched=sorted(dbg_surf))
                    continue

                # Combine all domain evidence continuously per unique token (no flat 2.5 ceiling or stem double-count).
                all_hits = set(all_cue_hits)
                if cap_qualified or all_cue_hits:
                    all_hits.update(cap_non_light)
                    all_hits.update(trigger_hits)
                evidence, surf_hits = dedup_score(all_hits, ctx_tokens)
                if len(surf_hits) < 2 or evidence < 0.65:
                    continue
                action_ev, _ = dedup_score(all_hits, act_tokens)

                if all_cue_hits:
                    base = float(best_groups) + (0.5 if primary_hit else 0.0)
                else:
                    in_out = bool(cap_non_light & output_set) or bool(trigger_hits & output_set)
                    base = 1.5 + (0.5 if in_out else 0.0)

                # In non-action mode, prioritize candidates matching output/request directly over context-only.
                tier = 0
                if not action_mode:
                    if all_hits <= output_ctx or (all_cue_hits and not all_cue_hits.isdisjoint(output_set)):
                        tier = 2
                    elif not all_hits.isdisjoint(request_ctx):
                        tier = 1

                score = round(base + 0.9 * evidence + 0.4 * action_ev, 3)
                scored.append((score, slug, surf_hits, tier, all_hits))
                if trace is not None:
                    trace[slug] = dict(reason="not selected by ranking or task limits", workflow=root,
                                       score=score, matched=sorted(surf_hits))

            if not scored:
                return []

            if not action_mode:
                best_tier = max(item[3] for item in scored)
                if best_tier > 0:
                    scored = [item for item in scored if item[3] == best_tier]

            scored.sort(key=lambda item: (-item[0], all_rows[item[1]]["tokens"], item[1]))
            top = scored[0]
            if len(scored) == 1:
                if trace is not None:
                    trace[top[1]] = dict(reason="workflow match", workflow=root,
                                         score=top[0], matched=sorted(top[2]))
                return [(top[0], top[1], top[2])]

            runner = scored[1]
            runner_uniq_ev, _ = dedup_score(
                runner[4], {tok: lset for tok, lset in act_tokens.items() if tok in (runner[2] - top[2])},
            )
            top_uniq_ev, _ = dedup_score(
                top[4], {tok: lset for tok, lset in act_tokens.items() if tok in (top[2] - runner[2])},
            )
            # Genuine multi-stage brief: runner-up carries substantial independent requested action evidence.
            two_stage = runner_uniq_ev >= 1.5 and runner[0] >= top[0] * 0.65
            decisive = not two_stage and (
                (top[0] >= runner[0] * 1.35 and (top[0] - runner[0]) >= 1.2)
                or (runner_uniq_ev < 1.15 and top_uniq_ev >= runner_uniq_ev + 1.0
                    and top[0] >= runner[0] * 1.20 and (top[0] - runner[0]) >= 1.0)
            )
            if decisive:
                if trace is not None:
                    trace[top[1]] = dict(reason="workflow match", workflow=root,
                                         score=top[0], matched=sorted(top[2]))
                return [(top[0], top[1], top[2])]

            competitive = [item for item in scored if top[0] < item[0] * 1.35 or (top[0] - item[0]) < 1.2]
            if trace is not None:
                for sc, slug, hits, _, _ in competitive:
                    trace[slug] = dict(reason="ambiguous handoff", workflow=root,
                                       score=sc, matched=sorted(hits))
            return [(sc, slug, hits) for sc, slug, hits, _, _ in competitive]

        @cache
        def catalog_index():
            entries = []
            cdf: dict[str, int] = defaultdict(int)
            for slug, row, via_bridge in rankable:
                pos_desc = _EXCLUDED_USE.split(row["description"], 1)[0]
                slug_terms = _context_terms(slug.translate(_TERM_SEPARATORS)) - _TOPIC_ONLY
                desc_terms = _context_terms(pos_desc, include_past=False) - _TOPIC_ONLY
                tags = json.loads(row["tags_json"])
                tag_groups = [_lemmatized_groups(tag[8:]) for tag in tags if tag.startswith("trigger:")]
                tag_groups = [gs for gs in tag_groups if len(gs) >= 2]
                titles = [_scope_terms(tag[6:]) for tag in tags if tag.startswith("title:")]
                exclusions = _rank_inputs(slug, row["description"], row["tags_json"], row["subcategory"], True)[4]
                tool_gate: set[str] = set()
                if tag_groups and len(tag_groups[0][0]) <= 2:
                    common_first = set.intersection(*(gs[0] for gs in tag_groups))
                    if common_first and common_first <= slug_terms:
                        tool_gate = common_first
                elif not tag_groups and len(slug_terms) == 1:
                    only = next(iter(slug_terms))
                    if re.search(rf"\b{re.escape(only.capitalize())}\b", pos_desc):
                        tool_gate = {only}
                tag_terms = {t for gs in tag_groups for g in gs for t in g}
                all_prof = slug_terms | desc_terms | tag_terms
                for t in all_prof:
                    cdf[t] += 1
                entries.append((slug, row, via_bridge, slug_terms, desc_terms, tag_groups, titles, exclusions, tool_gate, all_prof))
            return entries, cdf

        def rank(query: str) -> list[tuple[float, str, set[str]]]:
            # Taxonomy tags can boost a match, but can't identify the task on their own.
            scope = _scope_terms(query)
            explicit = _explicit_terms(query.translate(_TERM_SEPARATORS), scope)
            distinct = _terms(query.translate(_TERM_SEPARATORS)) - _CONVERSATIONAL_TERMS
            if len(distinct) < 2 and len(explicit) < 2:
                return []
            if not curated_only:
                terms = _terms(query) - _CONVERSATIONAL_TERMS
                matches = []
                for slug, row, via_bridge in rankable:
                    triggers, slug_terms, description_terms, tag_terms, exclusions, cues_t, titles = _rank_inputs(
                        slug, row["description"], row["tags_json"], row["subcategory"], False,
                    )
                    if any(exclusion <= (exclusions_scope or scope) for exclusion in exclusions):
                        continue
                    if cues_t:
                        hits = set()
                        for cue in cues_t:
                            hits.update(cue_hits(cue, explicit))
                    else:
                        if len(distinct) < 2:
                            continue
                        hits = distinct & triggers
                        if len(hits) < 2:
                            for title in titles:
                                if len(title) >= 3 and title <= scope:
                                    hits = title
                                    break
                    if len(hits) < 2 or (requested is not None and hits.isdisjoint(requested)):
                        continue
                    score = (
                        4.0 * len(terms & slug_terms)
                        + 2.5 * len(terms & description_terms)
                        + 2.0 * len(terms & tag_terms)
                    )
                    if via_bridge:
                        score *= 0.9
                    score *= 0.85 + 0.15 * (row["health_score"] / 100.0)
                    matches.append((round(score, 2), slug, hits))
                return sorted(matches, key=lambda item: (-item[0], all_rows[item[1]]["tokens"], item[1]))

            if _CONCEPTUAL_ONLY.search(query.strip()):
                return []

            entries, cdf = catalog_index()
            n_cat = max(1, len(entries))
            small_catalog = n_cat <= 6
            q_tokens = _token_lemmas(query)
            q_lemmas = {m for lset in q_tokens.values() for m in lset}
            excl_scope = (exclusions_scope or scope) | q_lemmas

            def cat_weight(term: str) -> float:
                if term in _LIGHT_TERMS or term in _GENERIC_TECH_TERMS:
                    return 0.15
                return 1.6 * math.log((n_cat + 1.5) / (cdf.get(term, 1) + 0.5)) / math.log(n_cat + 1.5)

            generic_or_light = _LIGHT_TERMS | _GENERIC_TECH_TERMS

            def dedup_cat(matched_lemmas: set[str]) -> tuple[float, set[str], int, float]:
                total = 0.0
                surface: set[str] = set()
                non_gen = 0
                min_w = 9.9
                for tok, lset in q_tokens.items():
                    overlap = lset & matched_lemmas
                    if overlap:
                        surface.add(tok)
                        w = 0.15 if (lset & generic_or_light) else max(cat_weight(m) for m in overlap)
                        total += w
                        if w >= 0.55:
                            non_gen += 1
                            min_w = min(min_w, w)
                return total, surface, non_gen, (0.0 if min_w == 9.9 else min_w)

            matches = []
            for slug, row, via_bridge, slug_terms, desc_terms, tag_groups, titles, exclusions, tool_gate, all_prof in entries:
                if any(exclusion <= excl_scope for exclusion in exclusions):
                    if trace is not None and "score" not in trace[slug]:
                        trace[slug] = dict(reason="excluded by description")
                    continue

                # Channel 1: Lemmatized trigger groups (per-token deduplicated).
                cue_lemmas: set[str] = set()
                for gs in tag_groups:
                    if not any(g.isdisjoint(q_lemmas) for g in gs):
                        th = {t for g in gs for t in (g & q_lemmas)}
                        _, s_th, _, _ = dedup_cat(th)
                        if len(s_th) >= 2 and (requested is None or not th.isdisjoint(requested)):
                            cue_lemmas.update(th)

                # Channel 2: Structured capability profile (slug + description + lazy H1) with IDF & anchor gates.
                cap_terms = slug_terms | desc_terms
                if q_lemmas & cap_terms:
                    h1 = _h1_title(candidate(slug))
                    if h1:
                        cap_terms = cap_terms | (_context_terms(h1, include_past=False) - _TOPIC_ONLY)

                cap_w, cap_surf, cap_ng, cap_min_w = dedup_cat(cap_terms)
                cap_qualified = False
                explicit_tool = bool(tool_gate) and not tool_gate.isdisjoint(q_lemmas)
                if small_catalog:
                    if not tag_groups and len(cap_surf) >= 2:
                        cap_qualified = True
                    elif not tag_groups:
                        for title in titles:
                            if len(title) >= 3 and title <= scope:
                                cap_qualified = True
                                cap_terms = cap_terms | title
                                break
                else:
                    # Named tool/mode skills (e.g. caveman, ponytail, remotion) qualify cleanly when explicitly named.
                    if explicit_tool and len(cap_surf) >= 2:
                        cap_qualified = True
                    elif not tool_gate:
                        trig_union = {t for gs in tag_groups for g in gs for t in g}
                        domain_ok = (not tag_groups) or bool(q_lemmas & trig_union)
                        if domain_ok and cap_ng >= 2 and (
                            (len(cap_surf) >= 3 and cap_w >= 2.55)
                            or (len(cap_surf) >= 2 and cap_w >= 2.75 and cap_min_w >= 1.1)
                        ):
                            cap_qualified = True
                        elif not tag_groups:
                            for title in titles:
                                if len(title) >= 3 and title <= scope:
                                    cap_qualified = True
                                    cap_terms = cap_terms | title
                                    break

                if not cue_lemmas and not cap_qualified:
                    if trace is not None and "score" not in trace[slug]:
                        trace[slug] = dict(reason="trigger group not met" if tag_groups else "insufficient matching terms",
                                           matched=sorted(cap_surf))
                    continue

                combined = cue_lemmas | cap_terms
                ev, surf_hits, ng_hits, _ = dedup_cat(combined)
                if len(surf_hits) < 2 or (requested is not None and combined.isdisjoint(requested)):
                    continue
                if not small_catalog and not cue_lemmas and not explicit_tool and ng_hits < 2:
                    continue

                slug_ev, _, _, _ = dedup_cat(slug_terms)
                desc_ev, _, _, _ = dedup_cat(desc_terms)
                score = (2.5 if cue_lemmas else 0.0) + 1.5 * ev + 1.2 * slug_ev + 0.8 * desc_ev
                if via_bridge:
                    score *= 0.9
                score *= 0.85 + 0.15 * (row["health_score"] / 100.0)
                matches.append((round(score, 2), slug, surf_hits))
                if trace is not None and score > trace[slug].get("score", -1):
                    trace[slug] = dict(reason="not selected by ranking or task limits",
                                       score=round(score, 2), matched=sorted(surf_hits))
            return sorted(matches, key=lambda item: (-item[0], all_rows[item[1]]["tokens"], item[1]))

        def linked_matches(query: str) -> list[tuple[float, str, set[str]]]:
            matches = rank(query)
            primary = next((match for match in matches if route(match[1])), None)
            if primary is None:
                return []
            if max_nodes > 1:
                # Within a clause, require independent evidence and an authored link.
                _, first, hits = primary
                for candidate in matches[1:]:
                    _, other, extra = candidate
                    if hits - extra and extra - hits and route(other) and (
                        other in branches(first) or first in branches(other)
                    ):
                        return [primary, candidate]
            return [primary]

        handoff_only = scoped
        if exact in all_rows and (not scoped or exact in allowed):
            seeds = [(100.0, exact, set())]
            if trace is not None:
                trace[exact] = dict(reason="exact name", score=100, matched=[exact])
        elif curated_only:
            # Remove exclusions before splitting so a negated compound can't become a new task.
            if scoped:
                # Keep full pre-preservation text for `Not for ...` exclusion checks.
                positive = _strip_scoped_exclusions(query_or_slug)
            else:
                positive = _QUERY_EXCLUSION.sub(" ", query_or_slug)
            parts = _TASK_BREAK.split(positive)
            clauses = [part for part in parts if not _TASK_ASIDE.search(part)]
            if len(clauses) != len(parts):
                positive = ". ".join(clauses)
                query_or_slug = positive
            procedure, lookup = _intent_queries(clauses, positive)
            if lookup != positive:
                query_or_slug = lookup
            if not procedure:
                clauses = []
            elif procedure != lookup:
                clauses = _TASK_BREAK.split(procedure)
            if scoped:
                output, request, context, full = _workflow_request(procedure)
                seeds = []
                if request and current_root:
                    seeds = scoped_match(output, request, context, full, workflow)
                    if len(seeds) > 1:
                        if trace is not None:
                            for _, slug, _ in seeds:
                                trace[slug]["reason"] = "ambiguous workflow specialists"
                        seeds = []
                handoff_only = not _saved_lookup(lookup)
            else:
                long_prompt = len(procedure) > 240
                winners = []
                seeds = []
                # Separate clauses can request unrelated skills.
                if long_prompt or (max_nodes > 1 and len(clauses) > 1):
                    winners = [match for clause in dict.fromkeys(clauses) for match in linked_matches(clause)]
                    winners.sort(key=lambda item: (-item[0], all_rows[item[1]]["tokens"], item[1]))
                if max_nodes > 1 and winners:
                    primary = winners[0]
                    for other in winners[1:]:
                        if primary[1] != other[1] and primary[2] - other[2] and other[2] - primary[2]:
                            seeds = [primary, other]
                            break
                if not seeds:
                    seeds = winners[:1] if long_prompt else linked_matches(procedure)
        else:
            seeds = rank(query_or_slug)

        if not seeds:
            return {
                "query": query_or_slug, "domain": domain or "all", "nodes": [],
                **({"handoff_only": True} if handoff_only else {}),
                "suppressed_conflicts": [], "redirects": [],
                "budget": {"limit": token_budget, "allocated_full_tokens": 0},
            }

        # Redirect superseded seeds and build bounded neighborhood
        selected: dict[str, dict] = {}
        redirects = []
        suppressed_conflicts = []
        conflict_set: set[str] = set()

        def register_conflicts(slug: str) -> None:
            for edge in self.db.execute(
                "SELECT dst, reason FROM edges WHERE src=? AND relation='conflicts_with'", (slug,)
            ):
                conflict_set.add(edge["dst"])

        # Seed up to 2 top matches
        for score, raw_slug, _ in seeds:
            if len(selected) >= min(2, max_nodes):
                break
            resolved = route(raw_slug)
            if resolved is None:
                continue
            canon, chain = resolved
            if canon != raw_slug:
                redirects.append({"from": raw_slug, "to": canon, "chain": chain})
                if trace is not None:
                    trace[raw_slug].update(reason="superseded", target=canon)
                    trace[canon]["via"] = raw_slug
            if canon in selected:
                continue
            if canon in conflict_set:
                suppressed_conflicts.append({"slug": canon, "reason": "conflicts_with higher-ranked selected skill"})
                if trace is not None:
                    trace[canon]["reason"] = "conflicts with higher-ranked skill"
                continue
            row = all_rows[canon]
            via_bridge = bool(domain and row["domain"] != domain and domain in domain_bridges.get(canon, set()))
            selected[canon] = {
                "slug": canon,
                "role": "focal",
                "hop": 0,
                "relevance": score,
                "via_bridge": via_bridge,
                "row": row,
                "edges_out": [],
            }
            register_conflicts(canon)

        # Bounded BFS expansion (requires -> precedes -> complements)
        frontier = list(selected.keys())
        for hop in range(1, hops + 1):
            next_frontier = []
            for cur in frontier:
                if len(selected) >= max_nodes:
                    break
                neighbors = self.db.execute(
                    """
                    SELECT e.dst, e.relation, e.weight, e.reason
                    FROM edges e JOIN skills s ON s.slug = e.dst
                    WHERE e.src = ? AND s.status = 'active'
                      AND e.relation IN ('requires', 'precedes', 'complements')
                    ORDER BY
                      CASE e.relation WHEN 'requires' THEN 0 WHEN 'precedes' THEN 1 ELSE 2 END,
                      e.weight DESC, s.health_score DESC
                    """,
                    (cur,),
                ).fetchall()
                for nb in neighbors:
                    dst = nb["dst"]
                    resolved = route(dst)
                    if resolved is None:
                        continue
                    canon, chain = resolved
                    selected[cur]["edges_out"].append({
                        "relation": nb["relation"], "target": dst, "reason": nb["reason"],
                    })
                    if dst in selected or len(selected) >= max_nodes:
                        continue
                    if canon != dst:
                        redirects.append({"from": dst, "to": canon, "chain": chain})
                    if canon in selected:
                        continue
                    if canon in conflict_set:
                        suppressed_conflicts.append({"slug": canon, "reason": f"conflicts_with active selection (reached via {cur}->{nb['relation']})"})
                        continue
                    selected[canon] = {
                        "slug": canon,
                        "role": "prerequisite" if nb["relation"] == "requires" else "neighbor",
                        "hop": hop,
                        "relevance": round(nb["weight"], 2),
                        "via_bridge": False,
                        "row": all_rows[canon],
                        "edges_out": [],
                    }
                    register_conflicts(canon)
                    next_frontier.append(canon)
            frontier = next_frontier

        # Progressive-disclosure budget allocation:
        #   - Prerequisites + top focal skills get `load_full: true` while within token_budget.
        #   - Remaining neighbors stay Tier-1 metadata pointers (`load_full: false`).
        allocated_tokens = 0
        marked_used = mark_used and not self.read_only
        ordered = sorted(
            selected.values(),
            key=lambda n: (0 if n["role"] == "prerequisite" else (1 if n["role"] == "focal" else 2), n["hop"], -n["relevance"]),
        )
        nodes_out = []
        used_slugs = []
        for node in ordered:
            row = node["row"]
            can_load_full = (
                node["role"] in {"focal", "prerequisite"}
                and allocated_tokens + row["tokens"] <= token_budget
            )
            if can_load_full:
                allocated_tokens += row["tokens"]
                if marked_used:
                    used_slugs.append(row["slug"])
                if texts is not None:
                    raw = candidate(row["slug"])
                    assert raw is not None
                    texts[row["slug"]] = raw
            nodes_out.append({
                "slug": row["slug"],
                "role": node["role"],
                "hop": node["hop"],
                "disclosure": "tier2_load_full" if can_load_full else "tier1_pointer_only",
                "load_full": can_load_full,
                "domain": row["domain"],
                "subcategory": row["subcategory"],
                "also_domains": sorted(domain_bridges.get(row["slug"], set())),
                "via_bridge": node["via_bridge"],
                "description": row["description"],
                "tokens": row["tokens"],
                "health_score": row["health_score"],
                "scripts": json.loads(row["scripts_json"]),
                "references": json.loads(row["references_json"]),
                "sha256": row["sha256"],
                "path": row["path"],
                "edges": node["edges_out"][:6],
                "branches": {dst: reason for dst, reason in branches(row["slug"]).items()
                             if dst not in selected and dst not in conflict_set} if can_load_full else {},
            })

        self._mark_used(used_slugs)

        return {
            "query": query_or_slug,
            "domain": domain or "all",
            "hops": hops,
            "nodes": nodes_out,
            **({"handoff_only": True} if handoff_only else {}),
            "redirects": redirects,
            "suppressed_conflicts": suppressed_conflicts,
            "budget": {
                "limit": token_budget,
                "allocated_full_tokens": allocated_tokens,
                "pointer_only_nodes": sum(1 for n in nodes_out if not n["load_full"]),
                "marked_used": marked_used,
            },
        }

    def pathologies(self, *, stale_days: int = 45, max_per_subcategory: int = 5) -> dict:
        """Detect structural graph pathologies for the periodic optimizer."""
        now = int(time.time())
        stale_cutoff = now - stale_days * 86400
        active = [dict(r) for r in self.db.execute("SELECT * FROM skills WHERE status='active'")]
        by_slug = {r["slug"]: r for r in active}

        # 1. Superseded active skills (safe to archive!)
        superseded = []
        for row in self.db.execute(
            "SELECT e.src AS newer, e.dst AS older, e.reason FROM edges e "
            "JOIN skills s1 ON s1.slug=e.src JOIN skills s2 ON s2.slug=e.dst "
            "WHERE e.relation='supersedes' AND s1.status='active' AND s2.status='active'"
        ):
            superseded.append(dict(row))

        # 2. Bloated / low-health skills (safe to auto-optimize!)
        bloated = [
            {"slug": r["slug"], "domain": r["domain"], "subcategory": r["subcategory"],
             "lines": r["lines"], "tokens": r["tokens"], "health_score": r["health_score"]}
            for r in active
            if r["lines"] > 150 or r["tokens"] > 1200 or r["health_score"] < 75
        ]
        bloated.sort(key=lambda x: (x["health_score"], -x["tokens"], x["slug"]))

        # Declared conflicts express incompatible rules, not duplicate procedures.
        conflicts = {tuple(row) for row in self.db.execute(
            "SELECT src, dst FROM edges WHERE relation='conflicts_with' AND origin!='inferred' AND src < dst"
        )}
        adj: dict[str, set[str]] = defaultdict(set)
        edge_weights: dict[tuple[str, str], float] = {}
        for row in self.db.execute(
            "SELECT src, dst, weight FROM edges WHERE relation='overlaps_with' AND weight >= 0.35 AND src < dst"
        ):
            if (row["src"], row["dst"]) in conflicts:
                continue
            adj[row["src"]].add(row["dst"])
            adj[row["dst"]].add(row["src"])
            edge_weights[(min(row["src"], row["dst"]), max(row["src"], row["dst"]))] = max(
                edge_weights.get((min(row["src"], row["dst"]), max(row["src"], row["dst"])), 0.0),
                row["weight"],
            )
        visited: set[str] = set()
        clusters = []
        for node in sorted(adj):
            if node in visited:
                continue
            comp = []
            stack = [node]
            while stack:
                cur = stack.pop()
                if cur in visited:
                    continue
                visited.add(cur)
                comp.append(cur)
                stack.extend(adj[cur] - visited)
            if len(comp) >= 2:
                comp.sort()
                max_w = max(
                    (edge_weights.get((min(a, b), max(a, b)), 0.0) for a in comp for b in comp if a < b),
                    default=0.0,
                )
                clusters.append({
                    "skills": comp,
                    "size": len(comp),
                    "max_similarity": round(max_w, 3),
                    "recommended_action": "review boundaries and compare sources",
                })
        clusters.sort(key=lambda c: (-c["size"], -c["max_similarity"]))

        # 4. Prefix sprawl families (>= 3 skills sharing a prefix)
        prefixes: dict[str, list[str]] = defaultdict(list)
        for r in active:
            pref = r["slug"].split("-", 1)[0]
            if len(pref) >= 4:
                prefixes[pref].append(r["slug"])
        sprawl = [
            {"prefix": p, "count": len(s), "skills": sorted(s)}
            for p, s in sorted(prefixes.items())
            if len(s) >= 3
        ]

        # 5. Subcategory overflow
        buckets: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for r in active:
            buckets[(r["domain"], r["subcategory"])].append(r)
        overflows = [
            {"domain": d, "subcategory": s, "count": len(items), "limit": max_per_subcategory,
             "skills": [x["slug"] for x in sorted(items, key=lambda x: (-x["health_score"], x["slug"]))]}
            for (d, s), items in sorted(buckets.items())
            if len(items) > max_per_subcategory
        ]

        # 6. Stale unused skills
        stale = [
            {"slug": r["slug"], "domain": r["domain"], "subcategory": r["subcategory"],
             "use_count": r["use_count"], "health_score": r["health_score"],
             "age_days": max(0, (now - r["created_at"]) // 86400)}
            for r in active
            if r["use_count"] == 0 and r["created_at"] <= stale_cutoff and r["health_score"] < 80
        ]

        # 7. Hub skills (high degree — must stay ultra-lean!)
        hubs = []
        for row in self.db.execute(
            "SELECT src AS slug, count(*) AS degree FROM edges "
            "WHERE relation IN ('requires', 'precedes', 'complements') GROUP BY src HAVING degree >= 3 ORDER BY degree DESC LIMIT 5"
        ):
            if row["slug"] in by_slug:
                s = by_slug[row["slug"]]
                hubs.append({"slug": s["slug"], "degree": row["degree"], "tokens": s["tokens"], "health_score": s["health_score"]})

        # 8. Broken / escaping relative links or dangling symlinks inside active bundles
        broken_links = []
        for r in active:
            skill_path = Path(r["path"])
            if not skill_path.is_file():
                continue
            try:
                rec = load_skill_file(skill_path, inferred_domain=r["domain"], inferred_subcategory=r["subcategory"])
                broken = find_broken_links(rec)
            except OSError:
                continue
            if any(broken.values()):
                broken_links.append({
                    "slug": r["slug"],
                    "domain": r["domain"],
                    "subcategory": r["subcategory"],
                    "path": r["path"],
                    **broken,
                })
        broken_links.sort(key=lambda x: x["slug"])

        return {
            "superseded": superseded,
            "bloated": bloated,
            "declared_conflicts": sorted(conflicts),
            "overlap_clusters": clusters,
            "sprawl_families": sprawl,
            "overflows": overflows,
            "stale_unused": stale,
            "hub_skills": hubs,
            "broken_links": broken_links,
        }

    def record_maintenance(
        self,
        *,
        mode: str,
        before: dict,
        after: dict,
        overlaps_found: int,
        actions_applied: list[dict],
        pending_queue: list[dict],
    ) -> int:
        now = int(time.time())
        with self.db:
            cur = self.db.execute(
                """
                INSERT INTO maintenance_runs (
                    ran_at, mode, skills_before, skills_after, tokens_before, tokens_after,
                    avg_health_before, avg_health_after, overlaps_found,
                    actions_applied_json, pending_queue_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now, mode,
                    before["active_skills"], after["active_skills"],
                    before["total_tokens"], after["total_tokens"],
                    before["avg_health_score"], after["avg_health_score"],
                    overlaps_found,
                    json.dumps(actions_applied, ensure_ascii=False),
                    json.dumps(pending_queue, ensure_ascii=False),
                ),
            )
            return int(cur.lastrowid)

    def history(self, *, limit: int = 10) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM maintenance_runs ORDER BY id DESC LIMIT ?", (max(1, min(limit, 50)),)
        ).fetchall()
        out = []
        for r in rows:
            out.append({
                "id": r["id"],
                "ran_at": r["ran_at"],
                "mode": r["mode"],
                "skills": {"before": r["skills_before"], "after": r["skills_after"]},
                "tokens": {"before": r["tokens_before"], "after": r["tokens_after"], "delta": r["tokens_after"] - r["tokens_before"]},
                "avg_health": {"before": r["avg_health_before"], "after": r["avg_health_after"]},
                "overlaps_found": r["overlaps_found"],
                "actions_applied": json.loads(r["actions_applied_json"]),
                "pending_queue_count": len(json.loads(r["pending_queue_json"])),
            })
        return out

    def maintenance_due(self, *, max_age_days: int = 7) -> dict:
        """Check whether periodic skill-graph maintenance is due."""
        active = self.db.execute("SELECT count(*) FROM skills WHERE status='active'").fetchone()[0]
        last = self.db.execute("SELECT ran_at, mode FROM maintenance_runs ORDER BY id DESC LIMIT 1").fetchone()
        now = int(time.time())
        if not last:
            return {"due": active >= 5, "reason": "never_maintained" if active >= 5 else "ok", "days_since_last": None}
        days = round((now - last["ran_at"]) / 86400, 1)
        due = days >= max_age_days
        return {"due": due, "reason": f"{days}d >= {max_age_days}d" if due else "ok", "days_since_last": days}

    def _saved_matches(self, query: str, loaded: list[dict], preflight: bool) -> list[dict]:
        index = self.state / "reviewed.sqlite3"
        if index.is_symlink():
            raise RuntimeError("knowledge graph must not be symlinked")
        if not index.is_file():
            return []
        try:
            from ig_graph import KnowledgeGraph
        except ImportError as exc:
            raise RuntimeError("install yt-cortex alongside skill-drawer to read saved knowledge") from exc
        related = None
        if preflight:
            related = set()
            for skill in loaded:
                row = self.db.execute("SELECT sources_json FROM skills WHERE slug=?", (skill["slug"],)).fetchone()
                related.update(json.loads(row["sources_json"]))
        with KnowledgeGraph(self.state, read_only=True) as kg:
            if preflight and _SAVED_CUE.search(query) and getattr(kg, "supports_fallback", False):
                return kg.find(query, compact=True, related_sources=related, fallback=True)["matches"]
            matches = kg.find(query if preflight else query[:240], compact=True, related_sources=related)["matches"]
            # Direct instructions need the guide's own evidence, not unrelated project suggestions.
            if related and not (_SAVED_LOOKUP.search(query) or _SAVED_CUE.search(query) or _RECOMMENDATION.search(query)):
                return [m for m in matches if any(s["id"] in related for s in m["sources"])]
            return matches

    def resolve(
        self,
        task: str,
        *,
        domain: str | None = None,
        hops: int = 1,
        max_nodes: int = 4,
        token_budget: int = 1_800,
        mark_used: bool = True,
        preflight: bool = False,
        preview: SkillRecord | None = None,
        trace: dict | None = None,
        workflow: str | None = None,
    ) -> dict:
        """Single-call agent entrypoint: walk graph + hydrate ONLY load_full skills within budget."""
        if not self.read_only and (self.root / "drawers").is_dir() and not self.db.execute(
            "SELECT 1 FROM skills WHERE status='active' LIMIT 1"
        ).fetchone():
            self.sync()

        texts: dict[str, str] = {}
        walked = self._walk(
            task,
            domain=domain,
            hops=hops,
            max_nodes=max_nodes,
            token_budget=token_budget, mark_used=False, curated_only=preflight, texts=texts, preview=preview, trace=trace,
            workflow=workflow,
        )
        hydrated = []
        pointers = []
        budget = walked["budget"]
        allocated_tokens = 0
        for node in walked["nodes"]:
            skill_path = Path(node["path"])
            location = f"{node['domain']}/{node['subcategory']}"
            tokens = node["tokens"]
            if trace is not None:
                trace[node["slug"]].update(reason="over token budget", tokens=tokens)
            if node["load_full"]:
                raw = texts[node["slug"]]
                tokens = estimate_tokens(raw)
                if allocated_tokens + tokens <= budget["limit"]:
                    meta, body = _parse_frontmatter(raw)
                    if trace is not None:
                        trace[node["slug"]].update(reason="selected", tokens=tokens)
                    skill_dir = skill_path.parent
                    hydrated.append({
                        "slug": node["slug"],
                        "role": node["role"],
                        "location": location,
                        "also_domains": node["also_domains"],
                        "via_bridge": node["via_bridge"],
                        "tokens": tokens,
                        "health_score": node["health_score"],
                        "directory": str(skill_dir),
                        "scripts": [str(skill_dir / rel) for rel in node["scripts"]],
                        # Evidence-only decisions should not add routine context.
                        "references": [str(skill_dir / rel) for rel in node["references"]
                                       if not preflight or rel != "references/synthesis.md" or rel in body],
                        "body": _guide_body(body, task if preflight and task != node["slug"] else None),
                        "branches": node["branches"],
                        "workflow_root": bool(meta.get("handoffs")),
                        **({"check_command": shlex.join(["skdr", "--state", str(self.state), "doctor", "--skill", node["slug"]])}
                           if meta.get("requires") or any(k.startswith("requires-") for k in meta) else {}),
                    })
                    allocated_tokens += tokens
                    continue
            pointers.append({
                "slug": node["slug"],
                "role": node["role"],
                "location": location,
                "description": node["description"][:160],
                "tokens": tokens,
                "load_command": f"skill-drawer resolve --no-mark-used -- {node['slug']}",
            })

        marked_used = mark_used and not self.read_only and preview is None
        if marked_used:
            self._mark_used([skill["slug"] for skill in hydrated])
        budget.update(allocated_full_tokens=allocated_tokens,
                      pointer_only_nodes=len(pointers), marked_used=marked_used)

        # Surface compact, curated matches without opening a second tool.
        knowledge_matches = []
        try:
            found = [] if walked.get("handoff_only") else self._saved_matches(walked["query"], hydrated, preflight)
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            print(f"warning: saved knowledge lookup unavailable: {exc}", file=sys.stderr)
        else:
            for m in found:
                link = m.get("link") or {}
                knowledge_matches.append({
                    "kind": m["kind"],
                    "label": m["label"],
                    "detail": m["detail"][:180],
                    "url": link.get("url") if link.get("status") == "verified" else None,
                    "sources": [s["id"] for s in m["sources"]],
                })

        return {
            "task": task,
            "domain": walked["domain"],
            "loaded": hydrated,
            "neighbors": pointers,
            "knowledge_matches": knowledge_matches,
            "redirects": walked.get("redirects", []),
            "suppressed_conflicts": walked.get("suppressed_conflicts", []),
            "budget": budget,
            "maintenance": {} if preflight else self.maintenance_due(),
        }


def format_resolved_markdown(payload: dict, *, compact: bool = False) -> str:
    """Render a guide with bundle-relative pointers, not the contents of its dependencies."""
    lines = []
    if not (payload["loaded"] or payload["neighbors"] or payload.get("knowledge_matches")):
        return "No matching saved skills or knowledge.\n"

    for sk in payload["loaded"]:
        bridge = " [cross-domain bridge]" if sk["via_bridge"] else ""
        lines.append(f"<!-- skill:{sk['slug']} ({sk['location']}, ~{sk['tokens']} tok){bridge} -->")
        if sk.get("check_command"):
            lines.append(f"Before use, check local prerequisites: `{sk['check_command']}`.")
        base = Path(sk["directory"]) if sk.get("directory") else None
        if base is not None and (sk["scripts"] or sk["references"]):
            lines.extend((f"Bundle base: `{base}` (paths relative to this directory).", ""))
        lines.append(sk["body"])
        for key, label in (
            ("scripts", "Bundled scripts (review before any authorized run)"),
            ("references", "Conditional references (open only if needed)"),
        ):
            paths = []
            if compact and (len(sk[key]) > 12 or sum(map(len, sk[key])) > 1800):
                lines.append(f"{len(sk[key])} {key} in bundle; list only if needed.")
                continue
            for path in sk[key]:
                name = Path(path).relative_to(base).as_posix() if base is not None else path
                if key == "references" and re.search(
                    rf"(?<![\w./-]){re.escape(name)}(?![\w/-]|\.\w)", sk["body"],
                ):
                    continue
                paths.append(f"`{name}`")
            if paths:
                lines.extend(("", f"**{label}:** " + ", ".join(paths)))
        lines.append("")
    branches = {slug: condition for sk in payload["loaded"]
                for slug, condition in sk.get("branches", {}).items()}
    if branches:
        lines.append("## Optional specialists (not loaded)")
        lines.append("Only for a matching need: `skill-drawer resolve --no-mark-used --hops 0 --max-nodes 1 -- SLUG`")
        for slug, condition in list(branches.items())[:4]:
            lines.append(f"- {condition}: `{slug}`")
        lines.append("")

    if payload["neighbors"]:
        lines.append("## Skill pointers (not loaded)")
        for nb in payload["neighbors"]:
            lines.append(f"- `{nb['slug']}` ({nb['location']}, ~{nb['tokens']} tok) — {nb['description']} → `{nb['load_command']}`")
        lines.append("")

    if payload.get("knowledge_matches"):
        lines.append("## Curated Knowledge Graph Matches (Projects & Techniques)")
        for km in payload["knowledge_matches"]:
            url_str = f" ({km['url']})" if km.get("url") else ""
            lines.append(f"- **[{km['kind']}] {km['label']}**{url_str} — {km['detail']}")
        lines.append("")

    if payload["suppressed_conflicts"]:
        sup = ", ".join(c["slug"] for c in payload["suppressed_conflicts"])
        lines.append(f"_Suppressed conflicting skill(s): {sup}_")

    if payload.get("maintenance", {}).get("due"):
        lines.append("_Note: Skill Graph maintenance is due._")

    return "\n".join(lines).rstrip() + "\n"
