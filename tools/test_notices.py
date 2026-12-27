"""Tests for tools/notices.py and tools/check_notices_open.py. Run:
python -m unittest discover -s tools -p "test_*.py"
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_notices_open as co  # noqa: E402
import notices as nt  # noqa: E402


def make_site(root: Path, pkgs: dict[str, tuple[str, str]]) -> Path:
    """Fake site-packages. pkgs maps name to (version, licence text)."""
    site = Path(root)
    site.mkdir(parents=True, exist_ok=True)
    for name, (ver, text) in pkgs.items():
        di = site / f"{name}-{ver}.dist-info"
        (di / "licenses").mkdir(parents=True)
        (di / "METADATA").write_text(
            f"Metadata-Version: 2.4\nName: {name}\nVersion: {ver}\nLicense-Expression: MIT\n",
            encoding="utf-8")
        (di / "licenses" / "LICENSE").write_text(text, encoding="utf-8")
        (di / "RECORD").write_text(
            f"{di.name}/METADATA,,\n{di.name}/licenses/LICENSE,,\n", encoding="utf-8")
    return site


class Fake(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for c in ("agent", "tool"):
            (self.root / c).mkdir()
        self.addCleanup(self.tmp.cleanup)
        self.notices = self.root / "N.md"

    def envs(self, agent, tool=None):
        tool = agent if tool is None else tool
        return {"agent": nt.installed(make_site(self.root / "sa", agent)),
                "tool": nt.installed(make_site(self.root / "st", tool))}

    def pin(self, comp, *rows):
        (self.root / comp / "constraints.txt").write_text(
            "".join(f"{n}=={v}\n" for n, v in rows), encoding="utf-8")

    def run_check(self, envs, sboms=None):
        return nt.check(envs, sboms or {}, self.notices, self.root)


class Render(Fake):
    def test_every_package_gets_its_text_and_image(self):
        envs = self.envs({"alpha": ("1.0", "Copyright A\nMIT text")}, {"beta": ("2.0", "Copyright B")})
        out = nt.render(envs)
        self.assertIn("| alpha | 1.0 | MIT |  | agent |", out)
        self.assertIn("| beta | 2.0 | MIT |  | tool |", out)
        self.assertIn("Copyright A\nMIT text", out)
        self.assertIn("Copyright B", out)

    def test_identical_text_is_named_once(self):
        envs = self.envs({"alpha": ("1.0", "same"), "beta": ("1.0", "same")})
        out = nt.render(envs)
        self.assertEqual(out.count("\nsame\n"), 1)
        self.assertIn("same text as `licenses/LICENSE` of alpha 1.0", out)

    def test_text_with_backticks_gets_longer_fence(self):
        out = nt.render(self.envs({"alpha": ("1.0", "has ``` inside")}))
        self.assertIn("````text\nhas ``` inside\n````", out)


class Check(Fake):
    def setUp(self):
        super().setUp()
        self.pkgs = {"alpha": ("1.0", "A")}
        self.pin("agent", ("alpha", "1.0"))
        self.pin("tool", ("alpha", "1.0"))

    def test_matching_notices_pass(self):
        envs = self.envs(self.pkgs)
        self.notices.write_text(nt.render(envs), encoding="utf-8")
        self.assertEqual(self.run_check(envs), [])

    def test_stale_notices_fail(self):
        envs = self.envs(self.pkgs)
        self.notices.write_text(nt.render(envs) + "edited\n", encoding="utf-8")
        self.assertTrue(any("out of date" in p for p in self.run_check(envs)))

    def test_missing_notices_fail(self):
        self.assertTrue(any("missing" in p for p in self.run_check(self.envs(self.pkgs))))

    def test_unpinned_package_fails(self):
        envs = self.envs({"alpha": ("1.0", "A"), "extra": ("3.0", "E")}, self.pkgs)
        out = self.run_check(envs)
        self.assertTrue(any("not in constraints.txt: extra 3.0" in p for p in out), out)

    def test_pinned_but_missing_fails(self):
        self.pin("agent", ("alpha", "1.0"), ("ghost", "9"))
        out = self.run_check(self.envs(self.pkgs))
        self.assertTrue(any("not installed: ghost 9" in p for p in out), out)

    def test_version_drift_fails(self):
        out = self.run_check(self.envs({"alpha": ("1.1", "A")}, self.pkgs))
        self.assertTrue(any("alpha" in p for p in out), out)

    def test_sbom_must_match_environment(self):
        envs = self.envs(self.pkgs)
        self.notices.write_text(nt.render(envs), encoding="utf-8")
        good = self.root / "good.json"
        good.write_text('{"components": [{"name": "alpha", "version": "1.0"}]}', encoding="utf-8")
        bad = self.root / "bad.json"
        bad.write_text('{"components": [{"name": "alpha", "version": "1.0"}, '
                       '{"name": "x", "version": "1"}]}', encoding="utf-8")
        self.assertEqual(self.run_check(envs, {"agent": good, "tool": good}), [])
        self.assertTrue(self.run_check(envs, {"agent": bad}))

    def test_new_cryptography_version_needs_a_look(self):
        pkgs = {"cryptography": ("99.0", "C")}
        self.pin("agent", ("cryptography", "99.0"))
        self.pin("tool", ("cryptography", "99.0"))
        out = self.run_check(self.envs(pkgs))
        self.assertTrue(any("statically links" in p for p in out), out)

    def test_constraints_must_be_exact_pins(self):
        (self.root / "agent" / "constraints.txt").write_text("alpha>=1\n", encoding="utf-8")
        with self.assertRaises(SystemExit):
            self.run_check(self.envs(self.pkgs))


class CommandLine(unittest.TestCase):
    def test_needs_exactly_one_mode(self):
        with self.assertRaises(SystemExit) as cm:
            nt.main(["--env", "agent=x", "--env", "tool=y"])
        self.assertEqual(cm.exception.code, 2)

    def test_needs_both_components(self):
        with self.assertRaises(SystemExit) as cm:
            nt.main(["--check", "--env", "agent=x"])
        self.assertEqual(cm.exception.code, 2)


class OpenItems(unittest.TestCase):
    def test_open_line_found(self):
        text = "fine\n* OPEN: numpy libquadmath: GCC version\n"
        self.assertEqual(co.open_items(text), [(2, "* OPEN: numpy libquadmath: GCC version")])

    def test_clean_text(self):
        self.assertEqual(co.open_items("all proven\nopened door\n"), [])

    def test_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.md"
            bad.write_text("OPEN: x: y\n", encoding="utf-8")
            good = Path(tmp) / "good.md"
            good.write_text("nothing open\n", encoding="utf-8")
            self.assertEqual(co.main([str(bad)]), 1)
            self.assertEqual(co.main([str(good)]), 0)


if __name__ == "__main__":
    unittest.main()
