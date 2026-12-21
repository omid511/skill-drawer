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
    r"\bleave\s+[^.!?;,\n]{1,160}?\s+(?:alone|unchanged|untouched)\b|"
    r"(?:\bwithout\s+(?!changing\b|using\b|needing\b|adding\b)"
    r"|\b(?:do\s+not|don['’]t|must\s+not|never|avoid)\s+(?!only\b|just\b)"
    r"|(?:(?:^|(?<=[.!?;,\n]))\s*|\s+but\s+)"
    r"(?:not\s+(?!only\b|just\b|necessarily\b)|no\s+|exclud(?:e|ing)\s+))"
    r"((?:(?!\s+but\s+)[^.!?;,\n])+)",
    re.IGNORECASE,
)

# Scoped tasks often enumerate several forbidden actions. A list comma or a
# filename extension doesn't end a clause-level prohibition; a new request or
# contrast does. Mid-clause modifiers ("without ...", "with no ...") stop before
# a coordinated finite action or destination so deliverables are never lost.
_PROHIBITION = re.compile(
    r"\bleave\s+[^.!?;,\n]{1,160}?\s+(?:alone|unchanged|untouched|intact|as[- ]is)\b|"
    r"(?:\b(?:do\s+not|don['’]t|must\s+not|mustn['’]t|should not|shouldn['’]t|never|avoid(?:ing)?|"
    r"refrain from|no need to|not asking (?:you )?(?:for|to)|not allowed to)|"
    r"(?:(?:^|(?<=[.!?;,\n]))\s*|\s+but\s+)(?:not(?!\s+(?:only|just|necessarily)\b)|"
    r"no(?!\s+(?:longer|more|less|later|earlier|other|extra|additional)\b)|exclud(?:e|ing)))"
    r"\s+(?!only\b|just\b)(?:(?!\s+(?:but|instead|however)\b|,\s*(?:please|can you|could you|"
    r"would you|just|i need|i want|tell me|give me)\b)(?:\.(?=\w)|[^.!?;\n]))+|"
    r"(?:(?:^|(?<=[.!?;,\n]))\s*|(?<=,\s)|\b(?:and|then|but)\s+)skip\s+(?!vs\.?\b|or\b)"
    r"(?:(?!(?:\s+(?:but|instead|however)\b|"
    r"\s+and\s+(?:just\s+|only\s+)?(?!(?:\w+ing|no|not|never|any|other|further|extra|sound|audio|sfx|motion|animation|subtitles?|captions?|recording|editing|mixing|encoding|capture)\b)[a-z]+\b|"
    r",\s*(?:please|can you|could you|would you|just|i need|i want|tell me|give me|count|sum|trim|cut|burn|add|encode|export|zoom|animate|record|plan)\b))"
    r"(?:\.(?=\w)|[^.!?;\n]))+|"
    r"\bwithout\s+(?!only\b|just\b)(?:(?!(?:\s+(?:but|instead|however)\b|"
    r"\s+and\s+(?!(?:\w+ing|no|not|never|any|other|further|extra)\b)[a-z]+\b|"
    r",\s*(?:please|can you|could you|would you|just|i need|i want|tell me|give me|count|sum|trim|cut|burn|add|encode|export|zoom|animate|record|plan)\b))"
    r"(?:\.(?=\w)|[^.!?;\n]))+|"
    r"\b(?:with\s+)?no(?!\s+(?:longer|more|less|later|earlier|other|extra|additional|need)\b)\s+"
    r"(?:(?!(?:\s+(?:but|instead|however|into|and)\b|[,.!?;\n]))(?:\.(?=\w)|[^.!?;\n]))+",
    re.I,
)
_PRESERVATION_POSITIVE = re.compile(
    r"\b(?:visible|in\s+view|on\s+screen|permanently|moving|smooth(?:ly)?|clear(?:ly)?|centered|in\s+frame|slowly)\b",
    re.I,
)
_PRESERVATION = re.compile(
    r"(?:(?:,\s*)?(?:(?:and|while)\s+)?)\b"
    r"(?:(?:preserv(?:e|ing)|retain(?:ing)?|keep(?:ing)?|leav(?:e|ing))\s+"
    r"(?:the\s+|all\s+|any\s+)?(?:existing|current|original)"
    r"(?:\s+(?!(?:and|while|when|then|but|so)\b)[^.!?;,\n\s]+){1,6}"
    r"(?:\s+(?:intact|unchanged|untouched|as[- ]is|alone)\b)?(?:\s+while\b)?|"
    r"(?:keep(?:ing)?|leav(?:e|ing)|preserv(?:e|ing)|retain(?:ing)?)\s+"
    r"(?:the\s+|all\s+|any\s+)?[^.!?;,\n]{1,55}?\s+(?:intact|unchanged|untouched|as[- ]is|alone)\b(?:\s+while\b)?|"
    r"with\s+(?:the\s+|all\s+)?(?:existing|current|original)\s+"
    r"(?:sound(?:s|\s+track|\s+mix|\s+effects?)?|audio(?:\s+track|\s+mix)?|narration|voiceover|music)\b)",
    re.I,
)
_META_CHECKLIST = re.compile(
    r"(?:,\s*(?:and\s+)?|\s+and\s+)(?:list|include|note|give|provide|add)\s+"
    r"(?:the\s+|any\s+)?(?:(?:operator|export|verification|qa|preflight|final|safety|delivery|quality)\s+){1,2}"
    r"(?:checks?|checklists?|steps?)\b[^.!?;,\n]*",
    re.I,
)


