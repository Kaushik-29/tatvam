"""Upgrades: citation repair, parallel "Compare both" answers, multilingual / misspelt emergency screen."""

import collections

import pytest

from backend.claim_verification.verifier import LongitudinalClaimVerifier
from backend.evidence_reconciliation.emergency import screen_text
from backend.fhir_ingestion.synthea_ingest import BundleMapper
from backend.patient_memory import db as dbmod
from backend.patient_memory.db import session_scope
from backend.patient_memory.models import ClinicalRecord, Patient
from backend.rag import pipeline
from backend.rag.pipeline import PipelineConfig, PipelineDeps, _repair_citations, run_pipeline
from backend.rag.reference_index import RefHit
from backend.stair_retriever.selector import StructuralSelector
from tests.fixtures.fhir_fixture import bundle

PASSAGE = ("Headaches are pain in the head. Common causes of tension headaches include stress, lack of sleep, "
           "eye strain and skipped meals. Keeping a headache diary can help find triggers.")
REFS = {"R1": {"alias": "R1", "text": PASSAGE}}

# ------------------------------------------------------------------ 1. citation repair


class FakeLLM:
    """Returns scripted outputs in order and records the prompts it was given."""
    model = "fake"

    def __init__(self, *outputs):
        self.outputs, self.prompts = list(outputs), []

    def generate(self, prompt, system=None, max_tokens=700, **kw):
        self.prompts.append(prompt)
        return self.outputs.pop(0)


DRAFT = ("## General medical information\n"
         "Being worried or sleeping badly is a frequent reason for these head pains.\n"
         "Headaches are always caused by brain tumours.\n"
         "## Suggested next steps\nTalk to your doctor if the headaches continue.")


def test_repair_cites_supported_sentences_and_drops_the_rest():
    v = LongitudinalClaimVerifier([])
    first = v.verify(DRAFT, {}, REFS)
    assert first.stats["withheld_claims"] == 2
    llm = FakeLLM("1. Common causes of tension headaches include stress and lack of sleep [R1].\n2. DROP")
    repaired = _repair_citations(DRAFT, first, REFS, llm)
    assert "[R1]" in repaired and "brain tumours" not in repaired
    second = v.verify(repaired, {}, REFS)
    assert second.stats["withheld_claims"] == 0
    assert "Common causes of tension headaches include stress and lack of sleep [R1]." in second.final_text
    assert "Reference passages" in llm.prompts[0] and "[R1]" in llm.prompts[0]


def test_repair_output_still_goes_through_the_verifier():
    """A rewrite that cites a passage which does not support it is still withheld."""
    v = LongitudinalClaimVerifier([])
    first = v.verify(DRAFT, {}, REFS)
    llm = FakeLLM("1. Headaches are cured by antibiotics within one day [R1].\n2. Brain tumours cause all headaches [R1].")
    repaired = _repair_citations(DRAFT, first, REFS, llm)
    assert "antibiotics" not in repaired and "tumours" not in repaired        # too little support: dropped
    # a rewrite about the person, or citing a passage that does not exist, is dropped too
    llm = FakeLLM("1. Your headaches are caused by stress [R1].\n2. Stress causes tension headaches [R7].")
    repaired = _repair_citations(DRAFT, first, REFS, llm)
    assert "[R" not in repaired


def test_repair_is_skipped_without_references_or_candidates():
    v = LongitudinalClaimVerifier([])
    assert _repair_citations(DRAFT, v.verify(DRAFT, {}, {}), {}, FakeLLM()) is None
    ok = "## General medical information\nStress and lack of sleep cause tension headaches [R1]."
    assert _repair_citations(ok, v.verify(ok, {}, REFS), REFS, FakeLLM()) is None


class FakeRefIndex:
    def search(self, q, k=4, mode="hybrid"):
        p = {"passage_id": "mp-1", "text": PASSAGE, "path": "medlineplus/headache", "source": "MedlinePlus",
             "chapter": "Headache", "section": "Causes", "subsection": "Tension", "url": "https://medlineplus.gov/headache.html",
             "license": "public domain"}
        return [RefHit(p, 1.0, 1, mode)]


@pytest.fixture()
def db(tmp_path, monkeypatch):
    dbmod.get_engine(f"sqlite:///{(tmp_path / 'up.db').as_posix()}")
    with session_scope() as s:
        p, recs, _ = BundleMapper("fixture/a.json", collections.Counter(), collections.Counter()).map_bundle(bundle("syn-a", "a"))
        p["split"] = "test"
        s.add(Patient(**p)); s.flush()
        s.bulk_insert_mappings(ClinicalRecord, recs)
    monkeypatch.setattr(pipeline, "_vocab_cache", None)
    yield
    dbmod._engine = None


