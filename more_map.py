#!/usr/bin/env python3
"""
more_map.py — Portrait of a human-AI collaboration

Reads a More Protocol directory and produces a portrait of the collaboration:
session timeline, handoff map, topic threads, tone over time, and the
human's own words.

Usage:
    python3 more_map.py
    python3 more_map.py --more /path/to/more/
    python3 more_map.py --focus greenhouse     # one project
    python3 more_map.py --quotes               # only "In their words"
    python3 more_map.py --no-color
"""

import argparse
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Optional

# ── Optional dependencies ──────────────────────────────────────────────────────

try:
    import yaml
except ImportError:
    print("Error: PyYAML required.  pip install pyyaml", file=sys.stderr)
    sys.exit(1)

try:
    from rich.console import Console
    from rich.markup import escape
    from rich.table import Table
    from rich import box as rich_box
    HAS_RICH = True
except ImportError:
    HAS_RICH = False


# ── Data models ────────────────────────────────────────────────────────────────

@dataclass
class Session:
    date: date
    title: str
    tone: str
    built: str
    mattered: str
    carry_forward: str
    tags: list[str] = field(default_factory=list)
    words: str = ''                       # v0.9: "In their words"
    system: str = ''                      # which AI system wrote it
    system_from_git: bool = False         # taken from the commit, not the entry


@dataclass
class Focus:
    name: str                             # also a tag
    also: list[str] = field(default_factory=list)


@dataclass
class Handoff:
    id: str
    status: str
    subject: str
    thread: str
    tags: list[str]
    created: Optional[date]
    updated: Optional[date]
    expires_after: Optional[str] = None   # legacy (pre-0.7)
    expires: Optional[str] = None         # v0.7: YYYY-MM-DD


@dataclass
class Constraint:
    id: str
    subject: str
    scope: str
    project: Optional[str]
    exempt: list[str]
    tags: list[str]


@dataclass
class Experience:
    date: Optional[date]
    subject: str
    tags: list[str] = field(default_factory=list)


# ── Parsing ────────────────────────────────────────────────────────────────────

_FM_RE   = re.compile(r'^---\s*\n(.*?)\n---\s*\n', re.DOTALL)
_BOLD_RE = re.compile(r'\*\*([^*]+):\*\*\s*(.*?)(?=\n+\*\*|\Z)', re.DOTALL)


def _parse_frontmatter(text: str) -> tuple[dict, str]:
    m = _FM_RE.match(text)
    if not m:
        return {}, text
    try:
        data = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError as e:
        print(f"Warning: YAML parse error in frontmatter: {e}", file=sys.stderr)
        data = {}
    return data, text[m.end():]


def _parse_sections(body: str) -> dict[str, str]:
    """Extract ## Heading → content blocks."""
    sections: dict[str, str] = {}
    current: Optional[str] = None
    lines: list[str] = []
    for line in body.splitlines():
        if line.startswith('## '):
            if current is not None:
                sections[current] = '\n'.join(lines).strip()
            current = line[3:].strip()
            lines = []
        elif current is not None:
            lines.append(line)
    if current is not None:
        sections[current] = '\n'.join(lines).strip()
    return sections


def _parse_bold_fields(body: str) -> dict[str, str]:
    """Extract **Field:** value pairs from old-format journal entries."""
    return {m.group(1).strip(): m.group(2).strip() for m in _BOLD_RE.finditer(body)}


def _to_date(val) -> Optional[date]:
    if val is None:
        return None
    if isinstance(val, date):
        return val
    try:
        return datetime.strptime(str(val), '%Y-%m-%d').date()
    except ValueError:
        return None


def _system_name(raw) -> str:
    """'Claude Opus 5.5' and 'claude-opus-5-5' are the same system."""
    return re.sub(r'[^a-z0-9]+', '-', str(raw or '').lower()).strip('-')


