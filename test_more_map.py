#!/usr/bin/env python3
"""Tests for more-map, on a small synthetic store."""
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

TOOL = Path(__file__).with_name("more_map.py")
OLD = (date.today() - timedelta(days=90)).isoformat()

INDEX = """# Memory Index
## Focus
| Focus | Also matches | Start with |
|---|---|---|
| garden | plants, Greenhouse | [g](handoff/g.md) |
| kitchen | recipes | [k](handoff/k.md) |

## Handoffs
| [g](handoff/g.md) | x |
"""


def journal(day, tone, tags, extra="", words=""):
    quote = f"\n## In their words\n{words}\n" if words else ""
    return (f'---\ntype: journal\ncreated: {day}\nsubject: "x"\ntags: [{tags}]\n{extra}---\n\n'
            f"## Tone\n{tone}\n\n## What we built\nthings\n{quote}")


def handoff(name, tags):
    return (f"---\nid: {name}\ntype: handoff\nstatus: active\ncreated: {OLD}\nsubject: about {name}\n"
            f"tags: [{tags}]\n---\n")


FILES = {
    "MEMORY.md": INDEX,
    "journal/2026-01-01.md": journal("2026-01-01", "Careful [and red] start", "garden"),
    "journal/2026-01-02.md": journal("2026-01-02", "Hungry", "kitchen", "system: model-a\n", '"Salt it twice."'),
    "journal/2026-01-03.md": journal("2026-01-03", "Muddy", "garden, spade", "system: model-a\n"),
    "journal/2026-01-04.md": journal("2026-01-04", "Sunny", "garden, spade", "system: Model B\n", '"It grew!\nLook."'),
    "journal/2026-01-05.md": journal("2026-01-05", "Loose", "chess"),
    "journal/2026-01-06.md": journal("2026-01-06", "Looser", "chess"),
    "handoff/g.md": handoff("g-one", "garden"),
    "handoff/k.md": handoff("k-one", "kitchen"),
    "handoff/talk.md": handoff("talk", "conversation"),
    "constraints/c.md": '---\nid: c\ntype: constraint\nstatus: active\nsubject: never burn it\nscope: global\n---\n',
}


class Map(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for rel, text in FILES.items():
            (self.root / rel).parent.mkdir(exist_ok=True)
            (self.root / rel).write_text(text)

    def tearDown(self):
        self.tmp.cleanup()

    def run_map(self, *flags, code=0):
        r = subprocess.run([sys.executable, str(TOOL), "--more", str(self.root), *flags], capture_output=True, text=True)
        self.assertEqual(r.returncode, code, r.stderr)
        return r.stdout if code == 0 else r.stderr

    def both(self, *flags):
        return [self.run_map(*flags), self.run_map("--no-color", *flags)]

    def test_topics_by_focus(self):
        for out in self.both():
            topics = out.split("TOPIC THREADS")[1].split("TONE")[0]
            self.assertRegex(topics, r"garden\s+█+░*\s+4")
            self.assertRegex(topics, r"kitchen\s+█+░*\s+2")
            self.assertIn("outside any focus: chess", topics)
            self.assertNotIn("spade", topics)

    def test_topics_without_a_table(self):
        (self.root / "MEMORY.md").write_text("# Memory Index\n")
        for out in self.both():
            self.assertRegex(out, r"spade\s+█+░*\s+2")

    def test_focus_filters_all_but_constraints(self):
        for word in ("garden", "GREENHOUSE", "plants"):
            for out in self.both("--focus", word):
                self.assertIn("focus: garden", out)
                self.assertIn("Muddy", out)
                self.assertIn("g-one", out)
                self.assertIn("never burn it", out)
                for other in ("Hungry", "k-one", "Loose"):
                    self.assertNotIn(other, out)

    def test_unknown_focus(self):
        self.assertIn("garden, kitchen", self.run_map("--focus", "sailing", code=1))

    def test_focus_is_a_tag_without_a_table(self):
        (self.root / "MEMORY.md").write_text("# Memory Index\n")
        self.assertIn("Loose", self.run_map("--focus", "chess"))

    def test_system_changes_marked_once(self):
        for out in self.both():
            line = out.split("SESSION TIMELINE")[1].split("CONSTRAINTS")[0]
            self.assertEqual(line.count("── model-a"), 1)
            self.assertEqual(line.count("── model-b"), 1)
            self.assertLess(line.index("Careful"), line.index("── model-a"))
            self.assertLess(line.index("Muddy"), line.index("── model-b"))
            self.assertNotIn("from git", out)

    def test_system_from_git_only_fills_gaps(self):
        git = ["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "add", "journal/2026-01-01.md", "journal/2026-01-02.md"], check=True)
        subprocess.run([*git, "commit", "-qm", "x\n\nCo-Authored-By: Claude Old 1.2 <a@example.com>"], check=True)
        subprocess.run([*git, "add", "journal"], check=True)
        subprocess.run([*git, "commit", "-qm", "x\n\nCo-Authored-By: Pat Person <p@example.com>"], check=True)
        out = self.run_map("--no-color")
        self.assertIn("── claude-old-1-2 (from git)", out)
        self.assertLess(out.index("── claude-old-1-2"), out.index("── model-a\n"))
        self.assertLess(out.index("── model-a\n"), out.index("Hungry"))   # the entry's own field wins
        self.assertNotIn("pat", out.lower())

    def test_conversation_is_never_stale(self):
        for out in self.both():
            line = next(l for l in out.splitlines() if "talk" in l)
            self.assertIn("open conversation", out)
            self.assertNotIn("stale", line)
            self.assertIn("stale", out)

    def test_second_entry_of_a_day_comes_second(self):
        (self.root / "journal/2026-01-06-2.md").write_text(journal("2026-01-06", "Evening", "chess"))
        for out in self.both():
            self.assertLess(out.index("Looser"), out.index("Evening"))

    def test_quotes(self):
        out = self.run_map("--quotes")
        self.assertLess(out.index("Salt it twice."), out.index("It grew!"))
        self.assertIn('    Look."', out)
        self.assertNotIn("TIMELINE", out)
        self.assertNotIn("Salt", self.run_map("--quotes", "--focus", "garden"))
        for text in self.both():
            self.assertIn("Salt it twice.", text)

    def test_no_quotes(self):
        for p in (self.root / "journal").glob("*.md"):
            p.write_text(p.read_text().split("\n## In their words")[0])
        self.assertIn("No quotes yet", self.run_map("--quotes"))

    def test_brackets_in_text_survive(self):
        for out in self.both():
            self.assertEqual(out.count("Careful [and red] start"), 2)   # timeline and tone strip


if __name__ == "__main__":
    unittest.main()