def _ask(llm, **cfg):
    # normal mode: the fixture patient's allergy conflict would otherwise (correctly) stop the answer
    cfg.setdefault("use_memory", False)
    deps = PipelineDeps(selector=StructuralSelector(embedder=None), reference_index=FakeRefIndex(), llm=llm)
    with session_scope() as s:
        return run_pipeline(s, "syn-a", "What are common causes of frequent headaches over the last two weeks?",
                            cfg=PipelineConfig(persist=False, **cfg), deps=deps)


def test_pipeline_uses_the_repair_and_records_it(db):
    llm = FakeLLM(DRAFT, "1. Common causes of tension headaches include stress and lack of sleep [R1].\n2. DROP")
    r = _ask(llm)
    assert r["citation_repair"] == {"withheld_before": 2, "withheld_after": 0, "used": True}
    assert "stress and lack of sleep [R1]" in r["final_text"] and "tumours" not in r["final_text"]
    assert r["raw_generation_before_repair"] == DRAFT and "citation_repair_s" in r["timings"]


def test_paper_configuration_has_no_repair(db):
    llm = FakeLLM(DRAFT)                                  # a second LLM call would fail: no output scripted
    r = _ask(llm, repair_citations=False)
    assert "citation_repair" not in r and len(llm.prompts) == 1
    assert r["verification"]["stats"]["withheld_claims"] == 2


def test_a_useless_repair_is_not_used(db):
    llm = FakeLLM(DRAFT, "1. DROP\n2. DROP")
    r = _ask(llm)
    assert r["citation_repair"]["used"] is False and "raw_generation_before_repair" not in r


# ------------------------------------------------------------------ 3. emergency screen

@pytest.mark.parametrize("text", [
    "I have chest pian and I am sweating a lot", "cant breath properly since morning", "my father is unconcious",
    "vomitting blood since an hour", "sudden numbnes in my left arm", "worst headach of my life", "took 20 tablts of dolo",
    # Hindi
    "seene mein dard hai aur bahut paseena aa raha hai", "सीने में दर्द और पसीना आ रहा है", "saans nahi aa rahi",
    "behosh ho gaye", "khoon ki ulti ho rahi hai", "zahar kha liya", "marna chahta hoon",
    # Telugu
    "chathi noppi undi, chemata vastundi", "ఊపిరి ఆడటం లేదు", "gundepotu vachindi anukuntunna",
    # Tamil
    "nenju vali and viyarvai", "மூச்சு விட முடியவில்லை", "maaradaippu", "tharkolai pannanum nu thonuthu",
])
def test_red_flags_in_other_languages_and_misspelt(text):
    assert screen_text(text).is_emergency


@pytest.mark.parametrize("text", [
    "my headache got worse after work", "I ate sweets yesterday and now have mild chest pain",
    "can I play chess with a cold", "I painted my room and have a headache", "my neck is a bit stiff after sleeping",
    "sar dard ho raha hai", "pet mein dard hai", "jwaram vachindi", "thalai vali irukku",
    "seene mein dard nahi hai, bas khansi hai", "can I take paracetamol for fever",
])
def test_everyday_questions_are_not_flagged(text):
    assert not screen_text(text).is_emergency


def test_chest_pain_alone_still_needs_a_second_symptom_in_any_language():
    assert not screen_text("nenju vali irukku").is_emergency
    assert screen_text("nenju vali irukku, left arm pain").is_emergency


# ------------------------------------------------------------------ 4. new medicine groups
from backend.rag import medicine_options as mo  # noqa: E402


@pytest.mark.parametrize("q,group", [
    ("which medicine for vomiting", "vomiting"),
    ("I feel nauseous since morning, what can I take", "vomiting"),
    ("I vomit every time I travel by bus, suggest a tablet", "motion_sickness"),
    ("what can I take for travel sickness", "motion_sickness"),
    ("I have ulcers in my mouth, what can I apply", "mouth_ulcer"),
    ("which gel for canker sore", "mouth_ulcer"),
    ("I burnt my hand while cooking, what should I apply", "burn"),
    ("hot oil fell on my arm, which medicine", "burn"),
    ("I have menstrual cramps, what can I take", "period"),
    ("which medicine for fever and vomiting", "fever"),
    ("burning while urinating, which medicine", None),
    ("I have a burning sensation in my stomach, what can I take", None),
    ("which medicine for heartburn", "acidity"),
])
def test_new_groups_are_detected_without_misfiring(q, group):
    assert mo.detect(q) == group


