"""
MedResolve longitudinal answer pipeline (B0–B5).

  B0  generic LLM, new query only
  B1  medical RAG (references) without patient history
  B2  patient-history retrieval (STAIR-Clinical) without general medical RAG
  B3  patient-context hybrid RAG (BM25 + BGE-M3 + structured ops) without STAIR
  B4  STAIR-Clinical + hybrid patient retrieval + STAIR-routed reference RAG
  B5  B4 + emergency pre-emption, evidence reconciliation, selective action
      policy and claim-level verification with buffered release (the product)

Order of operations for B5 (safety first):
  emergency screen -> query understanding -> patient-scoped retrieval -> reference
  retrieval -> reconciliation -> action policy -> LLM (buffered) -> claim
  verification -> release only permitted claims.
"""

import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import distinct, select
from sqlalchemy.orm import Session

from backend import config
from backend.claim_verification.verifier import LongitudinalClaimVerifier
from backend.evidence_reconciliation.emergency import screen_text
from backend.evidence_reconciliation.reconcile import reconcile
from backend.llm.ollama_client import OllamaClient, OllamaUnavailable
from backend.patient_memory.derived import window_summaries
from backend.patient_memory.models import ClinicalRecord, Consultation
from backend.patient_memory.repository import PatientMemory
from backend.rag.evidence_assembly import assemble
from backend.rag import medicine_options
from backend.rag.fusion import rrf
from backend.rag.query_understanding import lay_name, understand
from backend.structured_retrieval.patient_retriever import MED_WORDS, SERIES_LEAVES, PatientRetriever

# Sources whose dates are privacy-shifted (MIMIC-IV: years 2100+). For these, "now" for the date checks in
# reconciliation is the patient's latest record, not the wall clock; otherwise every record is "future-dated".
DATE_SHIFTED_SOURCES = {"mimic_iv_fhir_demo", "mimic_iv"}

logger = logging.getLogger("MedResolve.Pipeline")

SYSTEM_PROMPT = """You are MedResolve, an academic medical INFORMATION assistant (not a doctor). You never diagnose, never prescribe, and never change medications.
Rules you must follow exactly:
1. Use ONLY the facts in the context sections. Every sentence that states a fact about this patient MUST end with the [E#] citation(s) it comes from. Never invent records, dates, values, diagnoses, or medication changes.
2. Every sentence of general medical information MUST end with the [R#] citation(s) it comes from. General knowledge is NOT a fact about this patient: write it as general information ("In general, ...").
3. Say clearly when information is patient-reported, extracted but unconfirmed, derived, or estimated, as labelled in the context.
4. State conflicts, uncertainty and missing information from section I explicitly.
5. If something is not in the context, say it is not in the record. Do not guess.
6. Talk to the person directly as "you" and "your". Never write "the patient" or "this patient".
7. Answer the question that was asked. For general questions (symptoms, causes, prevention, what to do) give that information from the [R#] passages.
8. Under "What your records show", mention only records that are directly relevant to the question. If none are, write exactly: "Nothing in your records appears directly related to this question."
9. Under "Suggested next steps", give practical steps from the [R#] passages and say when to see a doctor. End with when to seek professional assessment. Keep it under 300 words.
Citation examples (copy this format exactly):
  "Your record lists anemia diagnosed on 2024-09-02 [E3]."
  "In general, anemia can cause tiredness and shortness of breath [R1]."
  "Talk to your doctor if the tiredness lasts more than two weeks." (where-to-go advice needs no citation)
Write in plain language with these headings:
## Summary
## What your records show
## General medical information
## Uncertainties and missing information
## Suggested next steps"""

NORMAL_MODE_NOTE = ("_Normal mode: this answer does not use your health records (conditions, medicines, allergies, "
                    "results or documents). It is general information only and has not been checked against your history._")
NORMAL_MODE_PROMPT = ("\nNormal mode: the person chose not to use their health records for this answer. Give general "
                      "information only. Do not describe or guess any personal medical history, and do not use [E#] citations.")

# In normal mode the "What your records show" section is filled in deterministically (an uncited line from the
# model would be withheld by the verifier and the heading would vanish).
NORMAL_RECORDS_RE = re.compile(r"^## What your records show[ \t]*\n.*?(?=^## |\Z)", re.M | re.S)
NORMAL_RECORDS_SECTION = "## What your records show\nNot used: normal mode does not read your health records.\n\n"

NO_HISTORY_NOTE = ("_Your profile lists no past conditions, medicines or allergies, so this answer is based on general "
                   "medical information only. If you do have any, add them in your profile for a personalised answer._")

DECISION_RE = re.compile(r"\bshould i (stop|start|take|increase|decrease|double|skip|quit|change)\b|\bwhat dose\b|"
                         r"\bhow (much|many) .{0,30}should i take\b|\bcan i (stop|take|double)\b|\bprescribe\b|"
                         r"\bdo i have (cancer|a tumou?r|diabetes|covid|heart disease)\b|\bdiagnose me\b", re.I)
DURATION_RE = re.compile(r"\b(\d+|a|one|two|few|several)\s+(hour|day|week|month|year)s?\b|since|yesterday|today|this (morning|week)|last night", re.I)