def _systems_from_git(more_path: Path) -> dict[str, str]:
    """Who co-authored the commit that added each journal entry, by file name.

    Entries older than the `system` field don't say which model wrote them, but
    the commit often does. Empty when the store isn't a git repository.
    """
    try:
        r = subprocess.run(
            ['git', '-C', str(more_path), 'log', '--reverse', '--diff-filter=A', '--name-only', '-z',
             '--format=%x01%(trailers:key=Co-Authored-By,valueonly,separator=%x02)', '--', 'journal'],
            capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return {}
    if r.returncode != 0:
        return {}
    found: dict[str, str] = {}
    for commit in r.stdout.split('\x01')[1:]:
        parts = [p.strip('\n') for p in commit.split('\0')]
        # Only a trailer that names an AI system; a human co-author isn't one.
        who = next((_system_name(t.split('<')[0]) for t in parts[0].split('\x02')
                    if re.search(r'claude|gpt|gemini|llama|mistral|qwen|\bai\b', t.split('<')[0], re.I)), '')
        for name in parts[1:]:
            if name and who:
                found.setdefault(Path(name).name, who)
    return found


def load_focuses(more_path: Path) -> list[Focus]:
    """The index's `## Focus` table (v0.9). Empty when there isn't one."""
    index = more_path / 'MEMORY.md'
    if not index.exists():
        return []
    focuses, inside = [], False
    for line in index.read_text().splitlines():
        if line.startswith('## '):
            inside = line[3:].strip().lower() == 'focus'
        elif inside and line.lstrip().startswith('|'):
            cells = [c.strip() for c in line.strip().strip('|').split('|')]
            name = cells[0].strip('`* ')
            if name and name.lower() != 'focus' and not set(name) <= set('-: '):
                also = [w.strip() for w in cells[1].split(',') if w.strip()] if len(cells) > 1 else []
                focuses.append(Focus(name, also))
    return focuses


def find_focus(wanted: str, focuses: list[Focus]) -> Optional[str]:
    """The tag for a focus named directly or by one of its other words."""
    w = wanted.strip().lower()
    for f in focuses:
        if f.name.lower() == w:
            return f.name
    for f in focuses:
        if w in (a.lower() for a in f.also):
            return f.name
    return None


def load_sessions(more_path: Path) -> list[Session]:
    journal_dir = more_path / 'journal'
    if not journal_dir.exists():
        return []
    sessions = []
    from_git = _systems_from_git(more_path)
    # By stem: '2026-04-05-2' follows '2026-04-05', but with '.md' on it wouldn't.
    for f in sorted(journal_dir.glob('*.md'), key=lambda p: p.stem):
        text = f.read_text()
        fm, body = _parse_frontmatter(text)
        session_date = _to_date(fm.get('date') or fm.get('created'))
        if not session_date:
            continue
        title = str(fm.get('session') or fm.get('subject', ''))
        tags  = list(fm.get('tags') or [])

        # New format: ## Section headings; old format: **Bold:** fields
        sections = _parse_sections(body)
        if sections:
            tone    = sections.get('Tone', '')
            built   = sections.get('What we built', '')
            mattered = sections.get('What mattered beyond the work',
                       sections.get('What mattered', ''))
            carry   = sections.get('Something to carry forward', '')
            words   = sections.get('In their words', '')
        else:
            bold    = _parse_bold_fields(body)
            tone    = bold.get('Tone', '')
            built   = bold.get('What we built', '')
            mattered = bold.get('What mattered', '')
            carry   = bold.get('Something to carry forward', '')
            words   = bold.get('In their words', '')

        system = _system_name(fm.get('system'))
        sessions.append(Session(
            date=session_date, title=title, tone=tone,
            built=built, mattered=mattered, carry_forward=carry, tags=tags,
            words=words, system=system or from_git.get(f.name, ''),
            system_from_git=not system and f.name in from_git,
        ))
    sessions.sort(key=lambda s: s.date)   # stable: same-day entries keep file order
    return sessions


def load_handoffs(more_path: Path) -> list[Handoff]:
    handoff_dir = more_path / 'handoff'
    if not handoff_dir.exists():
        return []
    handoffs = []
    for f in sorted(handoff_dir.glob('*.md')):
        fm, _ = _parse_frontmatter(f.read_text())
        if not fm:
            continue
        handoffs.append(Handoff(
            id=str(fm.get('id', f.stem)),
            status=str(fm.get('status', 'unknown')),
            subject=str(fm.get('subject', '')),
            thread=str(fm.get('thread', '')),
            tags=list(fm.get('tags') or []),
            created=_to_date(fm.get('created')),
            updated=_to_date(fm.get('updated')),
            expires_after=fm.get('expires_after'),
            expires=fm.get('expires'),
        ))
    return handoffs


def load_constraints(more_path: Path) -> list[Constraint]:
    constraints_dir = more_path / 'constraints'
    if not constraints_dir.exists():
        return []
    constraints = []
    for f in sorted(constraints_dir.glob('*.md')):
        fm, _ = _parse_frontmatter(f.read_text())
        if not fm or fm.get('status') != 'active':
            continue
        constraints.append(Constraint(
            id=str(fm.get('id', f.stem)),
            subject=str(fm.get('subject', '')),
            scope=str(fm.get('scope', 'unknown')),
            project=fm.get('project'),
            exempt=list(fm.get('exempt') or []),
            tags=list(fm.get('tags') or []),
        ))
    return constraints


def load_experiences(more_path: Path) -> list[Experience]:
    experience_dir = more_path / 'experience'
    if not experience_dir.exists():
        return []
    experiences = []
    for f in sorted(experience_dir.glob('*.md')):
        fm, _ = _parse_frontmatter(f.read_text())
        if not fm or fm.get('status') != 'active':
            continue
        experiences.append(Experience(
            date=_to_date(fm.get('created')),
            subject=str(fm.get('subject', '')),
            tags=list(fm.get('tags') or []),
        ))
    experiences.sort(key=lambda e: e.date or date.min)
    return experiences


# ── Rendering helpers ──────────────────────────────────────────────────────────

# Handoff statuses recognized by the spec, in display order. Anything else
# (including stray values) is grouped under 'unknown' rather than dropped.
HANDOFF_STATUS_ORDER = ['active', 'partial', 'parked', 'resolved', 'superseded', 'expired', 'deprecated']

INDEX_MAX_LINES = 200
STALE_DAYS = 30


def _first_line(text: str, max_len: int = 72) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line:
            return (line[:max_len] + '…') if len(line) > max_len else line
    return ''


def _bar(n: int, max_n: int, width: int = 18) -> str:
    filled = round(n / max_n * width) if max_n else 0
    return '█' * filled + '░' * (width - filled)


def _topic_counts(sessions: list[Session], handoffs: list[Handoff],
                   constraints: list['Constraint'], experiences: list['Experience']) -> Counter:
    c: Counter = Counter()
    for s in sessions:
        c.update(s.tags)
    for h in handoffs:
        c.update(h.tags)
    for con in constraints:
        c.update(con.tags)
    for e in experiences:
        c.update(e.tags)
    # strip generic tags that don't reveal topic shape
    for noise in ('journal', 'handoff', 'active', 'confirmed', 'ai'):
        c.pop(noise, None)
    return c


def _focus_counts(focuses: list[Focus], *groups) -> tuple[Counter, Counter]:
    """How many memories belong to each focus, and the loose tags outside them all."""
    names = {f.name for f in focuses}
    inside: Counter = Counter()
    outside: Counter = Counter()
    for item in (i for g in groups for i in g):
        mine = set(item.tags) & names
        inside.update(mine)
        if not mine:
            outside.update(set(item.tags))
    return inside, outside


def _topics(focuses, sessions, handoffs, constraints, experiences) -> tuple[list, list]:
    """Rows for the topic chart, and a few recurring tags that no focus covers."""
    if not focuses:
        return _topic_counts(sessions, handoffs, constraints, experiences).most_common(18), []
    inside, outside = _focus_counts(focuses, sessions, handoffs, constraints, experiences)
    return inside.most_common(), [t for t, n in outside.most_common(8) if n > 1]


def _system_changes(sessions: list[Session]) -> dict[int, str]:
    """Where the writing system changes: {position in sessions: label}."""
    marks, last = {}, ''
    for i, s in enumerate(sessions):
        if s.system and s.system != last:
            marks[i] = s.system + (' (from git)' if s.system_from_git else '')
            last = s.system
    return marks


def _ordered_statuses(by_status: dict[str, list]) -> list[str]:
    """Known statuses first in spec order, then any unrecognized ones."""
    ordered = [s for s in HANDOFF_STATUS_ORDER if s in by_status]
    ordered += sorted(s for s in by_status if s not in HANDOFF_STATUS_ORDER)
    return ordered


def _stale_days(h: Handoff, today: date) -> Optional[int]:
    """Days since a still-open handoff was last touched, if past the threshold."""
    if h.status not in ('active', 'partial') or 'conversation' in h.tags:
        return None
    last_touch = h.updated or h.created
    if not last_touch:
        return None
    age = (today - last_touch).days
    return age if age > STALE_DAYS else None


def _memory_index_lines(more_path: Path) -> Optional[int]:
    memory_file = more_path / 'MEMORY.md'
    if not memory_file.exists():
        return None
    return len(memory_file.read_text().splitlines())


# ── Plain-text output ──────────────────────────────────────────────────────────

def _plain(sessions: list[Session], handoffs: list[Handoff],
           constraints: list[Constraint], experiences: list[Experience],
           more_path: Path, focuses: list[Focus], focus: Optional[str]) -> None:
    W = 70
    span = f"{sessions[0].date}  →  {sessions[-1].date}" if sessions else "–"
    today = date.today()

    print('━' * W)
    print("  more-map · collaboration portrait" + (f" · focus: {focus}" if focus else ""))
    print(f"  {len(sessions)} sessions · {len(handoffs)} handoffs · "
          f"{len(constraints)} constraints · {span}")
    index_lines = _memory_index_lines(more_path)
    if index_lines is not None:
        over = "  ⚠ over recommended size" if index_lines > INDEX_MAX_LINES else ""
        print(f"  MEMORY.md: {index_lines}/{INDEX_MAX_LINES} lines{over}")
    print('━' * W)

    # Timeline
    print("\n  SESSION TIMELINE\n")
    changes = _system_changes(sessions)
    for i, s in enumerate(sessions):
        if i in changes:
            print(f"  ── {changes[i]}")
        print(f"  {s.date}  {_first_line(s.tone, 55)}")
        built = _first_line(s.built, 60)
        if built:
            print(f"             ↳  {built}")

    # Constraints
    if constraints:
        print("\n  CONSTRAINTS\n")
        for c in constraints:
            scope_label = f"project: {c.project}" if c.scope == 'project' and c.project else c.scope
            subj = (c.subject[:55] + '…') if len(c.subject) > 55 else c.subject
            print(f"  [{scope_label}]  {subj}")
            if c.exempt:
                print(f"      exempt: {', '.join(c.exempt)}")

    # Handoffs
    print("\n  HANDOFFS\n")
    by_status: dict[str, list[Handoff]] = {}
    for h in handoffs:
        by_status.setdefault(h.status, []).append(h)
    for status in _ordered_statuses(by_status):
        group = by_status[status]
        print(f"  {status.upper()}  ({len(group)})")
        for h in group:
            subj = (h.subject[:60] + '…') if len(h.subject) > 60 else h.subject
            stale = _stale_days(h, today)
            marker = f"   ⚠ stale {stale}d" if stale else ""
            if 'conversation' in h.tags and h.status in ('active', 'partial'):
                marker = "   ○ open conversation"
            print(f"    ·  {h.id:<30}  {subj}{marker}")
        print()

    # Topics
    counts, loose = _topics([] if focus else focuses, sessions, handoffs, constraints, experiences)
    if counts:
        print("  TOPIC THREADS\n")
        for tag, n in counts:
            print(f"  {tag:<24}  {_bar(n, counts[0][1])}  {n}")
        if loose:
            print(f"\n  outside any focus: {', '.join(loose)}")

    # Growth
    if experiences:
        print("\n\n  GROWTH\n")
        for e in experiences:
            d = str(e.date) if e.date else '?'
            print(f"  {d}  {_first_line(e.subject, 58)}")

    # Tone strip
    print("\n\n  TONE OVER TIME\n")
    for i, s in enumerate(sessions):
        if i in changes:
            print(f"  ── {changes[i]}")
        print(f"  {s.date}  {_first_line(s.tone, 58)}")

    quoted = [s for s in sessions if s.words]
    if quoted:
        print("\n\n  IN THEIR WORDS\n")
        for s in quoted[-3:]:
            print(f"  {s.date}  {' '.join(s.words.split())}")
        if len(quoted) > 3:
            print(f"\n  {len(quoted)} in all: --quotes")

    print()
    print('━' * W)


# ── Rich output ────────────────────────────────────────────────────────────────

HANDOFF_STATUS_COLOR = {
    'active': 'green', 'partial': 'yellow', 'parked': 'cyan', 'resolved': 'dim',
    'superseded': 'dim', 'expired': 'red', 'deprecated': 'dim',
}

CONSTRAINT_SCOPE_COLOR = {'global': 'red', 'project': 'magenta'}


def _rich(sessions: list[Session], handoffs: list[Handoff],
          constraints: list[Constraint], experiences: list[Experience],
          more_path: Path, focuses: list[Focus], focus: Optional[str]) -> None:
    console = Console()
    span = f"{sessions[0].date}  →  {sessions[-1].date}" if sessions else "–"
    today = date.today()

    console.rule(style="dim")
    console.print(f"[bold]  more-map[/bold] [dim]· collaboration portrait[/dim]"
                  + (f" [cyan]· focus: {escape(focus)}[/cyan]" if focus else ""))
    console.print(f"  [dim]{len(sessions)} sessions · {len(handoffs)} handoffs · "
                   f"{len(constraints)} constraints · {span}[/dim]")
    index_lines = _memory_index_lines(more_path)
    if index_lines is not None:
        over = "  [red]⚠ over recommended size[/red]" if index_lines > INDEX_MAX_LINES else ""
        console.print(f"  [dim]MEMORY.md: {index_lines}/{INDEX_MAX_LINES} lines[/dim]{over}")
    console.rule(style="dim")

    # Timeline
    console.print()
    console.print("  [bold]SESSION TIMELINE[/bold]\n")
    t = Table(box=None, padding=(0, 2), show_header=False)
    t.add_column(style="dim cyan", no_wrap=True, width=12)
    t.add_column(no_wrap=False)
    changes = _system_changes(sessions)
    for i, s in enumerate(sessions):
        if i in changes:
            t.add_row('', f"[magenta]── {escape(changes[i])}[/magenta]")
        tone  = escape(_first_line(s.tone, 62))
        built = escape(_first_line(s.built, 62))
        cell  = tone + (f"\n[dim]  ↳  {built}[/dim]" if built else "")
        t.add_row(str(s.date), cell)
    console.print(t)

    # Constraints
    if constraints:
        console.print()
        console.print("  [bold]CONSTRAINTS[/bold]")
        for c in constraints:
            color = CONSTRAINT_SCOPE_COLOR.get(c.scope, 'white')
            scope_label = f"project: {c.project}" if c.scope == 'project' and c.project else c.scope
            subj = (c.subject[:58] + '…') if len(c.subject) > 58 else c.subject
            console.print(f"    · [{color}]{escape(scope_label)}[/{color}]  {escape(subj)}")
            if c.exempt:
                console.print(f"        [dim]exempt: {', '.join(c.exempt)}[/dim]")

    # Handoffs
    console.print()
    console.print("  [bold]HANDOFFS[/bold]")
    by_status: dict[str, list[Handoff]] = {}
    for h in handoffs:
        by_status.setdefault(h.status, []).append(h)
    for status in _ordered_statuses(by_status):
        group = by_status[status]
        color = HANDOFF_STATUS_COLOR.get(status, 'white')
        console.print(f"\n  [{color}]{status.upper()}[/{color}]  ({len(group)})")
        for h in group:
            subj = (h.subject[:62] + '…') if len(h.subject) > 62 else h.subject
            stale = _stale_days(h, today)
            marker = f"  [yellow]⚠ stale {stale}d[/yellow]" if stale else ""
            if 'conversation' in h.tags and h.status in ('active', 'partial'):
                marker = "  [cyan]○ open conversation[/cyan]"
            console.print(f"    · [bold]{escape(h.id)}[/bold]  [dim]{escape(subj)}[/dim]{marker}")

    # Topics
    counts, loose = _topics([] if focus else focuses, sessions, handoffs, constraints, experiences)
    if counts:
        console.print()
        console.print("\n  [bold]TOPIC THREADS[/bold]\n")
        t = Table(box=None, padding=(0, 1), show_header=False)
        t.add_column(style="bold", width=26)
        t.add_column(width=20)
        t.add_column(justify="right", style="dim")
        for tag, n in counts:
            t.add_row(escape(tag), _bar(n, counts[0][1]), str(n))
        console.print(t)
        if loose:
            console.print(f"\n  [dim]outside any focus: {escape(', '.join(loose))}[/dim]")

    # Growth
    if experiences:
        console.print()
        console.print("\n  [bold]GROWTH[/bold]\n")
        t = Table(box=None, padding=(0, 2), show_header=False)
        t.add_column(style="dim cyan", no_wrap=True, width=12)
        t.add_column()
        for e in experiences:
            d = str(e.date) if e.date else '?'
            t.add_row(d, escape(_first_line(e.subject, 60)))
        console.print(t)

    # Tone strip
    console.print()
    console.print("  [bold]TONE OVER TIME[/bold]\n")
    t = Table(box=None, padding=(0, 2), show_header=False)
    t.add_column(style="dim cyan", no_wrap=True, width=12)
    t.add_column()
    for i, s in enumerate(sessions):
        if i in changes:
            t.add_row('', f"[magenta]── {escape(changes[i])}[/magenta]")
        t.add_row(str(s.date), escape(_first_line(s.tone, 60)))
    console.print(t)

    quoted = [s for s in sessions if s.words]
    if quoted:
        console.print()
        console.print("  [bold]IN THEIR WORDS[/bold]\n")
        t = Table(box=None, padding=(0, 2), show_header=False)
        t.add_column(style="dim cyan", no_wrap=True, width=12)
        t.add_column()
        for s in quoted[-3:]:
            t.add_row(str(s.date), f"[italic]{escape(' '.join(s.words.split()))}[/italic]")
        console.print(t)
        if len(quoted) > 3:
            console.print(f"\n  [dim]{len(quoted)} in all: --quotes[/dim]")

    console.print()
    console.rule(style="dim")


# ── The quotes page ────────────────────────────────────────────────────────────

def _quotes(sessions: list[Session]) -> None:
    """Every "In their words", oldest first, whole and unstyled, for keeping."""
    quoted = [s for s in sessions if s.words]
    if not quoted:
        print('No quotes yet. They come from the "In their words" section of journal entries.')
        return
    print("  IN THEIR WORDS")
    for s in quoted:
        print(f"\n  {s.date}")
        for line in s.words.splitlines():
            print(f"    {line}".rstrip())


# ── Entry point ────────────────────────────────────────────────────────────────

_DEFAULT_MORE = os.environ.get('MORE_PATH', str(Path.home() / 'more'))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="more-map — portrait of a human-AI collaboration")
    parser.add_argument(
        '--more',
        default=_DEFAULT_MORE,
        metavar='PATH',
        help="Path to More Protocol directory "
             "(default: $MORE_PATH or ~/more)",
    )
    parser.add_argument(
        '--focus', metavar='NAME',
        help="Show one focus: a name or matching word from the index's focus "
             "table, or any tag if there is no table",
    )
    parser.add_argument(
        '--quotes', action='store_true',
        help='Print only the "In their words" quotes',
    )
    parser.add_argument(
        '--no-color', action='store_true',
        help="Plain text output — no rich formatting",
    )
    args = parser.parse_args()

    more_path = Path(args.more).expanduser().resolve()
    if not more_path.exists():
        print(f"Error: directory not found: {more_path}", file=sys.stderr)
        print(f"  Set MORE_PATH or pass --more /path/to/more", file=sys.stderr)
        sys.exit(1)

    sessions = load_sessions(more_path)
    handoffs = load_handoffs(more_path)
    constraints = load_constraints(more_path)
    experiences = load_experiences(more_path)

    focuses = load_focuses(more_path)

    focus = None
    if args.focus:
        focus = find_focus(args.focus, focuses)
        if focus is None and focuses:
            print(f"Error: no focus matches '{args.focus}'.", file=sys.stderr)
            print(f"  Try one of: {', '.join(f.name for f in focuses)}", file=sys.stderr)
            sys.exit(1)
        focus = focus or args.focus
        # Constraints stay: a focus never hides a binding rule.
        sessions    = [s for s in sessions if focus in s.tags]
        handoffs    = [h for h in handoffs if focus in h.tags]
        experiences = [e for e in experiences if focus in e.tags]

    if args.quotes:
        _quotes(sessions)
    elif HAS_RICH and not args.no_color:
        _rich(sessions, handoffs, constraints, experiences, more_path, focuses, focus)
    else:
        _plain(sessions, handoffs, constraints, experiences, more_path, focuses, focus)


if __name__ == '__main__':
    main()
