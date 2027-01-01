from __future__ import annotations

import contextlib
import io
import json
import os
from unittest import mock

import test_access
import test_access_rollout as rollout
from realminute import access, context, job, search_scope

A, B, C = rollout.ids("seojin", "minho", "yuna")
SHOWN = {"OwnTagged", "OwnShortName", "OwnLearned", "CompanyWide"}
HIDDEN = {"OtherTagged", "OtherShortName", "OtherLearned", "Unsourced", "OtherAlias"}


def _entry(canonical, **fields):
    return context.GlossaryEntry(canonical=canonical, kind="용어", misheard=[f"x{canonical}"],
                                 status="confirmed", **fields)


class GlossaryScopeTest(rollout.RolloutCase):
    def setUp(self):
        super().setUp()
        access.change_projects(self.root(), lambda data: data["projects"].update(
            p1={"members": [A, B], "label": "2026 Alpha Water Project"},
            p2={"members": [A, C], "label": "2026 Beta Water Project"}))
        self.gloss = self.root().parent / "gloss"
        patch = mock.patch.dict(os.environ, {"MINUTES_GLOSSARY_DIR": str(self.gloss),
                                             "MINUTES_VOCAB_PROVIDER": "glossary"})
        patch.start()
        self.addCleanup(patch.stop)
        own = self.prepare("seojin", project="Alpha", project_source="fixed", project_id="p1")
        other = self.prepare("seojin", project="Beta", project_source="fixed", project_id="p2")
        store = context.GlossaryStore(self.gloss)
        store.upsert([_entry("CompanyWide"), _entry("OwnTagged", projects=["p1", "p2"]),
                      _entry("OwnShortName", projects=["Alpha"]), _entry("OtherTagged", projects=["p2"]),
                      _entry("OtherShortName", projects=["Water"])], "user")
        store.record([_entry("OwnLearned", evidence={"session": own}),
                      _entry("OtherLearned", evidence={"session": other}),
                      _entry("Unsourced"),
                      context.GlossaryEntry(canonical="CompanyWide", kind="용어", aliases=["OtherAlias"],
                                            status="confirmed", evidence={"session": other})])
        self.own = own
        self.current = self.prepare("seojin", project="Alpha", project_source="fixed", project_id="p1")

    def scope_file(self, account):
        search_scope.prepare(self.root() / self.current, {"id": account, "groups": []})
        return str(self.root() / self.current / search_scope.SCOPE_FILE)

    def cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(0, context.main(list(args)))
        return out.getvalue()

    def lookups(self, *option):
        transcript = self.root().parent / "transcript.txt"
        transcript.write_text(" ".join(f"x{name}" for name in SHOWN | HIDDEN), encoding="utf-8")
        return {sub: self.cli(*option, "glossary", *args) for sub, args in {
            "hints": ("hints", "p2", "--top", "200"), "terms": ("terms", "p2", "--top", "200"),
            "list": ("list",), "bridge": ("bridge", str(transcript))}.items()}

    def test_a_requester_gets_no_word_of_another_project(self):
        for sub, out in self.lookups("--scope", self.scope_file(B)).items():
            self.assertEqual(set(), {word for word in HIDDEN if word in out}, sub)
            self.assertNotIn('"p2"]', out, sub)

    def test_a_requester_keeps_the_words_of_their_own_project(self):
        for sub, out in self.lookups("--scope", self.scope_file(B)).items():
            if sub != "bridge":
                self.assertEqual(SHOWN, {word for word in SHOWN if word in out}, sub)

    def test_the_writing_instructions_carry_no_word_of_another_project(self):
        self.scope_file(B)
        folder = self.root() / self.current
        meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
        prompt = job.build_prompt_text(job.profile_for_audience(job.DEFAULT_AUDIENCE), meta, 1, session_dir=folder)
        self.assertIn("OwnLearned", prompt)
        self.assertEqual(set(), {word for word in HIDDEN if word in prompt})

    def test_a_purged_meetings_words_stay_with_those_who_could_see_it(self):
        self.assertTrue(self.backend.session_manager.delete_session(self.own)["ok"])
        for meta in (self.root() / "_trash").glob("*/metadata.json"):
            data = json.loads(meta.read_text(encoding="utf-8"))
            meta.write_text(json.dumps({**data, "purge_after": "2020-01-01T00:00:00"}), encoding="utf-8")
        self.assertEqual(1, len(self.backend.sweep_expired_trash()))
        for account, shown in ((B, True), (C, False)):
            out = self.cli("--scope", self.scope_file(account), "glossary", "hints", "p1", "--top", "200")
            self.assertEqual(shown, "OwnLearned" in out, account)

    def test_a_project_only_the_registry_lists_takes_its_name_back(self):
        refs = [context.ProjectRef(id="p9", label="Alpha Water")]
        context.GlossaryStore(self.gloss).upsert([_entry("RegistryOnly", projects=["Alpha Water"])], "user")
        with mock.patch.object(context, "resolve_project_registry", lambda *a, **k: mock.Mock(**{"list.return_value": refs})):
            option = self.scope_file(B)
        self.assertNotIn("RegistryOnly", self.cli("--scope", option, "glossary", "hints", "p1", "--top", "200"))

    def test_without_access_control_every_word_is_looked_up(self):
        with mock.patch.object(access, "enabled", lambda: False):
            out = self.cli("glossary", "hints", "p2", "--top", "200")
        self.assertIn("OtherLearned", out)
