"""Hide personal details (Microsoft Presidio, running on this computer).

Each email is filtered ONCE, when it arrives or is imported (backend/ingest.py):

  decide()       whether this email's details are hidden: the Always hide list beats everything, the Never hide list
                 needs every address on the email, otherwise the "Hide personal details" switch decides. Changing the
                 switch or the lists only affects emails stored after the change.
  mark_many()    makes the filtered copy that goes into filtered.sqlite (the only version the Database MCP can read):
                 each personal detail becomes a numbered marker for that email (<PERSON_1>, <EMAIL_ADDRESS_1>). The
                 marker key (marker -> real value) is kept in raw.sqlite, which the agents cannot reach.
  RunMap         one email's markers. The gatekeeper loads it from the stored key to put the real details back into
                 the draft before a person sees it, and to check that no real value is about to leave.
  filter_text()  one-way, un-numbered (<PERSON>): for notes a person types into memory.

No tool of this kind catches everything, so a person's approval stays the last check.
"""
from __future__ import annotations

import re
import threading

# What counts as a personal detail here. Dates are left alone on purpose (the agent needs them to plan meetings).
HIDE_KINDS = ["PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "IBAN_CODE", "CREDIT_CARD", "IP_ADDRESS", "US_SSN",
              "LOCATION"]
MIN_SCORE = 0.4
PLACEHOLDER = re.compile(r"<(?:%s)(?:_\d+)?>" % "|".join(HIDE_KINDS))
_SPACY_MODELS = ("en_core_web_lg", "en_core_web_md", "en_core_web_sm")   # the best one installed is used

_engine = None
_engine_model = ""
_load_lock = threading.Lock()
_run_lock = threading.Lock()   # spaCy pipelines are not safe to share between threads


def _load():
    global _engine, _engine_model
    with _load_lock:
        if _engine is None:
            import importlib.util
            import logging
            logging.getLogger("presidio-analyzer").setLevel(logging.ERROR)   # it warns about every unused label
            from presidio_analyzer import AnalyzerEngine
            from presidio_analyzer.nlp_engine import NlpEngineProvider
            from .model_setup import use_saved_spacy
            use_saved_spacy()                     # a model downloaded by the app lives in the data folder
            model = next((m for m in _SPACY_MODELS if importlib.util.find_spec(m)), None)
            if not model:
                raise RuntimeError("no spaCy language model is installed yet; approve its download on the Setup tab "
                                   "(or run python -m spacy download en_core_web_md)")
            nlp = NlpEngineProvider(nlp_configuration={
                "nlp_engine_name": "spacy", "models": [{"lang_code": "en", "model_name": model}]}).create_engine()
            _engine, _engine_model = AnalyzerEngine(nlp_engine=nlp, supported_languages=["en"]), model
        return _engine


def reset() -> None:
    """Forget the loaded filter, so a spaCy model installed while the app runs is picked up."""
    global _engine, _engine_model
    with _load_lock:
        _engine, _engine_model = None, ""


def _spans(text: str) -> list[tuple[int, int, str]]:
    """Personal details found in text as (start, end, kind): no overlaps, existing placeholders left alone."""
    if not text or not text.strip():
        return []
    engine = _load()
    with _run_lock:
        found = engine.analyze(text=text, language="en", entities=HIDE_KINDS, score_threshold=MIN_SCORE)
    return _resolve(text, found)


def _resolve(text: str, found) -> list[tuple[int, int, str]]:
    taken = [(m.start(), m.end()) for m in PLACEHOLDER.finditer(text)]
    out: list[tuple[int, int, str]] = []
    for r in sorted(found, key=lambda r: (-r.score, -(r.end - r.start), r.start)):
        if any(r.start < e and s < r.end for s, e in taken):
            continue
        taken.append((r.start, r.end))
        out.append((r.start, r.end, r.entity_type))
    return sorted(out)


def filter_text(text: str) -> tuple[str, int, list[str]]:
    """One-way: (text with <KIND> placeholders, how many details were replaced, which kinds)."""
    spans = _spans(text)
    for start, end, kind in reversed(spans):
        text = text[:start] + f"<{kind}>" + text[end:]
    return text, len(spans), sorted({k for _, _, k in spans})


def filter_many(texts: list[str], batch_size: int = 64) -> list[tuple[str, int, list[str]]]:
    """filter_text() over many texts at once (much faster for an import: the language model reads them in batches)."""
    from presidio_analyzer import BatchAnalyzerEngine
    engine = _load()
    with _run_lock:
        results = BatchAnalyzerEngine(engine).analyze_iterator(
            [t or "" for t in texts], language="en", batch_size=batch_size, entities=HIDE_KINDS,
            score_threshold=MIN_SCORE)
    out = []
    for text, found in zip(texts, results):
        text = text or ""
        spans = _resolve(text, found)
        for start, end, kind in reversed(spans):
            text = text[:start] + f"<{kind}>" + text[end:]
        out.append((text, len(spans), sorted({k for _, _, k in spans})))
    return out