def _strip_preservation(text: str) -> str:
    def keep_or_drop(match: re.Match) -> str:
        span = match.group(0)
        tail = text[match.end():match.end() + 25]
        if _PRESERVATION_POSITIVE.search(span) or _PRESERVATION_POSITIVE.match(tail.lstrip()):
            return span
        return " "
    return _META_CHECKLIST.sub(" ", _PRESERVATION.sub(keep_or_drop, text))


def _strip_scoped_exclusions(text: str) -> str:
    """Remove prohibitions and non-modification constraints without eating deliverables."""
    cleaned = _PROHIBITION.sub(" ", text)
    return _strip_preservation(cleaned)


_SENTENCE = re.compile(r"[.!?;](?:\s+|$)|\n+")
# A location on a source timeline is not a duration for the requested effect.
_TIME_NUMBER = (
    r"(?:\d+(?:\.\d+)?|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    r"(?:twenty|thirty|forty|fifty|sixty)(?:[ -](?:one|two|three|four|five|six|seven|eight|nine))?)"
)
_TIME_RANGE = re.compile(
    r"\b(?:(?:\d{1,2}:){1,2}\d{2}(?:\.\d+)?)\s*(?:through|to|until|[-–—])\s*(?:(?:\d{1,2}:){1,2}\d{2}(?:\.\d+)?)\b|"
    rf"\b(?:seconds?|secs?)\s+{_TIME_NUMBER}\s*(?:through|to|until|[-–—])\s*{_TIME_NUMBER}\b",
    re.I,
)
_EVENT_TIME = re.compile(
    r"\b(?:\d{1,2}:){1,2}\d{2}(?:[.:]\d+)?\b|"
    rf"\b(?:at|around|near|by|from|starting at)\s+(?:the\s+)?{_TIME_NUMBER}[ -]*"
    r"(?:ms|milliseconds?|s|secs?|seconds?|mins?|minutes?)\b(?:\s+mark)?|"
    rf"\b{_TIME_NUMBER}[ -]*(?:seconds?|s|secs?)\s+(?:in(?:to)?|mark)\b", re.I,
)
_INPUT_ARTIFACT_REF = re.compile(
    r"\b(?:take|given|from|using|on|in|of|with)\s+"
    r"(?:the|our|my|this|that|an?|existing|raw|supplied|rendered|exported|finished|recorded|captured|original)\s+"
    r"(?:[^,.!?;\n]{0,45}?\b)?"
    r"(?:clips?|videos?|footage|recordings?|files?|svgs?|assets?|diagrams?|renders?|exports?|captures?|takes?|"
    r"animations?|graphics?|tracks?|audio|images?|frames?|sequences?|screencasts?)\b",
    re.I,
)


def _strip_input_artifact_refs(text: str) -> str:
    """Remove passive upstream input-artifact references before stage-exclusion checks."""
    return _INPUT_ARTIFACT_REF.sub(" ", text)

