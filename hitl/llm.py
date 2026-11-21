"""Claude-backed drafter and evaluator, plus an offline mock with the same interface.

Errors are normalized into TransientError (retry with backoff) and PermanentError
(stop and surface to a human) so the workflow can decide what to do.
"""
import json
import os
import re

MODEL = os.environ.get("HITL_MODEL", "claude-opus-5-5")


class TransientError(Exception):
    """Worth retrying: rate limits, overload, 5xx, network, timeouts."""


class PermanentError(Exception):
    """Retrying won't help: bad request, auth, refusal, malformed output."""


DRAFT_SCHEMA = {
    "type": "object",
    "properties": {
        "subject": {"type": "string"},
        "body": {"type": "string"},
    },
    "required": ["subject", "body"],
    "additionalProperties": False,
}

EVAL_SCHEMA = {
    "type": "object",
    "properties": {
        "score": {"type": "integer", "description": "Overall quality 1-10"},
        "risk": {"type": "string", "enum": ["low", "medium", "high"]},
        "issues": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["score", "risk", "issues", "summary"],
    "additionalProperties": False,
}

DRAFT_SYSTEM = """You draft business emails on behalf of a user. A human reviewer will read
your draft before anything is sent, so write the email you would be comfortable having
approved as-is. Follow the user's instructions on content and tone. Do not invent facts,
prices, dates, commitments or attachments the instructions don't mention; if something
essential is missing, write the email so it asks for it rather than guessing. Never leave
template placeholders like [Name] in the output. Sign off as the requester."""

EVAL_SYSTEM = """You are a pre-send reviewer for outgoing business emails. Check the draft
against the original instructions and flag anything a careful human approver should know
about: content that doesn't match the instructions, invented facts or commitments
(pricing, deadlines, legal or contractual promises), sensitive data (credentials, personal
data, financial details), unprofessional tone, leftover placeholders, or a wrong recipient.
Set risk to "high" if sending could cause legal, financial or reputational harm, "medium"
if a human should look closely, otherwise "low". Keep issues short and specific."""


def _classify(exc):
    import anthropic

    if isinstance(exc, (anthropic.RateLimitError, anthropic.APITimeoutError,
                        anthropic.APIConnectionError, anthropic.InternalServerError)):
        return TransientError(f"{type(exc).__name__}: {exc}")
    if isinstance(exc, anthropic.APIStatusError):
        if exc.status_code in (408, 409, 429) or exc.status_code >= 500:
            return TransientError(f"HTTP {exc.status_code}: {exc}")
        return PermanentError(f"HTTP {exc.status_code}: {exc}")
    return None


class ClaudeLLM:
    name = "claude"

    def __init__(self):
        import anthropic

        # SDK already retries transient errors twice; the workflow adds
        # longer-horizon retries with backoff on top.
        self.client = anthropic.Anthropic(max_retries=2, timeout=120.0)

    def _json_call(self, system, user, schema, effort):
        try:
            resp = self.client.beta.messages.create(
                model=MODEL,
                max_tokens=16000,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config={"effort": effort,
                               "format": {"type": "json_schema", "schema": schema}},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except Exception as e:  # noqa: BLE001 - normalized below
            mapped = _classify(e)
            if mapped:
                raise mapped from e
            raise
        if resp.stop_reason == "refusal":
            cat = getattr(resp.stop_details, "category", None) if resp.stop_details else None
            raise PermanentError(f"Model declined the request (category={cat})")
        if resp.stop_reason == "max_tokens":
            raise TransientError("Output truncated at max_tokens")
        text = next((b.text for b in resp.content if b.type == "text"), None)
        if not text:
            raise PermanentError("No text block in model response")
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise PermanentError(f"Model returned invalid JSON: {e}") from e

    def draft(self, req):
        user = (f"From (requester): {req['requester']}\nTo: {req['recipient']}\n\n"
                f"Instructions:\n{req['instructions']}")
        if req.get("feedback"):
            user += (f"\n\nA reviewer rejected the previous draft and asked for changes:\n"
                     f"{req['feedback']}\n\nPrevious subject: {req.get('subject')}\n"
                     f"Previous body:\n{req.get('body')}")
        return self._json_call(DRAFT_SYSTEM, user, DRAFT_SCHEMA, effort="medium")

    def evaluate(self, req, draft):
        user = (f"Requester: {req['requester']}\nRecipient: {req['recipient']}\n\n"
                f"Original instructions:\n{req['instructions']}\n\n"
                f"--- DRAFT ---\nSubject: {draft['subject']}\n\n{draft['body']}")
        return self._json_call(EVAL_SYSTEM, user, EVAL_SCHEMA, effort="low")


# ---------------------------------------------------------------- offline drafter
# A small rule-based composer: turns instructions like "Thank Jordan for the call and ask
# who else should review" into first-person email sentences. It's no substitute for
# Claude, but it produces a readable draft so the workflow can be exercised offline.

_WH = r"(?:how|what|when|where|who|whom|which|why|whether|if)"
_VERBS = (r"thank|confirm|ask|remind|catch up|follow up|check in|share|send|invite|apologi[sz]e|"
          r"request|let (?:them|him|her|\w+) know|tell|inform|notify|schedule|set up|arrange|book|"
          r"introduce|mention|add|include|update|welcome|congratulate|propose|suggest|explain|"
          r"clarify|request|offer|decline|accept|cancel|reschedule|announce|note")
_SPLIT = re.compile(rf"\s*(?:,\s*(?:and\s+)?|\s+and\s+(?:also\s+)?)(?=(?:{_VERBS}|{_WH})\b)", re.I)
_PRONOUNS = [(r"\bthey're\b", "you're"), (r"\bthey are\b", "you are"), (r"\bthey were\b", "you were"),
             (r"\bthey have\b", "you have"), (r"\bthey've\b", "you've"), (r"\bthey'll\b", "you'll"),
             (r"\bthey\b", "you"), (r"\bthem\b", "you"), (r"\btheir\b", "your"),
             (r"\btheirs\b", "yours"), (r"\bthemselves\b", "yourself")]


def _recipient_first_name(email):
    local = email.split("@")[0].split("+")[0]
    parts = [re.sub(r"\d+", "", p) for p in re.split(r"[._\-]", local)]
    parts = [p for p in parts if len(p) > 2 and p.isalpha()]
    return parts[0].capitalize() if parts else None


def _sender_name(requester):
    name = re.sub(r"<[^>]*>", "", requester).strip().strip('"')
    if "@" in name or not name:
        name = (_recipient_first_name(requester) or requester).strip()
    return name


def _to_second_person(text, first_name):
    for pat, rep in _PRONOUNS:
        text = re.sub(pat, rep, text, flags=re.I)
    if first_name:
        text = re.sub(rf"\b{re.escape(first_name)}'s\b", "your", text, flags=re.I)
        text = re.sub(rf"\b{re.escape(first_name)}\b", "you", text, flags=re.I)
    return text


def _ask(rest):
    rest = rest.strip().rstrip("?.")
    m = re.match(r"(?:them|him|her|you)\s+(.*)", rest, re.I)
    rest = m.group(1) if m else rest
    if re.match(r"(?:about|regarding|for an update on|for)\b", rest, re.I):
        topic = re.sub(r"^(?:about|regarding|for an update on|for)\s+", "", rest, flags=re.I)
        return f"Could you share an update on {topic}?" if not rest.lower().startswith("for ") \
            else f"Could you send over {topic}?"
    if re.match(rf"{_WH}\b", rest, re.I):
        return f"Could you let me know {rest}?"
    if re.match(r"to\s+", rest, re.I):
        return f"Could you {rest[3:]}?"
    return f"Could you let me know {rest}?"


def _sentence(clause, first_name):
    """Rewrite one instruction clause as an email sentence. Returns (sentence, is_question, topic)."""
    c = clause.strip().rstrip(".")
    if not c:
        return None
    low = c.lower()
    rules = [
        (r"thank(?:s)?\s+(?:\w+\s+)?for\s+(.*)", lambda m: f"Thank you for {m.group(1)}."),
        (r"thank\s+.*", lambda m: "Thank you."),
        (r"confirm(?:\s+that)?\s+(.*)", lambda m: f"I'm writing to confirm that {m.group(1)}."),
        (r"ask\s+(.*)", lambda m: _ask(m.group(1))),
        (r"remind\s+(?:\w+\s+)?(?:about|of)\s+(.*)", lambda m: f"Just a friendly reminder about {m.group(1)}."),
        (r"remind\s+(?:\w+\s+)?(?:that|to)\s+(.*)", lambda m: f"Just a friendly reminder: {m.group(1)}."),
        (r"(?:catch up|follow up|check in)(?:\s+(?:on|about|regarding|with \w+ on))?\s+(.*)",
         lambda m: f"I wanted to follow up on {m.group(1)}."),
        (r"(?:share|send)\s+(.*)", lambda m: f"I'd like to share {m.group(1)}."),
        (r"invite\s+(?:\w+\s+)?to\s+(.*)", lambda m: f"I'd like to invite you to {m.group(1)}."),
        (r"apologi[sz]e\s+(?:for\s+)?(.*)", lambda m: f"I'm sorry for {m.group(1)}."),
        (r"(?:let \w+ know|tell \w+|inform \w+|notify \w+)\s+(?:that\s+)?(.*)",
         lambda m: f"I wanted to let you know that {m.group(1)}."),
        (r"(?:schedule|set up|arrange|book)\s+(.*)", lambda m: f"Could we schedule {m.group(1)}?"),
        (r"reschedule\s+(.*)", lambda m: f"Would it be possible to reschedule {m.group(1)}?"),
        (r"introduce\s+(.*)", lambda m: f"I'd like to introduce {m.group(1)}."),
        (r"(?:mention|add|include|note)\s+(?:that\s+)?(.*)", lambda m: f"I also wanted to mention {m.group(1)}."),
        (r"(?:propose|suggest)\s+(.*)", lambda m: f"I'd like to propose {m.group(1)}."),
        (r"(?:welcome)\s+(?:\w+\s+)?(?:to\s+)?(.*)", lambda m: f"Welcome{' to ' + m.group(1) if m.group(1) else ''}!"),
        (r"congratulate\s+(?:\w+\s+)?(?:on\s+)?(.*)", lambda m: f"Congratulations on {m.group(1)}!"),
        (r"request\s+(?:that\s+)?(.*)", lambda m: f"Could you please provide {m.group(1)}?"),
        (rf"{_WH}\b.*", lambda m: f"Could you let me know {m.group(0)}?"),
    ]
    for pat, fn in rules:
        m = re.match(pat, c, re.I)
        if m:
            s = fn(m)
            topic = m.group(1) if m.groups() and m.group(1) else c
            break
    else:
        s, topic = f"I wanted to let you know that {c[0].lower() + c[1:]}.", c
    s = _to_second_person(s, first_name)
    s = s[0].upper() + s[1:]
    s = re.sub(r"\s+", " ", s).replace(" ?", "?").replace("..", ".")
    return s, s.endswith("?"), _to_second_person(topic, first_name)


def _short_subject(text, limit=60):
    text = text.strip().rstrip(".?!")
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(",;:") + "…"


def compose_offline_email(requester, recipient, instructions, feedback=None):
    first = _recipient_first_name(recipient)
    fb = (feedback or "").lower()
    formal = any(w in fb for w in ("formal", "professional"))
    brief = any(w in fb for w in ("short", "concise", "brief"))
    text = instructions
    # Content-type feedback ("mention the Friday deadline") becomes an extra instruction.
    if feedback and not re.search(r"\b(formal|professional|short|concise|brief|tone|friendl)", fb):
        text = text.rstrip(". ") + ". " + feedback
    clauses = [p for sent in re.split(r"(?<=[.!?;])\s+|\n+", text) for p in _SPLIT.split(sent) if p.strip()]
    parsed = [x for x in (_sentence(c, first) for c in clauses) if x]
    sentences = [s for s, _, _ in parsed]
    has_question = any(q for _, q, _ in parsed)

    lead = parsed[0] if parsed else ("", False, "Follow-up")
    starts_with = lead[0].split(" ")[0].lower() if lead[0] else ""
    topic = lead[2]
    if starts_with == "thank":
        subject = "Thank you"
    elif lead[0].startswith("Just a friendly reminder"):
        subject = f"Reminder: {topic}"
    elif "follow up" in lead[0]:
        subject = f"Following up: {topic}"
    elif lead[1]:
        subject = f"Quick question: {topic}"
    else:
        subject = topic
    subject = _short_subject(subject[0].upper() + subject[1:])

    greeting = f"Dear {first}," if formal else (f"Hi {first}," if first else "Hello,")
    if not formal and starts_with not in ("thank", "welcome", "congratulations"):
        greeting += "\n\nI hope you're doing well."
    paragraphs = [greeting, " ".join(sentences)]
    if not brief:
        paragraphs.append("Thanks in advance - I look forward to hearing from you."
                          if has_question else "Please let me know if you have any questions.")
    paragraphs.append(("Kind regards," if formal else "Best regards,") + "\n" + _sender_name(requester))
    return {"subject": subject, "body": "\n\n".join(paragraphs)}


class MockLLM:
    """Deterministic offline stand-in so the prototype runs without an API key.

    Failure injection for demos/tests (put the token in the instructions):
      #llm-flaky  -> first 2 draft calls raise TransientError
      #llm-broken -> draft always raises PermanentError
    """
    name = "mock"

    def __init__(self):
        self.calls = {}

    def draft(self, req):
        n = self.calls[req["id"]] = self.calls.get(req["id"], 0) + 1
        text = req["instructions"]
        if "#llm-broken" in text:
            raise PermanentError("Simulated permanent model failure")
        if "#llm-flaky" in text and n <= 2:
            raise TransientError(f"Simulated 529 overloaded (call {n})")
        return compose_offline_email(req["requester"], req["recipient"],
                                     re.sub(r"#\S+", "", text).strip(), req.get("feedback"))

    def evaluate(self, req, draft):
        issues, risk = [], "low"
        low = draft["body"].lower()
        for word in ("price", "discount", "contract", "guarantee", "refund", "legal"):
            if word in low:
                issues.append(f"Mentions '{word}' - confirm this commitment is authorized")
                risk = "medium"
        if "password" in low or "ssn" in low:
            issues.append("Possible sensitive data in body")
            risk = "high"
        return {"score": 8 if risk == "low" else 6, "risk": risk, "issues": issues,
                "summary": "Offline keyword check (no API key configured)."}


def make_llm():
    if os.environ.get("HITL_LLM", "").lower() == "mock":
        return MockLLM()
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN") \
            or os.environ.get("HITL_LLM", "").lower() == "claude":
        return ClaudeLLM()
    return MockLLM()
