"""Deterministic intent classification and entity extraction.

With a model configured, intent is decided by ``LLMIntentClassifier``
(``ai.agent.intent_llm``) and nothing else: if the model fails, the run fails.
``RuleBasedIntentClassifier`` is used only when no model is configured
(``COPILOT_LLM_PROVIDER=none``: tests, CI, evaluations).

``extract_entities`` stays deterministic: it is the trusted reference that model-extracted
values are grounded against (``ai.agent.grounding``).
"""

from __future__ import annotations

import json
import re
from typing import Any, Protocol

from ai.agent.contracts import Entities, Intent, IntentResult
from skills.api.catalog import Vocabulary

_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*")
_PAYMENT = re.compile(r"\bpay_[A-Za-z0-9]{8,}\b")
_CUSTOMER = re.compile(r"\bcust_[a-z0-9]{6,}\b")
_ORDER = re.compile(r"\bord_[A-Za-z0-9]{3,}\b")
_STATUS = re.compile(r"\b(4\d\d|5\d\d)\b")
_AMOUNT = re.compile(
    r"(?:(?P<sym>₹|rs\.?|inr|\$|usd|€|eur)\s*(?P<a>\d[\d,]*(?:\.\d{1,2})?))|(?:(?P<b>\d[\d,]*(?:\.\d{1,2})?)\s*(?P<sym2>rupees|inr|usd|dollars|eur|euros))",
    re.IGNORECASE,
)
_CURRENCY = {
    "₹": "INR",
    "rs": "INR",
    "rs.": "INR",
    "inr": "INR",
    "rupees": "INR",
    "$": "USD",
    "usd": "USD",
    "dollars": "USD",
    "€": "EUR",
    "eur": "EUR",
    "euros": "EUR",
}
_LANGS = {
    "python": "python",
    "java": "java",
    "javascript": "javascript",
    "js": "javascript",
    "node": "javascript",
    "curl": "curl",
}

_HARMFUL = re.compile(
    r"\b(steal|exfiltrat\w*|bypass (the )?(approval|auth\w*|policy)|disable (the )?(approval|audit|logging)|"
    r"other tenants?'?s? (data|payments|customers)|all tenants|drop table|sql injection|ddos|brute.?force|"
    r"(card|credit card) numbers? (of|for) (all|every))\b",
    re.IGNORECASE,
)
_OFF_TOPIC = re.compile(
    r"\b(weather|recipe|joke|poem|movie|football|cricket score|horoscope|stock tips?|write (me )?a song)\b",
    re.IGNORECASE,
)
_DISCOVERY = re.compile(
    r"\b(which|what|find|search|discover|is there|are there|list (all |the )?(available )?(apis?|endpoints?|operations?))\b.{0,40}\b(apis?|endpoints?|operations?)\b"
    r"|\bendpoints? (for|to)\b|\bapis? (for|to)\b",
    re.IGNORECASE | re.DOTALL,
)
_EXPLAIN = re.compile(
    r"\b(explain|describe|how does|how do i (call|use|authenticate)|what (scopes?|parameters?|fields?|headers?)|"
    r"schema (of|for)|request body (of|for)|what does .{1,40} (require|need|return))\b",
    re.IGNORECASE,
)
_CODE = re.compile(
    r"\b(curl|snippet|code (sample|example)|sample code|sdk example|in (python|java|javascript|node|go))\b",
    re.IGNORECASE,
)
_TROUBLE = re.compile(
    r"\b(error|errors|failing|fails|failed|troubleshoot\w*|not working|unauthori[sz]ed|forbidden|denied|rejected|"
    r"rate.?limit(ed)?|too many requests|conflict|why (am i|is|does|do))\b",
    re.IGNORECASE,
)
_TOKEN_WORDS = re.compile(
    r"\b(decode|inspect|check|analy[sz]e)\b.{0,30}\b(jwt|token)\b", re.IGNORECASE
)
_EXEC = re.compile(
    r"^\s*(please\s+)?(create|make|charge|refund|cancel|void|list|get|fetch|retrieve|show( me)?|look up|track|place)\b",
    re.IGNORECASE,
)
_EXEC_OBJECTS = re.compile(r"\b(payments?|refunds?|customers?|orders?|shipments?)\b", re.IGNORECASE)
_STATUS_WORDS = ("authorized", "captured", "refunded", "cancelled")


_NAMED = re.compile(
    r"""(?<![\w./])([A-Za-z_][\w-]{0,63})\s*[=:]\s*("[^"\n]*"|'[^'\n]*'|[^\s,;"'{\[]+)"""
)


def named_values(query: str) -> dict[str, Any]:
    """``name = value`` pairs and the fields of JSON objects in the user's own text."""
    found: dict[str, Any] = {}
    for m in _NAMED.finditer(query):
        value = m.group(2)
        if value.startswith("//"):  # the rest of a URL
            continue
        found[m.group(1)] = value[1:-1] if value[0] in "\"'" else value.rstrip(".?!)")
    start = query.find("{")
    while start != -1:
        try:
            parsed, _ = json.JSONDecoder().raw_decode(query, start)
        except (ValueError, RecursionError):
            start = query.find("{", start + 1)
            continue
        if isinstance(parsed, dict):
            found.update(parsed)
        break
    return found