_EXAMPLE = re.compile(r"(?:^|\s)(?:for (?:example|instance)\b|e\.g\.|examples?:|such as\b|"
                      r"(?:one |a )?(?:possible|sample|hypothetical) \w+:).*", re.I)
_CURRENCY = re.compile(r"(?:\$\s*\d+(?:,\d{3})*(?:\.\d+)?|\b\d+(?:\.\d+)?\s*(?:usd|eur|gbp|dollars?|euros?)\b)", re.I)
_GOAL_SUBJECT = re.compile(
    r"^(?:the|our|my)\s+(?:goal|aim|plan|task|objective|editor|video|demo)\s+(?:is\s+to|should|needs?\s+to|must)\b",
    re.I,
)
_SOURCE = re.compile(
    r"^(?:(?:available |existing |current |project |production |folder |archive |export |clip |video |audio |"
    r"invoice |cost |price |budget )?(?:inputs?|sources?|references?|assets?|inventory|files?|materials?|"
    r"on hand|available|contents?|background|context|summary|breakdown|estimate|invoice|quote|budget|"
    r"line items?|durations?|lengths?|sizes?)\s*[:–—-]|"
    r"(?:we|i)(?:['’]ve| have| already| recorded| filmed| captured| exported| rendered| prepared| received|"
    r" collected| saved| gathered| generated)\s+(?!to\b)|"
    r"(?:there (?:is|are)|there['’]s|here (?:is|are)|here['’]s|(?:available|on hand) (?:are|is))\b|"
    r"(?:in|on|inside|under) (?:the|my|our|this) [^,;]+ (?:are|is|we have|i have)\b|"
    r"(?:a|an|\d+|one|two|three|four|five|six|seven|eight|nine|ten|both|each|several|multiple)\s+"
    r"(?:[\w-]+\s+){0,2}(?:folders?|directories|archives?|bundles?|packages?|manifests?|deliveries|deliverables?|"
    r"buckets?|batches?|sets?|lists?|tables?|rows?|repos?|repositories|"
    r"files?|clips?|takes?|videos?|recordings?|items?|entries?|exports?)\s+"
    r"(?:has|have|holds?|contains?|lists?|includes?|stores?|shows?|consists?|comprises?|totals?|is|are|was|were)\b|"
    r"(?:the|our|my|this|these|that|those|existing|current|last|yesterday|[\w-]+['’]s)\b.{0,90}?\b"
    r"(?:shows?|includes?|contains?|lists?|holds?|stores?|features?|depicts?|consists? of|comprises?|"
    r"costs?|totals?|appears?|fades?|already|was|were|has|have|starts?|ends?|runs?|lasts?|spans?|"
    r"(?:is|are) (?:available|ready|complete|finished|in|on|at|stored|saved|located|silent|quiet|\d+))\b)", re.I,
)
_FRAMED_ATTRIB = re.compile(
    r"^(?:according\s+to|per|as\s+(?:shown|listed|noted|reported)\s+in|based\s+on|from)\s+[^,.;!?]{1,65},\s+",
    re.I,
)
_LEADING_CONTEXT = re.compile(
    r"^(?:in|on|from|using|given|with|based on|starting (?:from|at|on)|"
    r"(?:(?:right|just|exactly) )?(?:when|while|once|as)|"
    r"at\s+(?:timecode|\d+(?:\.\d+)?\s*(?:fps|frames?\s+per\s+second|hz|kbps|px)))(?:\s+|(?=,))", re.I,
)
_LEADING_INPUT_TAKE = re.compile(
    r"^(?:take|start\s+with|use|grab)\s+(?:the|our|my|this|that)\s+"
    r"(?:[^,.!?;\n]{0,55}?\b)?"
    r"(?:clips?|videos?|footage|recordings?|files?|svgs?|assets?|diagrams?|renders?|exports?|captures?|takes?|"
    r"animations?|graphics?|tracks?|audio|images?|frames?|sequences?|walkthroughs?|screencasts?)\b"
    r"(?:\s*,\s*|\s+and\s+)",
    re.I,
)
_ALTERNATIVE = re.compile(
    r"\b(?:either|whether|undecided|should (?:i|we)|(?:do|would) you (?:want|prefer|like)|"
    r"haven['’]t (?:decided|chosen|picked)|not sure|can['’]t (?:decide|choose|pick))\b.*\bor\b|"
    r"\b(?:torn|undecided|deciding|choose|choosing|pick(?:ed|ing)?|weighing|evaluating|split|"
    r"differ(?:ences?)?|distinction|trade[ -]?offs?|pros\s+and\s+cons|comparison)\s+between\b.*\b(?:and|or)\b|"
    r"\b(?:trade[ -]?offs?|pros\s+and\s+cons|differences?|distinction)\b.{0,45}?\b(?:versus|vs\.?|over|instead\s+of)\b|"
    r"\b(?:when\s+(?:is\s+it\s+(?:better|worth)|should\s+(?:i|we)|to\s+(?:prefer|choose|use|pick)))\b"
    r".{0,80}?\b(?:instead\s+of|rather\s+than|over|versus|vs\.?)\b|"
    r"\b(?:what|which|give\s+(?:me|us)\s+the)\s+(?:single\s+|main\s+|primary\s+|key\s+|deciding\s+)?"
    r"(?:criteri(?:on|a)|factors?|rules?(?:\s+of\s+thumb)?|guidelines?|signals?|thresholds?|heuristics?)\b"
    r".{0,90}?\b(?:decid(?:e|es|ing)|choos(?:e|es|ing)|pick(?:s|ing)?|separat(?:e|es|ing)|distinguish(?:es|ing)?|"
    r"guid(?:e|es|ing)|determin(?:e|es|ing)|tell(?:s|ing)?|when\s+to)\b|"
    r"\bbefore\s+(?:i|we)\s+(?:decide|choose|commit|pick)\b.{0,90}?\b(?:criteri(?:on|a)|factor|whether|or|vs\.?|versus|between)\b",
    re.I,
)
_CLARIFY = re.compile(
    r"\b(?:clarif(?:y|ication|ying)|ask (?:me|us) (?:\w+ ){0,3}questions?|"
    r"haven['’]t (?:chosen|decided|picked)|not (?:yet )?(?:chosen|decided|picked)|"
    r"can(?:not|['’]t) (?:choose|decide|pick)|"
    r"which (?:one|option|direction)|before (?:i|we) (?:choose|decide|pick)|"
    r"(?:main|single|key)?\s*(?:deciding\s+)?criteri(?:on|a))\b", re.I,
)
_AFTER_SOURCE = re.compile(
    r"(?:,|[–—]|\s+but)\s*(?:(?:and|so|but|now|then)\s+)?"
    r"(?=(?:please|can you|could you|would you|(?:i|we) (?:need|want)|(?:i|we)['’]d like|"
    r"tell me|give me|send me|help me|let['’]s|what|how|which|where|why)\b)|"
    r"(?:[–—]|\s*,\s*(?:so|now|then))\s+(?!(?:a|an|the|our|my|this|that|these|those|its|their|some|many|each|every|both|several|\d|\$)\b)(?=[a-z]{2,}\b)",
    re.I,
)
_FACT_QUESTION = re.compile(
    r"^(?:please )?(?:(?:can|could|would) you )?(?:(?:just |only )?(?:tell me |check |confirm |"
    r"list |count |identify |remind me |report |verify |calculate |compute |sum |total ))?"
    r"(?:how (?:many|much|long|old|big|large)|who\s+[a-z]+|"
    r"(?:what['’]s|(?:what|which|where|when|who|why) (?:is|are|was|were|did|does|do (?:we|i) have))"
    r"(?! (?:the |a )?(?:best |good |right |recommended |simplest |cleanest )?"
    r"(?:way|order|sequence|approach|pacing|structure|flow|shot|opening|closing|ending|sound|accent|cue|timing|easing|curve)\b)|"
    r"(?:what|how\s+much)\s+(?:do|does|would|will)\b.{0,80}?\b(?:add\s+up\s+to|sum\s+to|total|cost|equal|come\s+to)\b|"
    r"(?:is|are|was|were|does|did|has|do) (?:the|this|that|there|our|my|we|i)|have (?:we|i)|"
    r"(?:which|what) .{0,80}\b(?:do (?:we|i) have|exist|available|present|missing|already|"
    r"cost|costs|total|totals|subtotal|larger|smaller|longer|shorter|bigger|heavier))\b", re.I,
)
_NON_PROD_COMMAND = re.compile(
    r"^(?:please\s+)?(?:(?:can|could|would)\s+you\s+)?(?:just\s+|only\s+)?(?:"
    r"(?:count|tally|sum(?:\s+up)?|add\s+up|total(?:\s+up)?|calculate|compute)\b|"
    r"convert\s+[^.!?;]*?\b(?:into|to)\s+(?:an?\s+)?"
    r"(?:seconds?|secs?|milliseconds?|ms|minutes?|mins?|hours?|frames?(?:\s+count)?|frame\s+count|"
    r"pixels?|px|megabytes?|mb|kilobytes?|kb|gigabytes?|gb|bytes?|percent(?:age)?|aspect\s+ratio|ratio|"
    r"fps|hz|db|millimetres?|millimeters?|centimetres?|centimeters?|metres?|meters?|inches?|feet)\b|"
    r"compare\s+(?:(?:the|our|my|these|those)\s+)?(?:\w+\s+){0,2}"
    r"(?:file\s+)?(?:sizes?|lengths?|durations?|runtimes?|costs?|prices?|totals?|subtotals?|counts?|numbers?|timestamps?|dates?)\b|"
    r"(?:sort|group|rename|zip|pack|archive|list)\s+[^.!?;]*\b(?:by\s+filename|zip\s+archive|tarball|into\s+a\s+zip)\b|"
    r"list\s+(?:the\s+)?(?:\w+\s+){0,2}(?:filenames?|file\s+names?|files?|items?|entries?|sizes?|durations?|costs?|totals?)\b|"
    r"(?:check|verify|confirm)\s+(?:whether|if)\b|"
    r"(?:inspect|check)\s+(?:the\s+)?(?:unread\s+count|file\s+count|item\s+count|folder\s+contents?)\b|"
    r"(?:debug|troubleshoot|diagnose)\b|"
    r"fix\s+[^.!?;]*\b(?:in\s+production|web\s+app|react\s+component|checkout\s+application|bug|broken|fails?\s+to|disappearing|invisible\s+when)\b)",
    re.I,
)
_SUBORDINATE_TIMING = re.compile(
    r"\s+(?:when|once)\s+(?!(?:and|or|then)\b)(?:(?!(?:\s+and\s+(?:a|an|the|add|burn|trim|cut|embed|hardcode|bake|mix|layer|zoom|label|highlight|animate|record|encode|export|pin|keep|soften|lower|tuck)\b|[.!?;,\n])).)+|"
    r"(?<!\bplay)(?<!\bexport)(?<!\bsave)(?<!\brender)(?<!\bencode)(?<!\bpackage)(?<!\bdeliver)(?<!\boutput)"
    r"\s+(?:as|while)\s+(?:the|our|my|this|that|each|someone|it|they)\s+"
    r"(?:(?!(?:\s+and\s+(?:a|an|the|add|burn|trim|cut|embed|hardcode|bake|mix|layer|zoom|label|highlight|animate|record|encode|export|pin|keep|soften|lower|tuck)\b|[.!?;,\n])).)+",
    re.I,
)
_SUBORDINATE_TOPIC = re.compile(
    r"\s+(?:about|around|regarding)\s+(?:how\s+to|notes\s+on)\b[^.!?;]*", re.I,
)
_SOURCE_MODIFIER = re.compile(
    r"\s+(?:from|based\s+on|using)\s+(?:(?!(?:\s+and\s+(?:burn|trim|cut|embed|hardcode|bake|keep|add|label|annotate|zoom|mix|layer|encode|export|render|pin)\b|[.!?;,\n])).)+",
    re.I,
)
_IMPERATIVE_PROD_START = re.compile(
    r"^(?:please\s+)?(?:(?:can|could|would)\s+you\s+)?(?:(?:i|we)\s+(?:need|want)|(?:i|we)['’]d\s+like|"
    r"give\s+(?:me|us)|get\s+(?:me|us|a|an)?|do\s+a\b|plan|outline|order|sequence|storyboard|record|capture|film|"
    r"shoot|reshoot|grab|take|animate|choreograph|ease|zoom|punch|push|focus|crop|magnify|reframe|overlay|"
    r"annotate|callout|highlight|spotlight|label|pin|add|draw|place|put|mix|balance|duck|layer|soften|tuck|"
    r"lower|sync|trim|cut|shorten|shave|slice|drop|remove|keep|extract|isolate|burn|embed|hardcode|bake|"
    r"encode|stitch|combine|assemble|convert|turn|compile|package|export|render|make|create|produce|build)\b",
    re.I,
)
_BILLING_PREDICATE = re.compile(
    r"\b(?:bill(?:ed|s|ing)?|quot(?:e|ed)|estimat(?:e|ed)|cost(?:s|ing)?|charg(?:e|ed|es|ing)|"
    r"fee|fees|subtotal|before\s+tax|after\s+tax|line\s+items?|vendor|contractor|"
    r"invoice\s+(?:draft|total|subtotal|line|items?|for|is|shows))\b|"
    r"\b(?:is|are|was|were)\s+\$\s*\d+",
    re.I,
)
_HAVE_INFINITIVE_GOAL = re.compile(
    r"(?<!\bhow)\s+(?=to\s+(?:play|turn|convert|encode|stitch|assemble|combine|compile|package|export|render|"
    r"trim|cut|shorten|burn|embed|hardcode|bake|animate|choreograph|zoom|overlay|annotate|highlight|label|pin|"
    r"mix|balance|duck|sync|record|capture|film|shoot|plan|outline|order|sequence)\b)",
    re.I,
)
_TEMPORAL_LEAD = re.compile(r"^(?:(?:right|just|exactly)\s+)?(?:when|while|once|as)\b", re.I)
_LEAD_IMPERATIVE = re.compile(
    r"\b(?:zoom|push|punch|crop|focus|magnify|reframe|pin|attach|add|draw|place|put|overlay|annotate|highlight|"
    r"spotlight|label|trim|cut|shorten|shave|slice|burn|embed|hardcode|bake|animate|choreograph|record|capture|"
    r"film|shoot|grab|mix|balance|duck|layer|encode|convert|stitch|assemble|plan|outline|order|sequence)\b",
    re.I,
)
_TRAILING_MODIFIER = re.compile(
    r"^(?:and\b|keeping\b|preserving\b|retaining\b|leaving\b|avoiding\b|ensuring\b|making\s+sure\b|"
    r"so\s+that\b|without\b|with\s+no\b|not\s+covering\b|while\s+(?:keeping|preserving|retaining|leaving)\b)",
    re.I,
)