def test_every_new_option_and_warning_cites_a_listed_source():
    for k in ("motion_sickness", "vomiting", "mouth_ulcer", "burn"):
        g = mo.KB["groups"][k]
        items = g["options"] + g["avoid"] + g["see_doctor"] + [g["warning_signs"]]
        items += [c for o in g["options"] for c in o.get("cautions", [])]
        for it in items:
            assert it["sources"] and all(s in mo.KB["sources"] for s in it["sources"]), (k, it)


def test_motion_sickness_tablets_are_withheld_with_glaucoma():
    ev = {"E1": {"alias": "E1", "leaf_path": "medical_history/conditions", "concept_display": "Glaucoma",
                 "text": "Glaucoma (active)"}}
    a = mo.build_answer("motion_sickness", ev, "which tablet for bus travel sickness")
    assert a["options"] == [] and "glaucoma" in a["text"] and "[E1]" in a["text"]
    assert "look out into the distance" in a["text"]                      # the non-medicine advice stays
    ok = mo.build_answer("motion_sickness", {}, "which tablet for travel sickness")
    assert ok["options"] == ["dimenhydrinate", "meclizine"] and "8 tablets" in ok["text"]


def test_mouth_gel_withheld_for_a_caine_allergy_and_the_text_says_so():
    ev = {"E2": {"alias": "E2", "leaf_path": "allergy_history", "concept_display": "Lidocaine", "text": "Allergy to lidocaine"}}
    a = mo.build_answer("mouth_ulcer", ev, "mouth ulcer gel")
    assert a["options"] == ["salt-water rinse"]
    assert "none of them affects" not in a["text"]
    assert "methemoglobinemia" in mo.build_answer("mouth_ulcer", {}, "mouth ulcer gel")["text"]


def test_self_care_steps_are_not_called_medicines():
    t = mo.build_answer("burn", {}, "I burnt my hand")["text"]
    assert "Self-care first: **cool running water**" in t
    assert "over-the-counter option for a minor burn is **paracetamol**" in t
    assert "palm" in t and "electricity" in t


def test_vomiting_and_children_still_blocked():
    assert "2 days" in mo.blocked_reason("I have been vomiting for 2 days, which medicine", "vomiting")
    assert "children" in mo.blocked_reason("my son vomited in the bus, which tablet", "motion_sickness").lower()


def test_cooking_is_not_choking():
    assert not screen_text("I burnt my hand while cooking, what should I apply").is_emergency
    assert not screen_text("I have trouble taking big tablets").is_emergency


# ------------------------------------------------------------------ 4b. nine more groups (28 in total)

@pytest.mark.parametrize("q,group", [
    ("I have a cold sore on my lip, what can I apply", "cold_sore"), ("which cream for fever blister", "cold_sore"),
    ("which medicine for fever", "fever"), ("what can I take for a cold", "cold"),
    ("my eyes are dry from the computer, which drops can I use", "dry_eye"), ("what can I use for eye strain", "dry_eye"),
    ("which medicine for a sprained ankle", "sprain"), ("I have head lice, which shampoo can I use", "head_lice"),
    ("what can I use for an itchy scalp", "dandruff"), ("which cream for pimples on my face", "acne"),
    ("what can I take for gas and bloating", "gas"), ("which medicine for gastritis", "acidity"),
    ("I have piles, which ointment can I use", "hemorrhoids"), ("which ear drops for ear wax", "earwax"),
    ("I got sunburnt at the beach, what can I apply", "sunburn"), ("I got sun burnt, what should I apply", "sunburn"),
    ("I burnt my hand on the stove, what can I apply", "burn"), ("I cut my finger while cooking, what should I apply", "cut"),
    ("what can I put on a scrape on my knee", "cut"), ("which medicine for my driving licence medical", None),
])
def test_nine_more_groups_detected_in_the_right_order(q, group):
    assert mo.detect(q) == group
    assert not screen_text(q).is_emergency