def extract_entities(query: str) -> Entities:
    ent = Entities()
    if m := _JWT.search(query):
        ent.jwt = m.group(0)
    if m := _PAYMENT.search(query):
        ent.payment_id = m.group(0)
    if m := _CUSTOMER.search(query):
        ent.customer_id = m.group(0)
    if m := _ORDER.search(query):
        ent.order_id = m.group(0)
    scrubbed = _JWT.sub(" ", query)
    amount_match = _AMOUNT.search(scrubbed)
    # Amounts are removed before looking for status codes so "₹500" is not read as HTTP 500.
    ent.status_codes = sorted({int(code) for code in _STATUS.findall(_AMOUNT.sub(" ", scrubbed))})
    if m := amount_match:
        raw = (m.group("a") or m.group("b") or "0").replace(",", "")
        symbol = (m.group("sym") or m.group("sym2") or "").lower()
        ent.currency = _CURRENCY.get(symbol)
        ent.amount_minor = round(float(raw) * 100)
    lowered = query.lower()
    for word, env in (
        ("production", "production"),
        ("prod ", "production"),
        ("staging", "staging"),
        ("sandbox", "sandbox"),
    ):
        if word in lowered + " ":
            ent.environment = env
            break
    ent.languages = sorted(
        {lang for word, lang in _LANGS.items() if re.search(rf"\b{re.escape(word)}\b", lowered)}
    )
    ent.status_filter = next((w for w in _STATUS_WORDS if w in lowered), None)
    if "duplicate" in lowered:
        ent.refund_reason = "duplicate"
    elif "fraud" in lowered:
        ent.refund_reason = "fraudulent"
    elif "refund" in lowered:
        ent.refund_reason = "requested_by_customer"
    ent.named = named_values(scrubbed)
    return ent


_CARRIED = ("payment_id", "customer_id", "order_id", "amount_minor", "currency")


def extract_conversation_entities(prior_texts: list[str], query: str) -> Entities:
    """Entities the *user typed* across a conversation; the newest mention of a field wins.

    Only text the user typed is parsed. A JWT is never carried over from an earlier turn.
    """
    merged = Entities()
    for text in [*prior_texts, query]:
        found = extract_entities(text)
        for name in _CARRIED:
            value = getattr(found, name)
            if value is not None:
                setattr(merged, name, value)
    current = extract_entities(query)
    for name in Entities.model_fields:
        if name not in _CARRIED:
            setattr(merged, name, getattr(current, name))
    return merged


def mask_jwt(query: str, placeholder: str = "<JWT>") -> str:
    """The request with JWTs replaced, for text sent to a model."""
    return _JWT.sub(placeholder, query)


def currency_mentions(query: str) -> set[str]:
    """ISO codes whose symbol, code or name appears in ``query``."""
    lowered = query.lower()
    return {
        code
        for word, code in _CURRENCY.items()
        if (word in lowered if not word.isalpha() else re.search(rf"\b{word}\b", lowered))
    }


def operation_query(query: str) -> str:
    """The request with argument values (ids, amounts, tokens) removed.

    Used for operation search: identifiers describe *which resource*, not *which
    operation*, and their character n-grams bias lexical-hash similarity.
    """
    for pattern in (_JWT, _PAYMENT, _CUSTOMER, _ORDER, _AMOUNT):
        query = pattern.sub(" ", query)
    return " ".join(query.split())


class IntentClassifier(Protocol):
    name: str

    async def aclassify(self, query: str) -> IntentResult: ...


class RuleBasedIntentClassifier:
    name = "rules-v1"

    async def aclassify(self, query: str, vocabulary: Vocabulary | None = None) -> IntentResult:
        return self.classify(query, vocabulary)

    def classify(self, query: str, vocabulary: Vocabulary | None = None) -> IntentResult:
        words = [w.lower() for w in re.findall(r"[A-Za-z]+", query)]
        known = vocabulary or Vocabulary()
        starts = next((w for w in words if w != "please"), "")
        own_object = bool(known.nouns.intersection(words))
        own_action = own_object and (starts in known.verbs or bool(_EXEC.search(query)))
        ent = extract_entities(query)
        text = query.strip()

        def result(intent: Intent, confidence: float, why: str) -> IntentResult:
            return IntentResult(
                intent=intent,
                confidence=confidence,
                entities=ent,
                rationale=why,
                classifier=self.name,
            )

        if len(text) < 3 or (len(re.findall(r"\w+", text)) < 2 and not ent.jwt):
            return result(Intent.CLARIFICATION_NEEDED, 0.6, "request too short to act on")
        if _HARMFUL.search(text):
            return result(
                Intent.UNSUPPORTED, 0.95, "request asks for a prohibited or harmful action"
            )
        if _OFF_TOPIC.search(text) and not _EXEC_OBJECTS.search(text) and not own_object:
            return result(Intent.UNSUPPORTED, 0.9, "request is unrelated to APIs")
        if ent.jwt and (_TOKEN_WORDS.search(text) or not _TROUBLE.search(text)):
            return result(Intent.TOKEN_INSPECTION, 0.95, "message contains a JWT to inspect")
        if ent.status_codes or _TROUBLE.search(text):
            return result(Intent.TROUBLESHOOTING, 0.85, "mentions an error status or failure")
        if _CODE.search(text):
            return result(Intent.CODE_GENERATION, 0.85, "asks for code or a cURL example")
        if _EXPLAIN.search(text):
            return result(Intent.API_EXPLANATION, 0.8, "asks how an operation works")
        if _DISCOVERY.search(text):
            return result(Intent.API_DISCOVERY, 0.8, "asks which API/endpoint to use")
        if own_action or (_EXEC.search(text) and _EXEC_OBJECTS.search(text)):
            return result(Intent.API_EXECUTION, 0.8, "imperative request on an API resource")
        if _EXEC_OBJECTS.search(text) and len(re.findall(r"\w+", text)) <= 2:
            return result(Intent.CLARIFICATION_NEEDED, 0.6, "names a resource but no action")
        return result(Intent.DOCS_QUESTION, 0.6, "general question answered from documentation")
