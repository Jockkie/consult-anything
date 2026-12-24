"""Tests for the scripts that ship with this skill. Run: python -m unittest discover -s tests -v"""
import csv
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL = "consult-anything"


def path(*parts):
    return os.path.join(ROOT, "skills", SKILL, *parts)


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, file)
    mod = importlib.util.module_from_spec(spec)
    sys.argv = [file]
    spec.loader.exec_module(mod)
    return mod


def run(*args, stdin=None):
    return subprocess.run([sys.executable, *args], capture_output=True, text=True, input=stdin)


class Bottleneck(unittest.TestCase):
    def setUp(self):
        self.mod = load("bottleneck", path("scripts", "bottleneck.py"))
        self.d = json.load(open(path("templates", "dossier.json")))

    def test_example_picks_quote(self):
        _, top, _, by_gap = self.mod.analyse(self.d, 8)
        self.assertEqual(top[0], "Quote")
        self.assertTrue(by_gap)

    def test_invented_downstream_number_cannot_flip_result(self):
        self.d["steps"][3]["throughput_per_week"] = {"value": 6, "label": "inferred"}
        self.d["steps"][3]["queue"] = {"value": 15, "label": "inferred"}
        _, top, used, _ = self.mod.analyse(self.d, 8)
        self.assertEqual(top[0], "Quote")
        self.assertIn("Invoicing.capacity", used)

    def test_empty_capacity_does_not_hide_throughput(self):
        f = lambda v: {"value": v, "label": "seen"}
        d = {"steps": [{"name": "Leads", "throughput_per_week": f(40), "queue": f(0)},
                       {"name": "Quote", "throughput_per_week": f(9), "capacity_per_week": {"value": None, "label": "unknown"}, "queue": f(25)},
                       {"name": "Install", "throughput_per_week": f(12), "queue": f(6)}]}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(d, fh)
        self.assertIn("Prime candidate: Quote", run(path("scripts", "bottleneck.py"), fh.name).stdout)

    def test_unknown_capacity_is_not_ranked(self):
        self.d["steps"][1]["throughput_per_week"] = {"label": "unknown"}
        rows, top, _, _ = self.mod.analyse(self.d, 8)
        self.assertNotIn("Quote", top)

class Anonymize(unittest.TestCase):
    def test_dates_kept_phones_masked(self):
        script = path("scripts", "anonymize.py")
        with tempfile.TemporaryDirectory() as t:
            src, out = os.path.join(t, "in.csv"), os.path.join(t, "out.csv")
            with open(src, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["klant", "datum", "notitie", "bedrag"])
                w.writerow(["Jan Jansen", "2025-01-10", "bel 06-12345678", "1200.50"])
                w.writerow(["Piet", "10-01-2025 14:30", "+31 10 123 4567 of jan@x.nl", "80"])
            r = run(script, src, out)
            self.assertEqual(r.returncode, 0, r.stderr)
            text = open(out).read()
            self.assertIn("2025-01-10", text)
            self.assertIn("10-01-2025 14:30", text)
            self.assertNotIn("06-12345678", text)
            self.assertNotIn("jan@x.nl", text)
            self.assertNotIn("Jan Jansen", text)

class CheckDossier(unittest.TestCase):
    script = path("scripts", "check_dossier.py")

    def test_template_passes(self):
        r = run(self.script, path("templates", "dossier.json"), "--gate", "deliver")
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_seen_without_quote_fails(self):
        d = {"schema": "consult-anything/dossier/v1", "goal": {"metric": "x", "label": "seen"}, "steps": [{"name": "A"}]}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(d, f)
        r = run(self.script, f.name)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no quote", r.stdout)

    def test_gate2_needs_confirmation(self):
        d = json.load(open(path("templates", "dossier.json")))
        d["bottleneck"]["confirmed_by_user"] = False
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(d, f)
        r = run(self.script, f.name, "--gate", "2")
        self.assertEqual(r.returncode, 1)