_vocab_cache: Optional[List[str]] = None


def clinical_vocabulary(s: Session) -> List[str]:
    """Cohort-wide vocabulary of medication / diagnosis / lab names (for entity checks)."""
    global _vocab_cache
    if _vocab_cache is None:
        leaves = ["medical_history/diagnoses", "medical_history/conditions", "medication_history/current_medications",
                  "medication_history/previous_medications", "laboratory_observations/laboratory_results",
                  "allergy_history", "medical_history/procedures"]
        keys = s.scalars(select(distinct(ClinicalRecord.concept_key)).where(ClinicalRecord.leaf_path.in_(leaves))).all()
        vocab = set()
        for k in keys:
            name = lay_name(k)
            if 5 <= len(name) <= 40:
                vocab.add(name)
        _vocab_cache = sorted(vocab)
    return _vocab_cache


@dataclass
class PipelineConfig:
    variant: str = "B5"
    k_patient: int = 20
    k_reference: int = 4
    use_llm: bool = True
    persist: bool = True
    owner: Optional[str] = None        # demo browser session (keeps shared demo patients' questions private)
    use_memory: bool = True            # False = "normal mode": B5 safety steps, but no patient records are read
    pair_id: Optional[str] = None      # links the two answers of a side-by-side comparison
    # One extra LLM pass that adds [R#] citations to general sentences the verifier withheld for lacking one.
    # The repaired text goes through the same verifier. Off in the paper's evaluation (run_response_eval).
    repair_citations: bool = True
    # The patient's previous question in this conversation (their own words only, never an earlier answer).
    # A short follow-up with no topic of its own ("any medicines?") is answered as a continuation of it.
    previous_query: Optional[str] = None
    conversation_id: Optional[str] = None   # groups a chat's questions so the chat can be restored later


@dataclass
class PipelineDeps:
    embedder: Any = None
    reference_index: Any = None
    selector: Any = None
    llm: Optional[OllamaClient] = None


def _policy(emergency, qu, findings, n_records, query, otc_group=None, age=None, otc_block=None,
            history_confirmed_empty=False) -> (str, str):
    if emergency.is_emergency:
        return "EMERGENCY_OVERRIDE", "Red-flag symptoms: " + "; ".join(emergency.red_flags)
    if any(f.severity == "HIGH" for f in findings):
        return "ABSTAIN_AND_NAVIGATE", "High-severity conflict in the record requires clinician review."
    if otc_group:
        if age is not None and age < 18:
            return "ABSTAIN_AND_NAVIGATE", "General medicine options are given for adults only; ask a doctor or pharmacist."
        if otc_block:      # a child / another person / pregnancy / symptom lasting too long
            return "ABSTAIN_AND_NAVIGATE", otc_block
        label = medicine_options.KB["groups"][otc_group]["label"]
        return "GENERAL_OPTIONS", f"General over-the-counter options for {label}, checked against your records."
    if DECISION_RE.search(query):
        return "ABSTAIN_AND_NAVIGATE", "The question asks for a diagnostic or prescribing decision."
    if n_records == 0 and not history_confirmed_empty:
        # the profile was never set up: ask for history rather than answer as if there were none
        return "ASK", "No medical history is on file; history is needed for a personalised answer."
    if any(f.finding_type == "MISSING_INFORMATION" and "mentioned" in f.description for f in findings):
        return "ASK", "A medication you mentioned is not in your record; please confirm it."
    if qu.is_new_concern and len(query.split()) < 7 and not DURATION_RE.search(query):
        return "ASK", "More detail about the new symptom (duration, severity, associated symptoms) is needed."
    return "EXPLAIN", "Sufficient evidence to provide information."


def _template_answer(ctx, qu) -> str:
    """Deterministic fallback used when the local LLM is unavailable (labelled in the response)."""
    lines = ["## Summary", f"Here is what your record contains that relates to: {qu.raw_query}", "",
             "## What your records show"]
    for alias, e in list(ctx.evidence.items())[:12]:
        lines.append(f"- Your record lists {e['text'][:160]} [{alias}].")
    if ctx.references:
        lines += ["", "## General medical information"]
        for alias, r in list(ctx.references.items())[:3]:
            lines.append(f"- In general: {r['text'][:260]} [{alias}]")
    lines += ["", "## Suggested next steps",
              "- Please discuss these records with your doctor or a qualified health care provider."]
    return "\n".join(lines)


