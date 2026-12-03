"""SKILL.md must follow the open Agent Skills spec (agentskills.io/specification) and stay vendor-neutral."""
import os
import re
import unittest

SKILL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ALLOWED_KEYS = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
VENDOR_TOOLS = re.compile(r"AskUserQuestion|SendUserFile|run_in_background|Task tool|\bMonitor\b|subagent_type")


def frontmatter(text: str) -> tuple[dict, str]:
    """Top-level keys of the YAML frontmatter (scalar values, or a dict for an indented block)."""
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    assert m, "SKILL.md must start with --- frontmatter ---"
    data, current = {}, None
    for line in m.group(1).splitlines():
        if not line.strip():
            continue
        if line.startswith((" ", "\t")):
            assert current and isinstance(data[current], dict), f"unexpected indent: {line}"
            k, _, v = line.strip().partition(":")
            data[current][k.strip()] = v.strip().strip('"')
        else:
            k, sep, v = line.partition(":")
            assert sep, f"not a key: {line}"
            current = k.strip()
            assert current not in data, f"duplicate key {current}"
            data[current] = v.strip() if v.strip() else {}
    return data, text[m.end():]


class SpecTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(SKILL, "SKILL.md"), encoding="utf-8") as fh:
            self.text = fh.read().replace("\r\n", "\n")  # CRLF checkouts
        self.meta, self.body = frontmatter(self.text)

    def test_keys(self):
        self.assertTrue({"name", "description"} <= self.meta.keys())
        self.assertEqual(set(self.meta) - ALLOWED_KEYS, set())

    def test_name(self):
        name = self.meta["name"]
        self.assertEqual(name, os.path.basename(SKILL))
        self.assertRegex(name, r"^[a-z0-9]+(-[a-z0-9]+)*$")  # no leading/trailing/double hyphens
        self.assertLessEqual(len(name), 64)

    def test_description_and_optional_fields(self):
        self.assertTrue(0 < len(self.meta["description"]) <= 1024)
        if "compatibility" in self.meta:
            self.assertTrue(0 < len(self.meta["compatibility"]) <= 500)
        if "metadata" in self.meta:
            self.assertIsInstance(self.meta["metadata"], dict)
        if "license" in self.meta:
            with open(os.path.join(SKILL, "..", "..", "LICENSE"), encoding="utf-8") as fh:
                self.assertIn(self.meta["license"], fh.readline())

    def test_body_size(self):
        self.assertLess(len(self.text.splitlines()), 500)

    def test_vendor_neutral(self):
        files = ["SKILL.md"] + [os.path.join("references", f) for f in os.listdir(os.path.join(SKILL, "references"))
                                if f.endswith(".md")]
        for rel in files:
            with open(os.path.join(SKILL, rel), encoding="utf-8") as fh:
                text = fh.read()
            self.assertIsNone(VENDOR_TOOLS.search(text), rel)
            self.assertNotRegex(text, r"(?i)\bclaude\b|anthropic", rel)

    def test_readme_mentions_claude_only_in_install_and_privacy(self):
        with open(os.path.join(SKILL, "README.md"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIsNone(VENDOR_TOOLS.search(text))
        intro = text.split("## Install", 1)[0]
        self.assertNotRegex(intro, r"(?i)\bclaude\b")


if __name__ == "__main__":
    unittest.main()