class RunMap:
    """One email's markers, both ways. `known` holds details we already know are personal (the sender's name and
    address from the email's own headers), so they are caught even if the language model misses them."""

    def __init__(self, on: bool, known: dict[str, str] | None = None) -> None:
        self.on = on
        self.lock = threading.Lock()
        self.to_placeholder: dict[tuple[str, str], str] = {}
        self.to_value: dict[str, str] = {}
        self.counts: dict[str, int] = {}
        self.known = {v.strip(): k for v, k in (known or {}).items() if v and len(v.strip()) >= 3}

    @classmethod
    def from_key(cls, on: bool, key) -> "RunMap":
        """The map of a stored email, from its marker key: rows of (placeholder, value)."""
        m = cls(on)
        for ph, value in key:
            found = re.fullmatch(r"<([A-Z_]+)_(\d+)>", ph or "")
            if not found:
                continue
            kind, number = found.group(1), int(found.group(2))
            m.to_value[ph] = value
            m.to_placeholder[(kind, " ".join(value.split()).lower())] = ph
            m.counts[kind] = max(m.counts.get(kind, 0), number)
        return m

    def _placeholder(self, kind: str, value: str) -> str:
        key = (kind, " ".join(value.split()).lower())
        with self.lock:
            if key not in self.to_placeholder:
                self.counts[kind] = self.counts.get(kind, 0) + 1
                ph = f"<{kind}_{self.counts[kind]}>"
                self.to_placeholder[key] = ph
                self.to_value[ph] = value
            return self.to_placeholder[key]

    def mark(self, text: str, found=()) -> str:
        """Swaps personal details in `text` for this email's markers. `found` is what Presidio found in this same
        text; the known details (headers, and values this email already has a marker for) are matched as whole words
        and win where the two overlap."""
        if not self.on or not text:
            return text or ""
        with self.lock:
            known = dict(self.known)
            known.update({v.strip(): ph[1:].rsplit("_", 1)[0] for ph, v in self.to_value.items() if len(v.strip()) >= 3})
        spans: list[tuple[int, int, str]] = []
        taken = [(m.start(), m.end()) for m in PLACEHOLDER.finditer(text)]
        for value, kind in sorted(known.items(), key=lambda kv: -len(kv[0])):          # longest first
            # whole words only; names must match their capitals ("Will" the person, not "will" the verb)
            pattern = re.compile(r"(?<!\w)" + re.escape(value) + r"(?!\w)", 0 if kind == "PERSON" else re.IGNORECASE)
            for m in pattern.finditer(text):
                if not any(m.start() < e and s < m.end() for s, e in taken):
                    taken.append((m.start(), m.end()))
                    spans.append((m.start(), m.end(), kind))
        for r in sorted(found, key=lambda r: (-r.score, -(r.end - r.start), r.start)):
            if not any(r.start < e and s < r.end for s, e in taken):
                taken.append((r.start, r.end))
                spans.append((r.start, r.end, r.entity_type))
        for start, end, kind in sorted(spans, reverse=True):
            text = text[:start] + self._placeholder(kind, text[start:end]) + text[end:]
        return text

    def hide(self, text: str) -> str:
        """mark() with Presidio run on the text first (one text at a time; imports use mark_many)."""
        if not self.on or not text or not text.strip():
            return text
        engine = _load()
        with _run_lock:
            found = engine.analyze(text=text, language="en", entities=HIDE_KINDS, score_threshold=MIN_SCORE)
        return self.mark(text, found)

    def restore(self, text: str) -> str:
        if not text or not self.to_value:
            return text
        with self.lock:
            pairs = sorted(self.to_value.items(), key=lambda kv: -len(kv[0]))
        for ph, value in pairs:
            text = text.replace(ph, value)
        return text

    def leaks(self, text: str) -> list[str]:
        """Markers whose real value still appears in a text about to leave. Should always be empty: the email was
        filtered when it was stored. Only logged (a second, cheap look without the language model)."""
        if not self.on or not text:
            return []
        with self.lock:
            pairs = list(self.to_value.items())
        return [ph for ph, value in pairs if len(value) >= 3 and re.search(
            r"(?<!\w)" + re.escape(value) + r"(?!\w)", text, 0 if ph.startswith("<PERSON") else re.IGNORECASE)]

    def key(self) -> list[tuple[str, str, str]]:
        """(placeholder, real value, kind) for every marker: what is stored in raw.sqlite."""
        with self.lock:
            return [(ph, v, ph[1:].rsplit("_", 1)[0]) for ph, v in self.to_value.items()]

    @property
    def items(self) -> int:
        return len(self.to_value)

    @property
    def kinds(self) -> list[str]:
        return sorted(self.counts)


def first_name(name: str) -> str:
    """The sender's first name from a From header name: "Gerri Gosnell" or "Gosnell, Gerri" give "Gerri"."""
    name = (name or "").strip().strip('"')
    if not name or "@" in name:
        return ""
    if "," in name:
        name = name.split(",", 1)[1]
    first = (name.split() or [""])[0].strip(".")
    return first if len(first) >= 2 and first[0].isalpha() else ""