def run_pipeline(s: Session, patient_id: str, query: str, intake: Optional[Dict[str, Any]] = None,
                 cfg: Optional[PipelineConfig] = None, deps: Optional[PipelineDeps] = None,
                 on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None) -> Dict[str, Any]:
    cfg = cfg or PipelineConfig()
    deps = deps or PipelineDeps()
    emit = on_event or (lambda *_: None)
    v = cfg.variant
    t0 = time.time()
    timings: Dict[str, float] = {}
    mem = PatientMemory(s, patient_id)
    patient = mem.patient()
    typed = query
    query, followup_of = resolve_followup(query, cfg.previous_query)
    result: Dict[str, Any] = {"consultation_id": f"c_{uuid.uuid4().hex[:12]}", "patient_id": patient_id,
                              "query": typed, "variant": v, "intake": intake or {},
                              "memory_mode": "memory" if cfg.use_memory else "normal"}
    if cfg.pair_id:
        result["pair_id"] = cfg.pair_id
    if cfg.conversation_id:
        result["conversation_id"] = cfg.conversation_id
    if followup_of:                    # answered as a continuation of the previous question
        result.update(followup_of=followup_of, effective_query=query)
    use_mem = cfg.use_memory

    # 1. emergency pre-emption (B5) — before any retrieval or generation
    full_text = query + " " + " ".join(str(x) for x in (intake or {}).values() if x)
    # red flags can be split over two messages ("I have chest pain" ... "and I'm sweating a lot now"), so the
    # screen always also sees the previous question, even when the new message is not read as a follow-up
    screen_input = full_text if followup_of or not cfg.previous_query else f"{cfg.previous_query} . {full_text}"
    emergency = screen_text(screen_input)
    timings["emergency_check_s"] = round(time.time() - t0, 3)
    emit("stage", {"stage": "emergency_check", "is_emergency": emergency.is_emergency})
    if v == "B5" and emergency.is_emergency:
        text = ("## Emergency warning\nYour description includes warning signs that need urgent in-person care: "
                + "; ".join(emergency.red_flags) + ".\n\nPlease call your local emergency number now "
                "(for example 112 / 108 in India, 911 in the US, 999 in the UK) or go to the nearest emergency department. "
                "Do not wait for an online answer. MedResolve has not generated any other content for this question.")
        result.update(action="EMERGENCY_OVERRIDE", action_reason="; ".join(emergency.red_flags), final_text=text,
                      evidence=[], references=[], findings=[], verification=None, emergency=emergency.__dict__,
                      timings={**timings, "total_s": round(time.time() - t0, 3)}, engine="deterministic_emergency")
        return _persist(s, result, cfg)

    # 1b. small talk (B5): a greeting, thanks, "what can you do?", or too little to go on gets an instant reply.
    # Runs after the emergency screen; reads no records, calls no model and is not saved as a consultation.
    if v == "B5" and not followup_of and not any(x for x in (intake or {}).values()):
        kind = small_talk_kind(typed)
        if kind is None and len(typed.split()) <= 2 and not has_health_content(typed):
            kind = "too_little"
        if kind:
            first = ((patient.given_name or "").split() or [""])[0] if patient else ""
            result.update(action="ASK" if kind == "too_little" else "SMALL_TALK", small_talk=kind,
                          action_reason="More detail is needed." if kind == "too_little" else "Not a health question.",
                          final_text=_small_talk_reply(kind, first, typed), evidence=[], references=[], findings=[],
                          verification=None, engine="small_talk", timings={**timings, "total_s": round(time.time() - t0, 3)})
            return result

    # 2. query understanding
    known_meds = sorted({r["concept_key"] for r in mem.records(leaves=["medication_history/current_medications",
                                                                        "medication_history/previous_medications"])}) if use_mem else []
    qu = understand(query, known_medications=known_meds)
    result["query_understanding"] = qu.to_dict()

    # 3. patient-scoped retrieval
    retriever = PatientRetriever(mem, deps.embedder)
    retrieved, trace = [], None
    ts = time.time()
    if use_mem:
        emit("stage", {"stage": "retrieving_patient_context"})
    if not use_mem:
        pass                               # normal mode: the patient's records are not read
    elif v in ("B2", "B4", "B5"):
        stair_recs, trace = retriever.stair(query, qu, deps.selector, k=cfg.k_patient)
        if v == "B2":
            retrieved = stair_recs
        else:
            hyb, _ = retriever.hybrid_structured(query, qu, k=cfg.k_patient)
            by_id = {r["record_id"]: r for r in stair_recs + hyb}
            fused = rrf([[r["record_id"] for r in stair_recs], [r["record_id"] for r in hyb]], weights=[1.0, 0.5])
            retrieved = [by_id[i] for i, _ in fused[:cfg.k_patient]]
    elif v == "B3":
        retrieved, trace = retriever.hybrid_structured(query, qu, k=cfg.k_patient)
    timings["patient_retrieval_s"] = round(time.time() - ts, 3)
    uses_history = v in ("B2", "B3", "B4", "B5") and use_mem
    current_meds = mem.records(leaves=["medication_history/current_medications"]) if uses_history else []
    allergies = mem.records(leaves=["allergy_history"]) if uses_history else []
    med_intervals = mem.medication_intervals() if uses_history else []
    windows = _window_context(mem, patient_id, retrieved, qu) if uses_history else []
    otc_group = medicine_options.detect(query) if v == "B5" else None
    otc_history = (medicine_options.matching_history(mem.records(leaves=list(medicine_options.HISTORY_LEAVES)), otc_group)
                   if otc_group and use_mem else [])

    # 4. reference retrieval
    refs = []
    ts = time.time()
    if v in ("B1", "B3", "B4", "B5") and deps.reference_index is not None and not otc_group:  # options cite their own sources
        emit("stage", {"stage": "retrieving_references"})
        mode = "stair" if v in ("B4", "B5") else "hybrid"
        rq = query if not qu.symptoms else f"{query} ({', '.join(qu.symptoms)})"
        refs = _diverse_refs([h.to_dict() for h in deps.reference_index.search(rq, k=cfg.k_reference * 3, mode=mode)],
                             cfg.k_reference)
    timings["reference_retrieval_s"] = round(time.time() - ts, 3)

    # 5. reconciliation (B5)
    findings = []
    if v == "B5" and use_mem:
        emit("stage", {"stage": "reconciling"})
        leaf_counts = {n.path: n.count for n in mem.toc() for n in ([n] + n.children)}
        needed = [lp for lp, _ in (trace.selected_leaves if trace else [])]
        if qu.intent == "allergy_check":
            needed.append("allergy_history")
        findings = reconcile(retrieved + current_meds + allergies, allergies=allergies, current_meds=current_meds,
                             mentioned_medications=[], query_drug_terms=_drug_terms(query),
                             birth_date=patient.birth_date if patient else None, needed_leaves=sorted(set(needed)),
                             leaf_counts=leaf_counts, med_intervals=med_intervals, today=_record_today(mem, patient))
        unknown = _unknown_medications(query, known_meds)
        if unknown:
            from backend.evidence_reconciliation.reconcile import Finding
            findings += [Finding("MISSING_INFORMATION", "MEDIUM",
                                 f"You mentioned '{m}', but it is not in your medication records.", [], "USER_CONFIRMATION")
                         for m in unknown]

    # 6. evidence assembly
    ctx = assemble(query, qu.symptoms, intake, retrieved,
                   ((current_meds + allergies + otc_history) if uses_history else []) + windows,
                   refs, [f.to_dict() for f in findings], med_intervals)
    result["evidence"] = list(ctx.evidence.values())
    result["references"] = list(ctx.references.values())
    result["findings"] = [f.to_dict() for f in findings]
    result["retrieval_trace"] = trace.__dict__ if trace else None
    result["context_sections"] = ctx.sections
    emit("evidence", {"evidence": result["evidence"], "references": result["references"], "findings": result["findings"]})

    # 7. action policy (B5)
    # A user who finished setup and added nothing has no known conditions: that is information, not a gap.
    no_known_history = bool(use_mem and patient is not None and patient.onboarding_complete and mem.count() == 0)
    action, reason = ("EXPLAIN", "Baseline variant: no selective policy")
    if v == "B5":
        # normal mode answers like a profile with no history: generally, never "add your history first"
        action, reason = _policy(emergency, qu, findings, mem.count() if use_mem else 0, query, otc_group,
                                 medicine_options.age_years(patient.birth_date if patient else None),
                                 medicine_options.blocked_reason(query, otc_group, otc_history) if otc_group else None,
                                 history_confirmed_empty=no_known_history or not use_mem)
        if action == "GENERAL_OPTIONS" and not use_mem:
            reason = reason.replace("checked against your records", "not checked against your records (normal mode)")
    result.update(action=action, action_reason=reason)

    # 8. generation (buffered: nothing is streamed to the user before verification)
    ts = time.time()
    if action in ("EXPLAIN",) or v != "B5":
        emit("stage", {"stage": "generating"})
        prompt = ("Context:\n" + ctx.render() + f"\n\nQuestion: {query}\nAnswer using only the context above.")
        if v == "B5" and no_known_history:
            prompt += ("\nThe patient's profile lists no past conditions, medicines or allergies. Give general "
                       "information only and do not describe any personal medical history.")
        if v == "B5" and not use_mem:
            prompt += NORMAL_MODE_PROMPT
        if v == "B0":
            prompt = f"Question: {query}\nAnswer in plain language for a patient."
        raw, engine = None, None
        if cfg.use_llm and deps.llm is not None:
            try:
                raw = deps.llm.generate(prompt, system=SYSTEM_PROMPT if v != "B0" else
                                        "You are a helpful medical information assistant. You do not diagnose or prescribe.",
                                        max_tokens=650)
                engine = f"ollama:{deps.llm.model}"
            except OllamaUnavailable as e:
                logger.warning("Ollama unavailable: %s", e)
        if raw is None:
            raw, engine = _template_answer(ctx, qu), "deterministic_template_fallback"
        result["raw_generation"] = raw
        result["engine"] = engine
    elif action == "GENERAL_OPTIONS":   # deterministic: curated options + record checks, no LLM text
        opt = medicine_options.build_answer(otc_group, ctx.evidence, query, use_records=use_mem)
        result.update(raw_generation=opt["text"], engine="general_options", medicine_options=opt)
    elif action == "ASK":
        raw = _ask_text(reason, qu, mem.count())
        result.update(raw_generation=raw, engine="policy_ask")
    else:   # ABSTAIN_AND_NAVIGATE
        raw = _abstain_text(reason, findings, ctx)
        result.update(raw_generation=raw, engine="policy_abstain")
    timings["generation_s"] = round(time.time() - ts, 3)

    # 9. claim verification (B5) — release only permitted claims
    if v == "B5" and result["engine"].startswith(("ollama", "deterministic_template")):
        emit("stage", {"stage": "verifying"})
        verifier = LongitudinalClaimVerifier(clinical_vocabulary(s))
        vr = verifier.verify(result["raw_generation"], ctx.evidence, ctx.references, current_report=full_text,
                             findings_text="\n".join(f.description for f in findings))
        if cfg.repair_citations and deps.llm is not None and result["engine"].startswith("ollama"):
            ts_r = time.time()
            repaired = _repair_citations(result["raw_generation"], vr, ctx.references, deps.llm)
            if repaired is not None:
                vr2 = verifier.verify(repaired, ctx.evidence, ctx.references, current_report=full_text,
                                      findings_text="\n".join(f.description for f in findings))
                before = len(vr.withheld)
                released = lambda r: sum(1 for c in r.claims if c.permitted and c.claim_type != "STRUCTURAL")
                # keep the repair only if it releases more statements and never adds an unsupported patient claim
                # (a repair that only drops sentences changes nothing the patient sees, and would hide the note)
                if (released(vr2) > released(vr) and vr2.stats["unsupported_patient_claims"]
                        <= vr.stats["unsupported_patient_claims"]):
                    result["raw_generation_before_repair"] = result["raw_generation"]
                    result["raw_generation"], vr = repaired, vr2
                result["citation_repair"] = {"withheld_before": before, "withheld_after": len(vr.withheld),
                                             "used": vr is vr2}
            timings["citation_repair_s"] = round(time.time() - ts_r, 3)
        result["verification"] = vr.to_dict()
        final = vr.final_text
        added = _required_record_facts(query, qu, ctx.evidence, final)
        if added:   # the small LLM sometimes leaves out an allergy or current medicine the question asked about
            final += "\n## Allergies and medicines on record\n" + "\n".join(added)
            result["verification"]["added_record_facts"] = added
        if vr.withheld:
            final += ("\n\n_Note: " + str(len(vr.withheld)) + " statement(s) were withheld because they could not "
                      "be verified against your records or the cited references._")
        result["final_text"] = final
    else:
        result["verification"] = None
        result["final_text"] = result["raw_generation"]
    # "For you specifically": only what the patient's own record contributed, shown at the top of memory answers
    if v == "B5" and use_mem and action != "EMERGENCY_OVERRIDE":
        result["personal_notes"] = _personal_notes(action, result, findings, no_known_history)
    # A new problem can be added to the record after the answer, only if the patient chooses to (never automatic).
    if v == "B5" and use_mem and action != "ASK" and (qu.is_new_concern or otc_group):
        name = (", ".join(x.capitalize() for x in qu.symptoms) if qu.symptoms
                else medicine_options.KB["groups"][otc_group]["label"].capitalize() if otc_group else "")
        result["record_offer"] = {"status": "pending", "suggested": name[:200]}
    if v == "B5" and no_known_history and action == "EXPLAIN":
        result["final_text"] = NO_HISTORY_NOTE + "\n\n" + result["final_text"]
    if v == "B5" and not use_mem and action != "EMERGENCY_OVERRIDE":
        if action == "EXPLAIN":
            result["final_text"] = _normal_records_section(result["final_text"])
        result["final_text"] = NORMAL_MODE_NOTE + "\n\n" + result["final_text"]
    if v == "B5":
        result["final_text"] += ("\n\n_MedResolve is a research prototype that provides medical information, not a "
                                 "diagnosis or treatment. Please consult a qualified clinician._")
    timings["total_s"] = round(time.time() - t0, 3)
    result["timings"] = timings
    result["model_config"] = {"llm": deps.llm.model if deps.llm else None, "embedding_model": config.EMBEDDING_MODEL,
                              "stair_backend": getattr(deps.selector, "backend_name", None)}
    return _persist(s, result, cfg)


