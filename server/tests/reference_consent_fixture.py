from dataclasses import replace

try:
    from pytest import fixture
except ModuleNotFoundError:
    def fixture(**_options):
        return lambda function: function


@fixture(autouse=True)
def reference_consent_given(monkeypatch):
    from realminute import authoring_choices, reference_consent
    from realminute.recording import RecordingServer, pipeline

    places = {"claude", "codex", "opencode"}
    proof = reference_consent.make_proof(reference_consent.LOCAL_ACCOUNT_ID, places, "once")
    decide, gate = RecordingServer._effective_reference_choice, RecordingServer._consent_gate

    def decided(self, choice, *, allow_excerpts, reference_proof, **kw):
        if allow_excerpts is None and reference_proof is None:
            reference_proof = proof
        return decide(self, choice, allow_excerpts=allow_excerpts, reference_proof=reference_proof, **kw)

    monkeypatch.setattr(RecordingServer, "_effective_reference_choice", decided)
    monkeypatch.setattr(RecordingServer, "_consent_gate",
                        lambda self, session, choice, given, sent: gate(self, session, choice, given or proof, sent))
    monkeypatch.setattr(reference_consent, "_preferences", lambda store, account: dict.fromkeys(places, "always"))

    def confirmed(root, stored):
        choice = authoring_choices.writer_for(root, stored)
        return choice and replace(choice, legacy_reference_confirmed=choice.excerpts)

    monkeypatch.setattr(pipeline, "writer_for", confirmed)