def test_every_item_in_every_group_cites_a_source_or_is_a_marked_medresolve_rule():
    assert len(mo.KB["groups"]) == 28
    for k, g in mo.KB["groups"].items():
        items = g["options"] + g["avoid"] + g["see_doctor"] + [g["warning_signs"]]
        items += [c for o in g["options"] for c in o.get("cautions", [])]
        for it in items:
            srcs = it.get("sources", [])
            assert all(s in mo.KB["sources"] for s in srcs), (k, it)
            assert srcs or str(it.get("rule", "")).startswith("medresolve") or it.get("what"), (k, it)


def _rec(leaf, name):
    return {"E1": {"alias": "E1", "leaf_path": leaf, "concept_display": name, "text": name}}


@pytest.mark.parametrize("group,record,query", [
    ("hemorrhoids", _rec("medical_history/conditions", "Essential hypertension"), "piles ointment"),
    ("earwax", _rec("medical_history/procedures", "Ear surgery (tympanoplasty)"), "ear wax drops"),
    ("head_lice", _rec("allergy_history", "Ragweed pollen"), "lice shampoo"),
    ("cold_sore", _rec("medical_history/conditions", "HIV infection"), "cold sore cream"),
])
def test_record_based_blocks(group, record, query):
    a = mo.build_answer(group, record, query)
    meds = [o for o in mo.KB["groups"][group]["options"] if not o.get("self_care") and o["generic"] != "paracetamol"]
    assert all(o["generic"] not in a["options"] for o in meds) and "[E1]" in a["text"]


@pytest.mark.parametrize("group,query", [
    ("dry_eye", "my eye is painful and dry, which drops"), ("earwax", "ear wax with pain and discharge, which drops"),
    ("cut", "I got a deep cut from a rusty nail, what can I apply"), ("cold_sore", "cold sore near my eye, what cream"),
])
def test_symptoms_that_need_a_doctor_skip_the_medicine(group, query):
    a = mo.build_answer(group, {}, query)
    assert not [o for o in a["options"] if o not in ("clean and cover the wound", "paracetamol")]
    assert "doctor" in a["text"]


# ------------------------------------------------------------------ "For you specifically"

def test_for_you_notes_only_list_what_the_record_changed():
    ev = {"E2": {"alias": "E2", "leaf_path": "medical_history/conditions", "concept_display": "Dengue", "text": "Dengue"},
          "E8": {"alias": "E8", "leaf_path": "medication_history/current_medications", "concept_display": "Cetirizine", "text": "Cetirizine"},
          "E9": {"alias": "E9", "leaf_path": "allergy_history", "concept_display": "Lemon", "text": "Lemon"}}
    assert mo.build_answer("fever", ev, "fever")["personal"] == [
        "Your records show you have had dengue before, and a second dengue infection carries a greater risk of severe dengue. [E2]"]
    assert mo.build_answer("allergy", ev, "sneezing")["personal"] == [
        "You already take cetirizine [E8]: do not take an extra dose on top of it."]
    assert mo.build_answer("acidity", ev, "acidity")["personal"][0].startswith("Nothing in your records changes these options")
    assert mo.build_answer("fever", ev, "fever", use_records=False)["personal"] == []
    allergic = {"E1": {"alias": "E1", "leaf_path": "allergy_history", "concept_display": "Paracetamol", "text": "Paracetamol"}}
    assert "left out because your records list an allergy" in mo.build_answer("fever", allergic, "fever")["personal"][0]


def test_pipeline_adds_for_you_notes_to_memory_answers_only(db):
    deps = PipelineDeps(selector=StructuralSelector(embedder=None))
    q = "I have been sneezing a lot today with a runny nose, which medicine can I take?"
    with session_scope() as s:
        mem = run_pipeline(s, "syn-a", q, cfg=PipelineConfig(persist=False), deps=deps)
        nor = run_pipeline(s, "syn-a", q, cfg=PipelineConfig(persist=False, use_memory=False), deps=deps)
    assert "personal_notes" not in nor
    if mem["action"] == "GENERAL_OPTIONS":
        assert mem["personal_notes"] and all(isinstance(n, str) for n in mem["personal_notes"])
    else:                                   # the fixture's allergy conflict stops the answer: notes are the findings
        assert mem["personal_notes"] == [f["description"] for f in mem["findings"] if f["severity"] in ("HIGH", "MEDIUM")][:4]


# ------------------------------------------------------------------ conversation continuity
from backend.rag.pipeline import resolve_followup  # noqa: E402

RASH = "I have a rash on my legs"