REPAIR_SYSTEM = ("You fix citations in a medical information answer. You may only use the numbered reference "
                 "passages given. You never add facts about the person.")
REPAIR_LINE_RE = re.compile(r"^\s*(\d+)[.)]\s*(.+?)\s*$")
BULLET_RE = re.compile(r"^([-*•]|\d+\.)\s+")


def _repair_citations(raw: str, vr, references: Dict[str, Dict[str, Any]], llm, max_sentences: int = 8) -> Optional[str]:
    """Ask the LLM once to rewrite the general sentences that were withheld only for lacking a reference
    citation, using the reference passages and ending each with [R#], or to DROP them. Returns the raw
    answer with those sentences replaced (dropped ones removed), or None when there is nothing to repair.
    The caller re-verifies the result with the unchanged verifier, so nothing unsupported is released."""
    todo = [c for c in vr.withheld if c.claim_type == "GENERAL" and not c.cited_references
            and not c.cited_evidence and c.status == "UNSUPPORTED"][:max_sentences]
    if not todo or not references:
        return None
    passages = "\n".join(f"[{a}] {r['text'][:700]}" for a, r in references.items())
    lines = "\n".join(f"{i}. {BULLET_RE.sub('', c.text)}" for i, c in enumerate(todo, 1))
    prompt = ("Reference passages:\n" + passages + "\n\nSentences without a citation:\n" + lines +
              "\n\nFor each numbered sentence, write one line \"<number>. <sentence>\": rewrite it so it says only what "
              "the passages say, in plain language, and end it with the [R#] citation(s) of the passage(s) it comes "
              "from. If no passage supports it, write \"<number>. DROP\". Do not add sentences. Do not mention the "
              "person's own history.")
    try:
        out = llm.generate(prompt, system=REPAIR_SYSTEM, max_tokens=60 * len(todo) + 80)
    except OllamaUnavailable as e:
        logger.warning("Citation repair skipped: %s", e)
        return None
    fixes = {}
    for line in out.splitlines():
        m = REPAIR_LINE_RE.match(line)
        if m and 1 <= int(m.group(1)) <= len(todo):
            fixes[int(m.group(1))] = m.group(2)
    if not fixes:
        return None
    text = raw
    for i, c in enumerate(todo, 1):
        body = BULLET_RE.sub("", c.text)
        new = fixes.get(i, "DROP")
        new = "" if new.strip().upper().startswith("DROP") or not _repair_supported(new, references) else new
        if body in text:
            text = text.replace(body, new, 1)
    return "\n".join(l for l in text.splitlines() if l.strip() not in ("-", "*", "•"))