def _is_billing_line(clause: str) -> bool:
    amounts = _CURRENCY.findall(clause)
    if not amounts or _IMPERATIVE_PROD_START.match(clause):
        return False
    if len(amounts) >= 2:
        return True
    if _LEAD_IMPERATIVE.search(clause) and not re.search(r"\b(?:is|are|was|were|costs?|billed|charged)\s+\$\s*\d+", clause, re.I):
        return False
    return bool(_BILLING_PREDICATE.search(clause))


def _is_background(clause: str) -> bool:
    if _GOAL_SUBJECT.match(clause):
        return False
    inner = _FRAMED_ATTRIB.sub("", clause)
    if _SOURCE.match(clause) or (inner != clause and _SOURCE.match(inner)):
        return True
    if _is_billing_line(clause) or (inner != clause and _is_billing_line(inner)):
        return True
    return False


def _workflow_request(text: str) -> tuple[str, str, str, str]:
    """Return output, request, usable input context and scope for exclusions."""
    if _CLARIFY.search(text) and re.search(r"\b(?:or|between|versus|vs\.?|decide|choose)\b", text, re.I):
        return "", "", "", ""
    outputs, requests, clauses = [], [], []
    sources = []
    for part in _SENTENCE.split(text):
        cleaned_part = _TIME_RANGE.sub(" timerange ", _EXAMPLE.sub("", part.strip()))
        clause = _EVENT_TIME.sub(" timecode ", cleaned_part).strip()
        if not clause:
            continue
        original = clause
        if _is_background(clause):
            # Commas within an inventory or price list do not turn items into commands.
            marker = None if _is_billing_line(clause) else _AFTER_SOURCE.search(clause)
            if not marker and re.match(r"^(?:we|i)(?:['’]ve|\s+have)\b", clause, re.I):
                marker = _HAVE_INFINITIVE_GOAL.search(clause)
            if not marker:
                sources.append(original)
                continue
            lead = clause[:marker.start()].strip()
            if lead:
                sources.append(lead)
            clause = clause[marker.end():].strip()
        elif (take_m := _LEADING_INPUT_TAKE.match(clause)):
            lead_s = clause[:take_m.end()].rstrip(" ,")
            rest_s = clause[take_m.end():].strip()
            if rest_s:
                sources.append(lead_s)
                clause = rest_s
        elif _LEADING_CONTEXT.match(clause) and "," in clause:
            lead, rest = clause.split(",", 1)
            lead_s, rest_s = lead.strip(), rest.strip()
            lead_words = len(lead_s.split())
            is_temporal = bool(_TEMPORAL_LEAD.match(lead_s))
            max_words = 12 if is_temporal else 9
            has_lead_cmd = (not is_temporal) and bool(_LEAD_IMPERATIVE.search(lead_s))
            if rest_s and lead_words <= max_words and not has_lead_cmd and not _TRAILING_MODIFIER.match(rest_s):
                sources.append(lead_s)
                clause = rest_s
        if not clause:
            continue
        if _ALTERNATIVE.search(clause):
            return "", "", "", ""
        if _FACT_QUESTION.match(clause) or _NON_PROD_COMMAND.match(clause):
            continue
        clauses.append(original)
        # “How about X when Y happens?” asks for X; Y only supplies timing.
        proposal = re.sub(r"^(?:how|what) about\s+", "", clause, flags=re.I)
        proposal = _SUBORDINATE_TIMING.sub(" ", proposal)
        proposal = _SUBORDINATE_TOPIC.sub(" ", proposal).strip()
        if not proposal:
            continue
        requests.append(proposal)
        # Keep `of`, `with`, and coordinated actions intact; trim only source modifiers for head boost.
        head = _SOURCE_MODIFIER.sub(" ", proposal).strip()
        outputs.append(head or proposal)
    request = ". ".join(requests)
    if not request:
        return "", "", "", ""
    context = ". ".join([*clauses, *sources]) if sources else ". ".join(clauses)
    return ". ".join(outputs), request, context, context


