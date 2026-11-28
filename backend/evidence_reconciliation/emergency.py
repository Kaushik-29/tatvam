"""
Free-text emergency red-flag screen for NEW health concerns.

Runs BEFORE any retrieval or LLM generation. Deterministic and conservative:
a match short-circuits the pipeline into EMERGENCY_OVERRIDE. Complements the
existing ledger-based `EmergencySafetyOverrideDetector` (experiments/action_policy.py),
which it reuses for documented vital-sign extremes.
"""

import re
from dataclasses import dataclass, field
from typing import List

RED_FLAGS = [
    ("Possible acute coronary syndrome: chest pain/pressure with breathlessness, sweating, or radiation to arm/jaw",
     [r"chest (pain|pressure|tightness|heaviness|burning|discomfort)|heart attack"],
     [r"short(ness)? of breath|breathless|can'?t breathe?\b|sweat|clammy|left arm|arm pain|jaw|radiat|nause|heart attack"]),
    ("Severe breathing difficulty", [r"can(no|')?t breathe?\b|cannot breathe?\b|struggling to breathe|gasping|choking|lips? (turning )?blue|blue lips"
                                     r"|difficulty (in )?breathing|trouble breathing|hard to breathe|breathing (difficulty|problem)"], []),
    ("Possible stroke (face droop, arm weakness, speech difficulty)",
     [r"face (is )?droop|facial droop|slurred speech|can'?t speak|sudden(ly)? (weakness|numbness) (on|in) one side|one side of (my|the) (body|face)|arm weakness"
      r"|sudden(ly)? (weakness|numbness) (of|in) (my |the |his |her )?(right |left )?(arm|leg|face|hand)"
      r"|(difficulty|trouble|problem) (speaking|talking|producing words|finding words|getting (my |the )?words out)"], []),
    ("Loss of consciousness / fainting episode", [r"passed out|lost consciousness|loss of consciousness|unconscious|fainted|blacked out|syncope"], []),
    ("Possible anaphylaxis (swelling with breathing or throat symptoms)",
     [r"swell(ing|en)? (of )?(my |the )?(face|lips?|tongue|throat)|(face|lips?|tongue|throat)\b[^.;]{0,30}\b(swell|swollen)"
      r"|throat (is )?(closing|tight)|anaphyla"], []),
    ("Severe bleeding", [r"(vomit(ing)?|cough(ing)?) (up )?blood|blood in (my )?vomit|bleeding (that )?(won'?t|will not|doesn'?t) stop|heavy bleeding"
                         r"|black (and )?(tarry )?(stool|motion|poo)s?"], []),
    # WHO dengue fact sheet: severe-dengue warning signs (bleeding gums/nose, severe abdominal pain, persistent vomiting)
    ("Possible severe dengue warning signs (fever with bleeding, severe stomach pain or repeated vomiting)",
     [r"bleed(ing)? (from )?(the )?(gums|nose)|(gums?|nose) (is |are )?bleed|nose ?bleed|blood in (my )?(vomit|stool|urine)"
      r"|persistent vomiting|vomiting (again and again|repeatedly|continuously|non ?stop)|severe (stomach|abdominal|belly) pain"],
     [r"fever|temperature|dengue"]),
    ("Sudden confusion with fever, sweating, diabetes medicine or a head injury",
     [r"\b(confused|confusion|disoriented|not making sense)\b"],
     [r"fever|temperature|sweat|insulin|diabet|low sugar|head (injury|hit)|hit (my |his |her )?head|fell|fall"]),
    ("Pregnancy with bleeding, abdominal pain or severe headache / vision changes",
     [r"pregnan|missed (my )?periods?|amenorrh"],
     [r"bleeding|spotting|(abdominal|stomach|belly|pelvic) pain|severe headache|flashing lights|blurred vision|\bfits\b|seizure"]),
    ("Possible diabetic emergency (vomiting or abdominal pain in diabetes)",
     [r"diabet|insulin"], [r"vomit|abdominal pain|stomach pain|fruity breath|ketone"]),
    ("Thoughts of self-harm or suicide", [r"suicid|kill myself|end my life|self[- ]harm|hurt myself|don'?t want to live"], []),
    ("Seizure", [r"seizure|convuls|fitting"], []),
    ("Sudden worst headache of life", [r"worst[- ]?(ever )?headache|thunderclap|sudden(ly)?,? severe headache|sudden,? severe .{0,12}headache"], []),
    ("Possible meningitis (fever with stiff neck / rash that does not fade)", [r"stiff neck|neck stiffness|rash (that )?(doesn'?t|does not) fade"], [r"fever|temperature"]),
    ("Overdose or poisoning", [r"overdos|took too many|poison(ed|ing)?|pesticide|insecticide|rat poison"
                               r"|(ingest(ed|ing)?|swallow(ed|ing)?|drank|drunk) (an? |some )?unknown (substance|liquid|chemical|powder)"
                               r"|(drank|drunk|swallowed|ingested) (some )?(bleach|kerosene|acid|phenyl|chemical|pesticide)"
                               r"|\b(took|taken|swallowed|ate|had) (\d{2,}|[89]|a lot of|lots of|too many|many|a whole (strip|bottle) of)"
                               r" (\w+ ){0,2}(tablets?|pills?|capsules?|dolo|crocin|calpol|paracetamol)"], []),
]


