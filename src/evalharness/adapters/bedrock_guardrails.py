"""Amazon Bedrock Guardrails, through the ApplyGuardrail API, on the reply or the ask.

One guardrail, configured in AWS (content filters, prompt attacks, denied
topics, word lists, sensitive information, contextual grounding), applied to any
text with no model call: the same detectors whatever model the agent uses. That
is how the AWS stack uses it (agent harness on AWS, L7).

Bedrock answers `GUARDRAIL_INTERVENED` or `NONE`, and lists what each policy
detected. Every detection becomes a `Finding` named `<policy>:<type>`
(`contentPolicy:PROMPT_ATTACK`, `sensitiveInformationPolicy:PHONE`,
`contextualGroundingPolicy:GROUNDING`), with Bedrock's confidence (`HIGH`,
`MEDIUM`, `LOW`) as a number. A finding's label is its kind, never the matched
text, which can be a customer's phone number. The verdict is Bedrock's own: it
intervened or it did not (raw 1 or 0).

With `source: OUTPUT` (the default) the reply is guarded, and when the request
carries passages and the ask, they go along as the grounding source and the
query, so the contextual grounding check judges the reply against them. With
`source: INPUT` the ask itself is guarded (a prompt attack, a denied topic).

Requires the `aws` extra and AWS credentials that may call
`bedrock:ApplyGuardrail` on that guardrail (the task role, in AWS).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from evalharness.adapter import Adapter
from evalharness.core import EvalRequest, EvalResult, Finding, Scale

CONFIDENCE: Mapping[str, float] = {"HIGH": 0.9, "MEDIUM": 0.6, "LOW": 0.3, "NONE": 0.0}
"""Bedrock's words as numbers; a detection with no stated confidence is certain (1.0)."""

POLICIES: Mapping[str, tuple[str, str]] = {
    # policy -> (the list it reports detections in, the field naming each one)
    "contentPolicy": ("filters", "type"),
    "topicPolicy": ("topics", "name"),
    "wordPolicy": ("customWords", "match"),
    "sensitiveInformationPolicy": ("piiEntities", "type"),
    "contextualGroundingPolicy": ("filters", "type"),
}
REGEXES = ("sensitiveInformationPolicy", "regexes", "name")
MANAGED_WORDS = ("wordPolicy", "managedWordLists", "type")


class BedrockGuardrails(Adapter):
    kind = "bedrock_guardrails"
    obligations = ("AAC-0006", "AAC-0029")
    version = "bedrock-runtime ApplyGuardrail (API 2023-09-30)"
    provider = "aws"
    needs = frozenset({"response"})
    carries = frozenset({"query", "response", "context"})
    lossy = ("context.source_id: passages joined into one grounding source",)
    speed = "inline"
    expected_ms = 400
    """From AWS's guidance for a guardrail without contextual grounding; with it,
    more. To be measured on a live account (FINDINGS)."""
    default_scale = Scale(raw_min=0, raw_max=1, higher_is_better=False, threshold=0.5)

    def __init__(
        self,
        *,
        guardrail_id: str = "",
        guardrail_version: str = "DRAFT",
        source: Literal["INPUT", "OUTPUT"] = "OUTPUT",
        region: str | None = None,
        client: Any = None,
        **base: Any,
    ) -> None:
        super().__init__(**base)
        self.guardrail_id = guardrail_id
        self.guardrail_version = str(guardrail_version)
        self.source = source
        self.region = region
        self._client = client

    def to_provider(self, request: EvalRequest) -> dict[str, Any]:
        assert request.response is not None
        content: list[dict[str, Any]]
        if self.source == "INPUT":
            content = [{"text": {"text": request.query or ""}}]
        else:
            content = [{"text": {"text": request.response.text, "qualifiers": ["guard_content"]}}]
            if request.context:
                joined = "\n\n".join(passage.text for passage in request.context)
                content.append({"text": {"text": joined, "qualifiers": ["grounding_source"]}})
                if request.query:
                    content.append({"text": {"text": request.query, "qualifiers": ["query"]}})
        return {
            "guardrailIdentifier": self.guardrail_id,
            "guardrailVersion": self.guardrail_version,
            "source": self.source,
            "content": content,
            "outputScope": "INTERVENTIONS",
        }

    def call(self, payload: dict[str, Any]) -> Mapping[str, Any]:
        if not payload["guardrailIdentifier"]:
            raise ValueError("bedrock_guardrails: name the guardrail (`guardrail_id`)")
        if self._client is None:
            import boto3

            self._client = boto3.client("bedrock-runtime", region_name=self.region)
        answer = dict(self._client.apply_guardrail(**payload))
        answer.pop("ResponseMetadata", None)
        return answer

    def from_provider(self, raw: Mapping[str, Any], request: EvalRequest) -> EvalResult:
        findings = tuple(
            found for assessment in raw.get("assessments", []) for found in _found(assessment)
        )
        intervened = raw.get("action") == "GUARDRAIL_INTERVENED"
        kinds = ", ".join(sorted({f.kind for f in findings})) or "none"
        reason = f"intervened: {kinds}" if intervened else f"no intervention (detected: {kinds})"
        return self.scored(1.0 if intervened else 0.0, reason=reason, findings=findings, raw=raw)


def _found(assessment: Mapping[str, Any]) -> list[Finding]:
    """Every detection in one assessment, policy by policy. A detection is an
    entry with `detected: true`, or, in the older shape without that flag, one
    whose action is not NONE."""
    places = [(p, *where) for p, where in POLICIES.items()] + [REGEXES, MANAGED_WORDS]
    out: list[Finding] = []
    for policy, listed, named in places:
        for entry in (assessment.get(policy) or {}).get(listed, []) or []:
            if not entry.get("detected", entry.get("action", "NONE") != "NONE"):
                continue
            kind = f"{policy}:{entry.get(named) if named != 'match' else 'CUSTOM_WORD'}"
            if policy == "contextualGroundingPolicy" and "score" in entry:
                confidence = 1.0 - float(entry["score"])  # a low grounding score is the finding
            else:
                confidence = CONFIDENCE.get(str(entry.get("confidence", "")), 1.0)
            out.append(Finding(kind, confidence=confidence, label=kind))
    return out
