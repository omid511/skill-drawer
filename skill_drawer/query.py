"""Prompt boundaries for local skill ranking, independent of saved knowledge."""

import re

_CONVERSATIONAL_TERMS = frozenset(
    "a an and are as at be by for from in is it of on or that the their this to use using with you your "
    "agent agents advice calls could current have how just keep must need one only our should tool tools want what when which why will without would".split()
)
_TASK_BREAK = re.compile(
    r"[.!?;]\s+|\n+|(?:,\s*|\s+)(?:(?:and )?then|and also|also)\s+"
    r"|\band\s+(?=(?:check|verify|audit|rewrite|translate|review|design|implement|test|fix|map|"
    r"find|retrieve|look up|tell me|which|what|build|create|plan|compare)\b)",
    re.IGNORECASE,
)
_QUERY_EXCLUSION = re.compile(
    r"(?:\bwithout\s+(?!changing\b|using\b|needing\b|adding\b)|(?:(?:^|(?<=[.!?;,\n]))\s*|\s+but\s+)"
    r"(?:not\s+(?!only\b|just\b|necessarily\b)|exclud(?:e|ing)\s+"
    r"|(?:do not|don['’]t)\s+(?:include|recommend|suggest|use)\s+))([^.!?;,\n]+)",
    re.IGNORECASE,
)

_EXPLICIT_SCOPE = re.compile(r"\b(files?|tasks?|codes?)\b", re.I)


def _explicit_terms(text: str, scope: set[str]) -> set[str]:
    # These generic nouns carry meaning only inside a declared trigger.
    return scope | {term.lower().removesuffix("s") for term in _EXPLICIT_SCOPE.findall(text)}