_EXPLICIT_SCOPE = re.compile(r"\b(files?|tasks?|codes?)\b", re.I)
_WORD_TOKENS = re.compile(r"[a-z0-9]+")
_SOURCE_DET = frozenset(
    "the this that these those existing current original supplied finished final locked old previous prior approved our my its their his her".split()
)
_CREATION_VERBS = frozenset(
    "want need like make create produce give send get take shoot capture record add put draw place design build draft write layer".split()
)
_ADJ_MODS = frozenset(
    "a an me us new fresh another second replacement subtle soft quiet gentle short quick clean live standalone playful smooth crisp brief animated moving thin faint light tactile little protective".split()
)
_NO_SINGULAR = frozenset({"fps", "ms", "s", "ss", "us", "is", "as", "ios", "css", "js", "ts", "os"})


def _lemmas(word: str, *, include_verbs: bool = True) -> set[str]:
    """Return lowercase word plus regular English morphological roots."""
    w = word.lower()
    if len(w) < 2:
        return set()
    out = {w}
    if len(w) <= 3:
        return out
    # British/American spelling bridge
    if w.endswith(("ise", "ised", "ising")):
        out.add(w[:-3] + "ize" if w.endswith("ise") else (w[:-4] + "ize" if w.endswith("ised") else w[:-5] + "ize"))
    # Plurals
    if len(w) >= 5 and w.endswith("ies"):
        out.add(w[:-3] + "y")
    elif len(w) >= 5 and w.endswith(("ches", "shes", "xes", "zes", "ses")):
        out.add(w[:-2])
    elif w.endswith("s") and not w.endswith(("ss", "us", "is")) and w not in _NO_SINGULAR:
        out.add(w[:-1])
    # Derivations
    if len(w) >= 8 and w.endswith(("ization", "isation")):
        stem = w[:-7]
        out.update((stem + "ize", stem + "ise"))
    elif len(w) >= 7 and w.endswith("ation"):
        stem = w[:-5]
        out.update((stem, stem + "e", stem + "ate"))
    elif len(w) >= 7 and w.endswith("ment"):
        out.add(w[:-4])
    if include_verbs:
        if len(w) >= 6 and w.endswith("ing"):
            stem = w[:-3]
            out.update((stem, stem + "e"))
            if len(stem) >= 3 and stem[-1] == stem[-2]:
                out.add(stem[:-1])
        elif len(w) >= 5 and w.endswith("ed"):
            stem = w[:-2]
            out.update((stem, stem + "e"))
            if len(stem) >= 3 and stem[-1] == stem[-2]:
                out.add(stem[:-1])
            elif stem.endswith("i"):
                out.add(stem[:-1] + "y")
    return {t for t in out if len(t) >= 2}