REPAIR_MIN_OVERLAP = 0.5      # stricter than the verifier's 0.25: the model was asked to add these citations


def _repair_supported(sentence: str, references: Dict[str, Dict[str, Any]]) -> bool:
    """A repaired sentence is kept only if it cites existing passages, at least half of its content words
    and every number in it appear in those passages, and it says nothing about the person."""
    from backend.claim_verification.verifier import CITE_RE, NUM_RE, PATIENT_RE
    from backend.rag.fusion import tokenize
    ids = [c.strip() for grp in CITE_RE.findall(sentence) for c in grp.split(",")]
    if not ids or any(not i.startswith("R") or i not in references for i in ids) or PATIENT_RE.search(CITE_RE.sub("", sentence)):
        return False
    body = CITE_RE.sub("", sentence)
    ref_text = " ".join(references[i]["text"] for i in ids)
    toks, content = set(tokenize(ref_text)), [t for t in tokenize(body) if len(t) > 3]
    if not content or sum(t in toks for t in content) / len(content) < REPAIR_MIN_OVERLAP:
        return False
    return all(n in ref_text for n in NUM_RE.findall(body))


FOLLOWUP_START_RE = re.compile(r"^\W*(and|also|plus|so|ok(ay)?|then|what about|how about|any|anything|which|what|is it|is that|"
                               r"are they|can i|could i|should i|will it|does it|do i|how long|how much|how often|how many|"
                               r"when|why|where)\b", re.I)