def known_from(name: str, address: str) -> dict[str, str]:
    """The personal details an email's own headers give away: the full name, each part of it, and the address."""
    known: dict[str, str] = {}
    name = " ".join((name or "").replace(",", " ").split())
    if name and "@" not in name:
        known[name] = "PERSON"
        for part in name.split():
            if len(part) >= 3 and part[0].isupper():
                known[part] = "PERSON"
    if address and "@" in address:
        known[address] = "EMAIL_ADDRESS"
    return known


# --- filtering an email once, when it is stored ---------------------------------------------------------------------
DEFAULT_RULES = {"enabled": True, "always": [], "never": []}
ADDRESS = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
TEXT_FIELDS = ("to", "subject", "body", "reply")     # read by Presidio (in batches)


def _on_list(addr: str, entries) -> bool:
    for x in entries or []:
        x = str(x).strip().lower()
        if x and (addr == x or (x.startswith("@") and addr.endswith(x))):
            return True
    return False


def decide(email: dict, rules: dict | None) -> dict:
    """Whether this email's details are hidden, and why. The Always hide list beats everything; the Never hide list
    needs every address on the email; otherwise the switch decides."""
    r = {**DEFAULT_RULES, **(rules or {})}
    addrs = sorted({a.lower() for a in ADDRESS.findall(f"{email.get('from_addr', '')} {email.get('to', '')}")})
    hit = next((a for a in addrs if _on_list(a, r.get("always"))), None)
    if hit:
        return {"on": True, "why": f"{hit} is on the Always hide list"}
    if addrs and all(_on_list(a, r.get("never")) for a in addrs):
        return {"on": False, "why": "everyone on it is on the Never hide list"}
    on = bool(r.get("enabled"))
    return {"on": on, "why": "the switch was " + ("on" if on else "off") + " when it was stored"}


def _analyze_many(texts: list[str], batch_size: int = 64) -> list:
    from presidio_analyzer import BatchAnalyzerEngine
    engine = _load()
    with _run_lock:
        return list(BatchAnalyzerEngine(engine).analyze_iterator(
            [t or "" for t in texts], language="en", batch_size=batch_size, entities=HIDE_KINDS,
            score_threshold=MIN_SCORE))


def mark_many(emails: list[dict], rules: dict | None) -> list[dict]:
    """Filters each email once. In: dicts with from_name, from_addr, to, subject, body, reply and attachments (each
    {name, type, size}). Out, per email: {"on", "why", "fields": the filtered copy of those fields, "key": [(marker,
    value, kind)], "items", "kinds"}. One set of markers per email, shared by its headers, subject, body and reply."""
    out: list[dict] = [{} for _ in emails]
    todo = []
    for i, e in enumerate(emails):
        decision = decide(e, rules)
        if not decision["on"]:
            out[i] = {**decision, "items": 0, "kinds": [], "key": [],
                      "fields": {f: e.get(f) or "" for f in ("from_name", "from_addr", *TEXT_FIELDS)}
                      | {"attachments": list(e.get("attachments") or []),
                         "from_first": first_name(e.get("from_name") or "")}}
        else:
            out[i] = decision
            todo.append(i)
    found = _analyze_many([emails[i].get(f) or "" for i in todo for f in TEXT_FIELDS]) if todo else []
    for n, i in enumerate(todo):
        e = emails[i]
        m = RunMap(True, known_from(e.get("from_name", ""), e.get("from_addr", "")))
        fields = {"from_name": m.mark(e.get("from_name") or ""), "from_addr": m.mark(e.get("from_addr") or "")}
        first = first_name(e.get("from_name") or "")    # its own marker, so a reply can greet "Hi <PERSON_2>,"
        fields["from_first"] = m._placeholder("PERSON", first) if first else ""
        for j, f in enumerate(TEXT_FIELDS):
            fields[f] = m.mark(e.get(f) or "", found[n * len(TEXT_FIELDS) + j])
        fields["attachments"] = [dict(a, name=m.mark(str(a.get("name", "")))) for a in e.get("attachments") or []]
        out[i].update(fields=fields, key=m.key(), items=m.items, kinds=m.kinds)
    return out


def check() -> tuple[bool, str]:
    """For the Setup tab's Test button."""
    sample = "Please call Maria Camilleri on +356 2123 4567 or write to maria.camilleri@example.com."
    try:
        hidden, n, kinds = filter_text(sample)
    except Exception as exc:
        return False, f"Presidio could not load on this computer: {exc}"
    if "maria.camilleri@example.com" in hidden or n < 2:
        return False, f"Presidio loaded but missed details in the test sentence: “{hidden}”"
    return True, (f"Presidio runs on this computer ({_engine_model}). Test sentence became: “{hidden}” "
                  f"({n} details hidden: {', '.join(kinds)}).")