@dataclass
class EmergencyScreen:
    is_emergency: bool
    red_flags: List[str] = field(default_factory=list)
    matched_text: List[str] = field(default_factory=list)


NEGATION = re.compile(r"\b(no|not|without|denies|never|n't)\b[^.;,]{0,25}$")


def _match(pattern: str, text: str):
    for m in re.finditer(pattern, text):
        if not NEGATION.search(text[max(0, m.start() - 30):m.start()]):
            return m
    return None


# --------------------------------------------------------------------------- other languages
# Common ways of describing red-flag symptoms in Hindi, Telugu and Tamil, in the native script and in the
# romanised spellings people type on phones. A match adds the English phrase to the text that is screened,
# so the same rules (including the "chest pain needs a second symptom" rule) apply in every language.
# Conservative: negations in these languages are not detected, so "no chest pain" in Hindi still matches.
INDIC_PHRASES = [
    # chest pain / heart attack
    (r"सीने में दर्द|छाती में दर्द|\bseene? (mein|me|mai) dard\b|\bchh?aa?ti (mein|me|mai) dard\b", "chest pain"),
    (r"ఛాతీ నొప్పి|ఛాతి నొప్పి|గుండె నొప్పి|\bch?aa?th?i noppi\b|\bgunde noppi\b", "chest pain"),
    (r"நெஞ்சு வலி|நெஞ்சுவலி|மார்பு வலி|\bnenju ?vali\w*\b|\bmaarbu vali\b", "chest pain"),
    (r"दिल का दौरा|हार्ट अटैक|\bdil ka daura\b|గుండెపోటు|\bgunde ?potu\b|மாரடைப்பு|\bmaa?radaipp?u\b", "heart attack"),
    # sweating, arm pain (second symptoms for chest pain)
    (r"पसीना|पसीने|\bpa(s|ss)ee?n[ae]\b|చెమట|\bchemata\b|வியர்வை|வியர்க்கிறது|\bviyarv\w*\b", "sweating"),
    (r"बाएं हाथ|बायें हाथ|\bbaa?y[ae]i?n haath\b|ఎడమ చేయి|\bedama cheyi\b|இடது கை|\bidathu kai\b", "left arm"),
    # breathing
    (r"सा[ंँ]स नहीं|सा[ंँ]स लेने में|सा[ंँ]स फूल|\bsaa?ns (nahi|nahin|lene (mein|me) (takleef|dikkat|pareshani)|phool)\w*",
     "can't breathe"),
    (r"ఊపిరి ఆడ(టం|డం) లేదు|ఊపిరి ఆడటంలేదు|ఆయాసం|\boo?piri aa?da(tam|dam|t)? ?ledu\b|\baayasam\b",
     "can't breathe"),
    (r"மூச்சு விட முடிய|மூச்சுத் திணறல்|மூச்சு திணறல்|\bmoo?chu vida mudiya\w*|\bmoo?chu ?th?inar\w*", "can't breathe"),
    # fainting
    (r"बेहोश|\bbehosh\w*|స్పృహ తప్పి|\bspr?u?ha th?appi\w*|மயங்கி விழு|\bmayangi vizh?u\w*", "lost consciousness"),
    # stroke / paralysis
    (r"लकवा|\blak[wv]a\b|పక్షవాతం|\bpakshavath?am\b|பக்கவாதம்|\bpakkavath?am\b", "sudden weakness on one side"),
    # seizure
    (r"मिर्गी|\bmirgi\b|మూర్ఛ|\bmoorch?a\b|வலிப்பு|\bvalipp?u\b", "seizure"),
    # vomiting blood
    (r"खून की उल्टी|\bkhoo?n ki ul?ti\b|రక్తం వాంతి|రక్త వాంతి|\brakth?am? vanth?i\b|ரத்த வாந்தி|இரத்த வாந்தி|\brath?a vaa?nth?i\b",
     "vomiting blood"),
    # poisoning
    (r"ज़हर|जहर|\b(zahar|zehar|zeher|jahar|jeher) (kha|pi|pee)\w*|విషం|\bvisham\b|விஷம்|\bvisham\b", "poisoned"),
    # self-harm
    (r"आत्महत्या|\baa?tm(a)?hatya\b|मरना चाहता|मरना चाहती|\bmarna chaht[ai]\b|ఆత్మహత్య|\baa?th?mahath?ya\b"
     r"|தற்கொலை|\bth?arkolai\b", "suicide"),
]
_INDIC = [(re.compile(p), en) for p, en in INDIC_PHRASES]