FOLLOWUP_REF_RE = re.compile(r"\b(it|this|that|these|those|them|same|the rash|the pain|the medicine|the cream)\b", re.I)
GREET_RE = re.compile(r"^\W*(hi+|hii+|hello+|helo|hey+|heya|hai|yo|hola|namaste|namaskar(am)?|vanakkam|"
                      r"good (morning|afternoon|evening|night|day))(\s+(there|all|medresolve|doc(tor)?|sir|madam))?\W*$", re.I)
ABOUT_RE = re.compile(r"^\W*(who are you|what are you|what is (this|medresolve)|what can you do|what do you do|"
                      r"how (do|can) you help( me)?|how does (this|it|medresolve) work|how (do i|to) use (this|it|medresolve)|"
                      r"help( me)?|menu|start)\W*$", re.I)
ACK_RE = re.compile(r"^\W*(thanks?|thank you|thx|ok(ay)?|got it|fine|cool|great|bye|good)\W*(thanks?|thank you)?\W*$", re.I)
# record topics that make a question stand on its own ("my allergies", "my blood sugar", "my last visit")
OWN_SUBJECT_RE = re.compile(r"\b(allerg\w*|blood (sugar|pressure)|cholesterol|lab|test results?|reports?|vaccin\w*|"
                            r"dentist|surgery|operation|pregnan\w*|visits?|appointments?|history)\b", re.I)
NEW_TOPIC_RE = re.compile(r"\b(new (question|problem|topic)|different (question|problem)|unrelated|something else)\b", re.I)


EXAMPLE_QUESTIONS = ["I have had a fever since this morning, which medicine can I take?",
                     "Do I have any allergies I should mention to my dentist?",
                     "I have a rash on my legs, is it related to anything in my history?"]


def small_talk_kind(q: str) -> Optional[str]:
    """"greeting" / "thanks" / "about" for messages that are not health questions, else None."""
    if GREET_RE.match(q):
        return "greeting"
    if ACK_RE.match(q):
        return "thanks"
    if ABOUT_RE.match(q):
        return "about"
    return None


def has_health_content(q: str) -> bool:
    """Does a very short message name anything MedResolve can work with (symptom, condition, body system,
    vital sign, medicine, record topic or a records intent)?"""
    u = understand(q)
    d = u.to_dict()
    return bool(u.symptoms or d.get("medications") or d.get("organ_systems") or d.get("vitals") or d.get("concepts")
                or u.intent != "general_question" or _drug_terms(q) or medicine_options.mentions_symptom(q)
                or medicine_options.mentions_medicine(q) or OWN_SUBJECT_RE.search(q))