class AnonymizeDutchExport(unittest.TestCase):
    def test_compound_headers_and_excel_encoding(self):
        head = "Ordernr;Contactpersoon;E-mailadres;Telefoonnummer;Geboortedatum;Huisnummer;Woonplaats;Rekeningnummer;Burgerservicenummer;customerName;Opmerking;Productnaam;Bedrag"
        row = "1001;Ren\u00e9 Jansen;r@x.nl;0612345678;12-03-1980;14;Rotterdam;NL91ABNA0417164300;123456782;Piet Bos;iban NL91 ABNA 0417 1643 00;Caf\u00e9stoel;250"
        with tempfile.TemporaryDirectory() as t:
            src, out = os.path.join(t, "in.csv"), os.path.join(t, "out.csv")
            with open(src, "w", newline="", encoding="cp1252") as f:
                f.write(head + "\r\n" + row + "\r\n")
            r = run(path("scripts", "anonymize.py"), src, out)
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(out, encoding="utf-8") as f:
                text = f.read()
            for gone in ("Jansen", "Piet Bos", "1980", "Rotterdam", "0417", "123456782", "r@x.nl"):
                self.assertNotIn(gone, text)
            for kept in ("1001", "Productnaam", "Caf\u00e9stoel", "250"):
                self.assertIn(kept, text)


class Hook(unittest.TestCase):
    hook = os.path.join(ROOT, "hooks", "check_reply.py")

    def reply(self, text, tool=None, skill=SKILL, active=False):
        entries = [{"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": SKILL}}]}},
                   {"type": "user", "message": {"content": "hello"}}]
        if tool:
            entries.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": tool, "input": {}}]}})
        entries.append({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            f.write("\n".join(json.dumps(e) for e in entries))
        r = run(self.hook, skill, stdin=json.dumps({"transcript_path": f.name, "stop_hook_active": active}))
        return r.stdout.strip()

    def test_mention_is_not_use(self):
        two = "Which framework do you use? Is the test suite green?"
        for first in ({"type": "system", "cwd": "/Users/x/" + SKILL}, {"type": "user", "message": {"content": "look at the folder " + SKILL}},
                      {"type": "attachment", "attachment": {"content": SKILL + ": a skill you can use"}}):
            entries = [first, {"type": "user", "message": {"content": "fix my bug"}},
                       {"type": "assistant", "message": {"content": [{"type": "text", "text": two}]}}]
            with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
                f.write("\n".join(json.dumps(e) for e in entries))
            r = run(self.hook, SKILL, stdin=json.dumps({"transcript_path": f.name}))
            self.assertEqual(r.stdout.strip(), "")

    def test_one_question_passes(self):
        self.assertEqual(self.reply("What type of practice is it?"), "")

    def test_two_questions_block(self):
        self.assertIn("block", self.reply("How many per week? And who makes them?"))

    def test_compound_question_blocks(self):
        self.assertIn("block", self.reply("How many per week, and who makes them?"))

    def test_gap_list_counts_as_one(self):
        self.assertEqual(self.reply("Three quick gaps:\n1. Which channel?\n2. Which date?\n3. Price?"), "")

    def test_quoted_question_ignored(self):
        self.assertEqual(self.reply('She asked "is this right?". What does your week look like?'), "")

    def test_to_whom_compound_blocks(self):
        self.assertIn("block", self.reply("What do you sell, and to whom?"))

    def test_translation_line_ignored(self):
        self.assertEqual(self.reply("Wil je erbij zijn?\nIn English: Want to join?"), "")

    def test_note_to_self_blocks(self):
        self.assertIn("block", self.reply("Note to self: run the script. How many?"))

    def test_false_save_claim_blocks(self):
        self.assertIn("block", self.reply("I added this to business-context.md."))
        self.assertEqual(self.reply("I added this to business-context.md.", tool="Write"), "")

    def test_inactive_skill_and_loop_guard(self):
        self.assertEqual(self.reply("A? B?", skill="some-other-skill"), "")
        self.assertEqual(self.reply("A? B?", active=True), "")


if __name__ == "__main__":
    unittest.main()