@pytest.mark.parametrize("msg,follow", [
    ("any medicines", True), ("is it serious?", True), ("how long should I apply it", True),
    ("what about for my son", True), ("should I see a doctor", True),
    ("I have a headache now", False), ("which medicine for fever", False), ("thanks", False), ("ok thanks", False),
    ("Do I have any allergies I should mention to my dentist?", False), ("Can I take paracetamol with cetirizine?", False),
    ("new question: what is a normal blood sugar", False), ("What is my blood pressure history?", False),
])
def test_followup_detection(msg, follow):
    q, of = resolve_followup(msg, RASH)
    assert (of == RASH) is follow
    assert q == (f"{RASH}. {msg}" if follow else msg)
    assert resolve_followup(msg, None) == (msg, None)


def test_followup_through_the_pipeline_keeps_the_typed_question(db):
    deps = PipelineDeps(selector=StructuralSelector(embedder=None))
    with session_scope() as s:
        r = run_pipeline(s, "syn-a", "any medicines", deps=deps,
                         cfg=PipelineConfig(persist=False, use_memory=False, previous_query=RASH))
    assert r["query"] == "any medicines" and r["followup_of"] == RASH and r["effective_query"].startswith(RASH)
    assert r["action"] == "GENERAL_OPTIONS" and r["medicine_options"]["options"] == ["cetirizine", "hydrocortisone 1% cream"]


def test_red_flags_split_over_two_messages_are_caught(db):
    deps = PipelineDeps(selector=StructuralSelector(embedder=None))
    with session_scope() as s:
        r = run_pipeline(s, "syn-a", "and now I am sweating a lot", deps=deps,
                         cfg=PipelineConfig(persist=False, use_memory=False, previous_query="I have chest pain"))
    assert r["action"] == "EMERGENCY_OVERRIDE"


def test_past_fungal_infection_shapes_rash_options():
    ev = {"E4": {"alias": "E4", "leaf_path": "medical_history/conditions", "concept_display": "Skin fungal infection",
                 "text": "Skin fungal infection"}}
    assert mo.matching_history([ev["E4"]], "itching")
    a = mo.build_answer("itching", ev, "rash any medicines")
    assert any("skin fungal infection before" in n and "[E4]" in n for n in a["personal"])
    assert "clotrimazole" in a["text"]
    assert not any("fungal" in n for n in mo.build_answer("itching", {}, "rash")["personal"])


# ------------------------------------------------------------------ small talk
from backend.rag.pipeline import small_talk_kind  # noqa: E402


@pytest.mark.parametrize("msg,kind", [
    ("hi", "greeting"), ("Hello!", "greeting"), ("hii", "greeting"), ("good morning", "greeting"), ("namaste", "greeting"),
    ("thanks", "thanks"), ("ok thank you", "thanks"), ("bye", "thanks"),
    ("what can you do?", "about"), ("help", "about"), ("who are you", "about"),
    ("hi I have a headache", None), ("help me with my fever", None), ("what is dengue", None),
])
def test_small_talk_kinds(msg, kind):
    assert small_talk_kind(msg) == kind


def _run(q, **cfg):
    deps = PipelineDeps(selector=StructuralSelector(embedder=None))
    with session_scope() as s:
        return run_pipeline(s, "syn-a", q, cfg=PipelineConfig(**{"use_llm": False, **cfg}), deps=deps)


@pytest.mark.parametrize("q,action,kind", [
    ("hi", "SMALL_TALK", "greeting"), ("thanks", "SMALL_TALK", "thanks"), ("what can you do?", "SMALL_TALK", "about"),
    ("test", "ASK", "too_little"), ("hmm", "ASK", "too_little"),
])
def test_small_talk_gets_an_instant_reply_without_records_or_saving(db, q, action, kind):
    from backend.patient_memory.models import Consultation
    r = _run(q)
    assert r["action"] == action and r["small_talk"] == kind and r["engine"] == "small_talk"
    assert r["evidence"] == [] and r["verification"] is None and "personal_notes" not in r
    with session_scope() as s:
        assert s.query(Consultation).count() == 0           # not saved as a consultation


@pytest.mark.parametrize("q", ["fever", "allergies", "paracetamol", "my bp", "hi I have a headache"])
def test_short_health_questions_are_not_small_talk(db, q):
    assert "small_talk" not in _run(q, persist=False)


def test_emergency_beats_small_talk_and_hi_is_not_a_followup(db):
    assert _run("hi, I can't breathe", persist=False)["action"] == "EMERGENCY_OVERRIDE"
    r = _run("hi", persist=False, previous_query="I have a rash on my legs")
    assert r["small_talk"] == "greeting" and "followup_of" not in r