def _small_talk_reply(kind: str, first_name: str, typed: str) -> str:
    hello = f"Hi {first_name}!" if first_name else "Hi!"
    examples = "\n".join(f"- {e}" for e in EXAMPLE_QUESTIONS)
    if kind == "greeting":
        return (f"{hello} I'm MedResolve. Ask me a health question and I'll answer it using general medical references "
                f"and, in memory mode, your own health record. For example:\n{examples}")
    if kind == "thanks":
        return "You're welcome. Ask another health question any time."
    if kind == "about":
        return ("MedResolve is a research prototype that gives medical information, not a diagnosis or prescription. It "
                "answers your health questions using trusted references (MedlinePlus, WHO, FDA labels) and, in memory "
                "mode, your own records: conditions, medicines, allergies and test results. Every statement about you "
                "cites the record it comes from. It checks for emergency warning signs first. Try:\n" + examples)
    return (f"Could you tell me a bit more about \"{typed.strip()[:60]}\"? For example, what symptom you have, how long "
            "it has lasted, or what you would like to know.")


def resolve_followup(query: str, previous: Optional[str]):
    """(query to answer, previous question it continues or None). A message continues the previous question when
    it is short, names no symptom or covered condition of its own, and reads like a follow-up ("any medicines?",
    "is it serious?", "how long should I apply it?"). Only the patient's own words are combined: earlier answers
    are never fed back in, so every sentence of the new answer is still verified against fresh evidence."""
    q = (query or "").strip()
    prev = " ".join((previous or "").split())[:600]
    if not prev or not q or NEW_TOPIC_RE.search(q):
        return q, None
    words = q.split()
    if small_talk_kind(q):             # "hi", "thanks", "help": nothing to continue
        return q, None
    own_topic = (bool(understand(q).symptoms) or medicine_options.mentions_symptom(q)
                 or bool(_drug_terms(q)) or medicine_options.mentions_medicine(q) or bool(OWN_SUBJECT_RE.search(q)))
    # short messages, or up to 8 words opening like a follow-up; longer ones must point back ("it", "that rash")
    looks_followup = (len(words) <= 4 or (len(words) <= 8 and FOLLOWUP_START_RE.search(q))
                      or (len(words) <= 14 and FOLLOWUP_REF_RE.search(q)))
    if own_topic or not looks_followup:
        return q, None
    prev = prev if prev[-1:] in ".?!" else prev + "."
    return f"{prev} {q}", previous.strip()


def _personal_notes(action: str, result: Dict[str, Any], findings, no_known_history: bool, limit: int = 4) -> List[str]:
    """The record-based points of a memory answer, for the "For you specifically" box. Every note is either
    built from the record by rule (medicine options, findings) or a verified, cited patient sentence."""
    if no_known_history:
        return []
    if action == "GENERAL_OPTIONS":
        return list((result.get("medicine_options") or {}).get("personal", []))
    if action == "ABSTAIN_AND_NAVIGATE":
        return [f.description for f in findings if f.severity in ("HIGH", "MEDIUM")][:limit]
    if action == "EXPLAIN":
        claims = (result.get("verification") or {}).get("claims", [])
        notes = [BULLET_RE.sub("", c["text"]).strip() for c in claims
                 if c.get("permitted") and c.get("claim_type") == "PATIENT_SPECIFIC" and c.get("cited_evidence")]
        notes += [l.strip("- ").strip() for l in (result.get("verification") or {}).get("added_record_facts", [])]
        seen, out = set(), []
        for n in notes:
            if n and n not in seen:
                seen.add(n)
                out.append(n)
        return out[:limit] or ["None of your records was directly related to this question, so this answer is "
                               "the same general information anyone would get."]
    return []


def _normal_records_section(text: str) -> str:
    """Normal mode: replace (or add) the "What your records show" section with a fixed line saying the
    record was not read. Only answers written with section headings get it (not medicine options)."""
    if "## " not in text or text.lstrip().startswith("## General medicine options"):
        return text
    text = NORMAL_RECORDS_RE.sub("", text, count=1)
    for anchor in ("## General medical information", "## Uncertainties", "## Suggested next steps"):
        i = text.find(anchor)
        if i >= 0:
            return text[:i] + NORMAL_RECORDS_SECTION + text[i:]
    return text.rstrip() + "\n\n" + NORMAL_RECORDS_SECTION.rstrip()


ALLERGY_Q_RE = re.compile(r"\ballerg\w*", re.I)
MEDS_Q_RE = re.compile(r"\b(medicines?|medications?|meds|drugs?|tablets?|pills?)\b", re.I)


def _required_record_facts(query: str, qu, evidence: Dict[str, Dict[str, Any]], final_text: str) -> List[str]:
    """When the question asks about allergies or medicines, every allergy / current medication in the
    assembled evidence must reach the answer. Items the verified answer does not cite are added as
    deterministic, cited sentences built only from the records (no LLM text)."""
    groups = []
    if qu.intent == "allergy_check" or ALLERGY_Q_RE.search(query):
        groups.append(("allergy_history", "Allergies"))
    if qu.intent == "current_medications" or MEDS_Q_RE.search(query):
        groups.append(("medication_history/current_medications", "Current medicines"))
    out = []
    for leaf, label in groups:
        missing = [e for e in evidence.values() if e.get("leaf_path") == leaf and f"[{e['alias']}]" not in final_text]
        if missing:
            items = "; ".join(e["concept_display"] + (f" ({e['value_text'][:80]})" if e.get("value_text") else "")
                              + f" [{e['alias']}]" for e in missing)
            out.append(f"{label} in your records: {items}.")
    return out