def _unit_terms(text: str) -> set[str]:
    out = set()
    for unit in re.findall(r"\b\d+(?:\.\d+)?([a-z]{2,})\b", text, re.I):
        out.update(_lemmas(unit, include_verbs=False))
    if re.search(r"\b\d+(?:\.\d+)?[ -]?(?:s|secs?|seconds?)\b", text, re.I):
        out.add("second")
    if re.search(r"\b\d+(?:\.\d+)?[ -]?ms\b", text, re.I):
        out.add("ms")
    if re.search(r"\b\d+(?:\.\d+)?[ -]?fps\b|\bframes?\s+per\s+second\b", text, re.I):
        out.add("fps")
    if re.search(r"\bh\.?264\b", text, re.I):
        out.add("h264")
    return out


def _token_lemmas(text: str) -> dict[str, set[str]]:
    """Map each distinct query token (and numeric unit) to its lemma set, avoiding passive source verb stems."""
    cleaned = re.sub(r"\ba/b\b", "ab", text.lower())
    cleaned = re.sub(r"['’]s\b", "", cleaned)
    tokens = _WORD_TOKENS.findall(cleaned)
    out: dict[str, set[str]] = {}
    for idx, tok in enumerate(tokens):
        if tok in _CONVERSATIONAL_TERMS and tok not in {"make", "need", "want", "keep"}:
            continue
        is_participle = (len(tok) >= 6 and tok.endswith("ing")) or (len(tok) >= 5 and tok.endswith("ed"))
        allow_verb = True
        if is_participle and idx > 0:
            prev = tokens[idx - 1]
            if prev in _SOURCE_DET:
                allow_verb = False
            elif prev in _ADJ_MODS:
                j = idx - 1
                while j >= 0 and tokens[j] in _ADJ_MODS:
                    j -= 1
                if j >= 0 and tokens[j] in _SOURCE_DET:
                    allow_verb = False
                elif j < 0 or tokens[j] not in _CREATION_VERBS:
                    if j >= 0 and tokens[j] not in {"and", "then", "or", "with", "for", "of", "by", "to", "about"}:
                        allow_verb = False
        lset = _lemmas(tok, include_verbs=allow_verb)
        if lset:
            if tok in out:
                out[tok] |= lset
            else:
                out[tok] = lset
    for unit in _unit_terms(text):
        out.setdefault(unit, {unit})
    return out


def _action_terms(text: str) -> set[str]:
    """Lemmatize requested terms while avoiding passive source-noun verb stems."""
    out: set[str] = set()
    for lset in _token_lemmas(text).values():
        out.update(lset)
    return out


def _context_terms(text: str, *, include_past: bool = True) -> set[str]:
    """Lemmatize context terms while keeping passive source participles as nouns/adjectives."""
    if include_past:
        return _action_terms(text)
    cleaned = re.sub(r"['’]s\b", "", text.lower())
    out = _unit_terms(text)
    for tok in _WORD_TOKENS.findall(cleaned):
        if tok in _CONVERSATIONAL_TERMS and tok not in {"make", "need", "want", "keep"}:
            continue
        allow_verb = not (len(tok) >= 5 and tok.endswith("ed"))
        out.update(_lemmas(tok, include_verbs=allow_verb))
    return out

def _explicit_terms(text: str, scope: set[str]) -> set[str]:
    # These generic nouns carry meaning only inside a declared trigger.
    return scope | {term.lower().removesuffix("s") for term in _EXPLICIT_SCOPE.findall(text)}