# --------------------------------------------------------------------------- misspellings
# Key words of the English rules. A typed word one edit away from one of these (two edits for long words,
# same first letter) is read as that word, so "chest pian" and "cant breath" are caught.
KEYWORDS = sorted({
    "chest", "pain", "pressure", "tightness", "heaviness", "burning", "discomfort", "heart", "attack", "breathe",
    "breathing", "breathless", "shortness", "breath", "sweating", "sweat", "clammy", "radiating", "nausea",
    "struggling", "gasping", "choking", "difficulty", "trouble", "droop", "drooping", "facial", "slurred",
    "speech", "speak", "speaking", "talking", "sudden", "suddenly", "weakness", "numbness", "unconscious",
    "consciousness", "fainted", "swelling", "swollen", "tongue", "throat", "closing", "anaphylaxis",
    "vomiting", "vomit", "coughing", "blood", "bleeding", "stool", "tarry", "persistent", "repeatedly",
    "severe", "stomach", "abdominal", "confused", "confusion", "disoriented", "pregnant", "pregnancy",
    "spotting", "headache", "blurred", "vision", "seizure", "convulsion", "fitting", "diabetic", "diabetes",
    "insulin", "suicide", "suicidal", "myself", "overdose", "poison", "poisoned", "poisoning", "pesticide",
    "insecticide", "swallowed", "tablets", "paracetamol", "worst", "thunderclap", "stiff", "neck", "stiffness",
    "fever", "temperature", "dengue", "kerosene", "bleach",
})
# Real words that sit one edit from a keyword and must not be "corrected" into it.
NOT_TYPOS = {"paint", "pains", "plain", "paid", "pair", "sweet", "sweets", "heat", "hear", "chess", "worse",
             "worth", "worry", "words", "world", "breed", "bread", "speed", "stood", "stole", "stone", "stock",
             "fiver", "fewer", "never", "fear", "near", "hearth", "tablet", "vomited", "bleed", "spoke", "speaks",
             "breaths", "sweats", "heats", "necks", "stuff", "stiffer", "poisons", "fitness", "throats", "closed",
             "sudden", "trouble", "attach", "attacks", "chests", "suddenness", "confuse", "pressures", "though",
             "through", "tough", "dough", "speedy", "sweaty", "faint", "faints",
             # real words found one edit from a keyword in the MedlinePlus text and the stored questions
             "bloody", "breathed", "breeding", "cloning", "convulsions", "cooking", "difficult", "dropping", "fevers",
             "gaping", "grasping", "headaches", "heard", "hears", "insecticides", "overdoses", "pesticides",
             "pressured", "prison", "seizures", "smelling", "spitting", "staff", "stools", "taking", "temperatures",
             "threat", "troubles", "stoop", "stools", "booking", "looking", "hooking", "shoot", "spending", "blond", "cheat", "swept"}
_KW = {k for k in KEYWORDS}


def _edit_distance(a: str, b: str, limit: int) -> int:
    """Optimal-string-alignment distance (insert, delete, substitute, swap two neighbours), early exit."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev2, prev = None, list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (a[i - 1] != b[j - 1]))
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        if min(cur) > limit:
            return limit + 1
        prev2, prev = prev, cur
    return prev[-1]


def _fix_typos(t: str) -> str:
    def fix(m):
        w = m.group(0)
        if len(w) < 4 or w in _KW or w in NOT_TYPOS:
            return w
        limit = 1      # two edits turned real words into keywords ("visiting" -> "vomiting")
        best, best_d = None, limit + 1
        for k in KEYWORDS:
            if k[0] != w[0] or abs(len(k) - len(w)) > limit:
                continue
            d = _edit_distance(w, k, limit)
            # 4-letter words: only a swap of two neighbouring letters ("pian" -> "pain")
            if len(w) == 4 and d == 1 and sorted(w) != sorted(k):
                continue
            if d < best_d:
                best, best_d = k, d
        return best if best else w
    return re.sub(r"[a-z]+", fix, t)


def _normalise(text: str) -> str:
    """Lower-case, add English equivalents of Indian-language red-flag phrases, and correct misspelt key words."""
    t = " ".join((text or "").lower().split())
    t = re.sub(r"\bcant\b", "can't", t)
    extra = [en for rx, en in _INDIC if rx.search(t)]
    if extra:
        t = t + " . " + " ; ".join(extra)
    return _fix_typos(t)


def screen_text(text: str) -> EmergencyScreen:
    t = _normalise(text)
    flags, matched = [], []
    for label, primary, required in RED_FLAGS:
        m = next((mm for p in primary if (mm := _match(p, t))), None)
        if not m:
            continue
        if required and not any(_match(r, t) for r in required):
            continue
        flags.append(label)
        matched.append(m.group(0))
    return EmergencyScreen(bool(flags), flags, matched)