def _record_today(mem: PatientMemory, patient) -> Optional[str]:
    """Reference date for reconciliation: the latest record date for date-shifted sources, else None (wall clock)."""
    if patient is None or patient.source not in DATE_SHIFTED_SOURCES:
        return None
    last = mem.records(limit=1)
    return last[0]["effective_start"][:10] if last and last[0].get("effective_start") else None


def _window_context(mem: PatientMemory, pid: str, retrieved: List[Dict[str, Any]], qu, n_series: int = 2):
    """Trend / comparison questions: on-demand 30/90/365-day summaries of the measurement series the
    retrieval returned (TA-RAG-style time slices). Derived, cited, never stored."""
    if (qu.temporal_relation != "trend" or MED_WORDS.search(qu.raw_query.lower())
            or not retrieved or retrieved[0]["leaf_path"] not in SERIES_LEAVES):
        return []
    slugs = []
    for r in retrieved:
        leaf = r["leaf_path"]
        if leaf in SERIES_LEAVES:
            slug = r["group_path"][len(leaf) + 1:]
            if slug not in slugs:
                slugs.append(slug)
        if len(slugs) == n_series:
            break
    out = []
    for slug in slugs:
        series = mem.records(groups=[f"laboratory_observations/laboratory_results/{slug}",
                                     f"laboratory_observations/vital_signs/{slug}"])
        out += window_summaries(pid, series)
    return out


def _diverse_refs(hits: List[Dict[str, Any]], k: int, per_path: int = 2) -> List[Dict[str, Any]]:
    """Keep rank order but take at most `per_path` passages from one subsection, so a question about
    symptoms AND prevention is not answered from one long subsection split into many passages."""
    out, seen = [], {}
    for h in hits:
        if seen.get(h["path"], 0) < per_path:
            out.append(h)
            seen[h["path"]] = seen.get(h["path"], 0) + 1
        if len(out) == k:
            break
    return out


def _drug_terms(query: str) -> List[str]:
    from backend.evidence_reconciliation.reconcile import DRUG_CLASSES
    q = query.lower()
    return sorted({m for ms in DRUG_CLASSES.values() for m in ms if re.search(r"\b" + m + r"\b", q)} |
                  {c for c in DRUG_CLASSES if re.search(r"\b" + c + r"\b", q)})


def _unknown_medications(query: str, known: List[str]) -> List[str]:
    """Medication names the patient refers to as their own ('my X') that are not in the record."""
    from backend.evidence_reconciliation.reconcile import DRUG_CLASSES
    names = {m for ms in DRUG_CLASSES.values() for m in ms} | {"metformin", "insulin", "warfarin", "levothyroxine",
                                                                "amlodipine", "metoprolol", "omeprazole", "prednisone"}
    out = []
    for n in names:
        if re.search(rf"\bmy {n}\b", query.lower()) and not any(n in k for k in known):
            out.append(n)
    return sorted(out)


def _ask_text(reason: str, qu, n_records: int) -> str:
    if n_records == 0:
        return ("## I need a bit more information\nYour MedResolve profile does not contain any medical history yet, "
                "so I cannot relate this question to your past conditions, medications or allergies.\n\n"
                "- Please add your previous conditions, current medications and allergies in your profile, or upload "
                "old medical records.\n- Then ask again and I will use them.")
    q = ["How long have you had this symptom?", "How severe is it (mild, moderate, severe)?",
         "Have you noticed any other symptoms with it?"]
    if "medication" in reason:
        q = ["Could you confirm the name and dose of the medication you mentioned?",
             "When did you start taking it?"]
    return "## Before I answer, a few questions\n" + reason + "\n\n" + "\n".join(f"- {x}" for x in q)


def _abstain_text(reason: str, findings, ctx) -> str:
    lines = ["## Please speak with a clinician about this", reason,
             "MedResolve does not make diagnostic or prescribing decisions and does not choose between conflicting records."]
    high = [f for f in findings if f.severity in ("HIGH", "MEDIUM")]
    if high:
        lines.append("\n**Issues found in your records:**")
        for f in high:
            lines.append(f"- {f.description}")
    lines.append("\nThe records related to your question are listed with this answer so you can show them to your "
                 "doctor or pharmacist. Do not start, stop or change any medication without professional advice.")
    return "\n".join(lines)


def _persist(s: Session, result: Dict[str, Any], cfg: PipelineConfig) -> Dict[str, Any]:
    if cfg.persist:
        s.add(Consultation(consultation_id=result["consultation_id"], patient_id=result["patient_id"],
                           query=result["query"], intake_json=json.dumps(result.get("intake") or {}),
                           action=result.get("action"), response_text=result.get("final_text"),
                           result_json=json.dumps(result, default=str), system_variant=result["variant"],
                           latency_s=(result.get("timings") or {}).get("total_s"), owner=cfg.owner))
        s.flush()
    return result
