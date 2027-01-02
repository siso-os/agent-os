"""Zero-dependency KV-cache prefix drift, prompt-builder, budget, and price-drift linter.

Absorbed from Bedrock's ``packages/cachelint`` into ``agent-os`` per ADR-0031.
A cached prompt prefix is reused only while its leading bytes stay identical.
Volatile clocks, random entropy, unsorted key traversals, over-budget prompt maps,
or drifted cache multipliers silently re-bill every token after the mutation at
full input price.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

FIX: dict[str, str] = {
    "volatile-time": "pass the date in as a parameter, or put it in the last user turn, after the cached prefix",
    "entropy": "derive the value from stable input (a content hash), or move it after the cached prefix",
    "unsorted-keys": "sort the keys first (Object.keys(x).toSorted(), sorted(d.keys()), sorted(os.listdir(d)))",
    "over-budget": "move detail into a linked doc or a machine-read registry; keep the prompt file a map",
    "price-drift": "compare the cache multipliers with the current provider pricing",
}

MEMORY_BYTES = 8192
MEMORY_LINES = 100
SKILL_LINES = 120
DEFAULT_PREFIX_WINDOW = 0.6


@dataclass(frozen=True)
class CacheFinding:
    code: str
    file: str
    line: int
    message: str
    fix: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class KvCacheFinding:
    file: str
    line: int
    location: str
    kind: str
    token: str
    offset_ratio: float
    prefix_bytes_invalidated: int
    total_bytes: int
    fix: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ModelCachePrice:
    model: str
    tier: str
    base: float
    hit: float
    write5m: float
    write1h: float


DEFAULT_PRICES: tuple[ModelCachePrice, ...] = (
    ModelCachePrice("claude-opus-4-6", "standard", 5.0, 0.5, 6.25, 10.0),
    ModelCachePrice("claude-sonnet-4-6", "standard", 3.0, 0.3, 3.75, 6.0),
    ModelCachePrice("claude-haiku-4-5", "standard", 1.0, 0.1, 1.25, 2.0),
)

_REGEX_AFTER = re.compile(r"[(,=:\[!&|?{};+\-*%<>~^]")
_REGEX_KEYWORD = re.compile(r"\b(?:return|typeof|case|in|of|void|yield|await|delete)\s*$")
_PROMPT_WORDS = frozenset({"prompt", "prompts", "preamble", "instruction", "instructions"})
_PROMPT_PAIRS = (
    ("system", "message"),
    ("system", "text"),
    ("system", "block"),
    ("boot", "prefix"),
    ("boot", "context"),
    ("cache", "prefix"),
)
_CANDIDATE_RE = re.compile(r"prompt|preamble|instruction|system|boot|cache|messages", re.I)

_JS_CLOCK: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bnew\s+Date\s*\(\s*\)"), "new Date()"),
    (re.compile(r"(?<!\bnew\s)(?<!\.)\bDate\s*\(\s*\)"), "Date()"),
    (re.compile(r"\bDate\.now\s*\("), "Date.now()"),
    (re.compile(r"\bperformance\.now\s*\("), "performance.now()"),
    (re.compile(r"\bTemporal\.Now\b"), "Temporal.Now"),
    (re.compile(r"\bprocess\.(?:hrtime|uptime)\b"), "process.hrtime/uptime"),
)
_JS_RANDOM: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bMath\.random\s*\("), "Math.random()"),
    (re.compile(r"\brandomUUID\s*\("), "randomUUID()"),
    (re.compile(r"\bgetRandomValues\s*\("), "getRandomValues()"),
    (re.compile(r"\brandom(?:Bytes|Int)\s*\("), "randomBytes()/randomInt()"),
    (re.compile(r"\bnanoid\s*\("), "nanoid()"),
    (re.compile(r"\bprocess\.pid\b"), "process.pid"),
)
_JS_KEYS = re.compile(r"\bObject\.(?:keys|entries|values)\s*\(|\breaddir(?:Sync)?\s*\(")
_JS_FOR_IN = re.compile(r"\bfor\s*\(\s*(?:const|let|var)\s+[\w$]+\s+in\b")
_SORTED_RE = re.compile(r"\b(?:sort|toSorted|sorted|sortBy)\s*\(")

_PY_CLOCK = re.compile(
    r"\b(?:(?:datetime\.)?(?:datetime\.(?:utc)?now|date\.today|datetime\.today)|time\.(?:time|gmtime|localtime))\s*\("
    r"|\btime\.strftime\s*\([^,)]*\)"
)
_PY_RANDOM = re.compile(r"\b(?:(?:uuid\.)?uuid[14]|random\.\w+|secrets\.token_\w+|os\.urandom)\s*\(")
_PY_KEYS = re.compile(r"\bos\.listdir\s*\(")

_JS_DECL = re.compile(
    r"^(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function\s*\*?\s*|const\s+|let\s+|var\s+)([A-Za-z_$][\w$]*)",
    re.M,
)
_VALUE_RE = re.compile(
    r"\b([\w$]*(?:prompt|instructions|system|messages)[\w$]*)[\"']?\s*(?::\s*string\s*)?(?:=(?![=>])|:)\s*",
    re.I,
)
_PY_DEF = re.compile(r"^([ \t]*)(?:async +)?def +(\w+)\s*\(", re.M)

_INJECT_RE = re.compile(r"!`([^`\n]+)`")
_CLOCK_CMD = re.compile(r"(?:^|[\s;|&(`])g?date\b|\$EPOCH(?:SECONDS|REALTIME)\b|\$SECONDS\b")
_RANDOM_CMD = re.compile(r"(?:^|[\s;|&(`])(?:uuidgen|mktemp)\b|\$RANDOM\b|/dev/u?random|openssl\s+rand\b")
_MD_CLOCK: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\$\(\s*g?date\b"), "$(date)"),
    (re.compile(r"\{\{\s*(?:date|now|today|time|timestamp|datetime|current_?date)\b[^}]*\}\}", re.I), "a {{date}} template"),
    (re.compile(r"\$\{[^}]*(?:new\s+Date\s*\(\s*\)|Date\.now\s*\()[^}]*\}"), "a ${new Date()} interpolation"),
)
_MD_RANDOM: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\$\(\s*(?:uuidgen|mktemp)\b"), "$(uuidgen)"),
    (re.compile(r"\$RANDOM\b"), "$RANDOM"),
    (re.compile(r"\{\{\s*(?:uuid|random|nonce)\b[^}]*\}\}", re.I), "a {{uuid}} template"),
    (re.compile(r"\$\{[^}]*(?:Math\.random|randomUUID)\s*\([^}]*\}"), "a ${Math.random()} interpolation"),
)

_NEGATED_ADVICE = re.compile(r"\b(?:never|avoid|do not|don't|forbid|ban|no)\b[^.\n]{0,40}$", re.I)
_TEMPLATE_CONTEXT = re.compile(r"\b(?:manifest|prompt|template|preamble|instruction|header|system|context|status)\b", re.I)

_KV_PATTERNS: tuple[tuple[str, re.Pattern[str], str, str], ...] = (
    (
        "dynamic-timestamp",
        re.compile(r"\b20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?\b"),
        "all",
        "Move dynamic timestamp ({token}) into an append-only suffix block after static rules.",
    ),
    (
        "dynamic-timestamp",
        re.compile(
            r"\{\{\s*(?:now|date|today|timestamp|datetime|current_?date)\b[^}]*\}\}"
            r"|\$\(\s*g?date\b[^)]*\)|!`[^`\n]*\bg?date\b[^`\n]*`",
            re.I,
        ),
        "text-json",
        "Move dynamic clock interpolation ({token}) into an append-only suffix block after static rules.",
    ),
    (
        "dynamic-clock-call",
        re.compile(r"\b(?:Date\.now|performance\.now)\s*\(|\bnew\s+Date\s*\(\s*\)|\bprocess\.uptime\s*\(|\bdatetime\.(?:utc)?now\s*\(|\btime\.time\s*\("),
        "all",
        "Inject clock value or move {token} into an append-only volatile telemetry suffix block.",
    ),
    (
        "dynamic-telemetry",
        re.compile(r'"(?:elapsedMs|wallMs|grade100|latencyMs|durationMs|commitSha|headSha|gitSha|runId|run_id|sessionId)"\s*:'),
        "text-json",
        "Move dynamic telemetry key ({token}) to an append-only suffix block so static fields stay KV-cached.",
    ),
    (
        "dynamic-telemetry",
        re.compile(r"\b(?:elapsedMs|wallMs|grade100|latencyMs|commitSha|headSha|gitSha|runId|run_id)\s*[:=]"),
        "all",
        "Move dynamic telemetry ({token}) to an append-only suffix block past the static prefix.",
    ),
    (
        "dynamic-uuid-entropy",
        re.compile(
            r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
            r"|\b(?:randomUUID|Math\.random|uuid4)\s*\(|\{\{\s*(?:uuid|nonce|random)\b[^}]*\}\}",
            re.I,
        ),
        "all",
        "Derive a stable content hash or move volatile entropy ({token}) to an append-only suffix block.",
    ),
    (
        "mutable-version-counter",
        re.compile(r"^\s*reviewBy\s*:\s*[\"']?\d{4}-\d{2}-\d{2}[\"']?", re.M),
        "text-json",
        "Move mutable expiry metadata ({token}) to a footer/registry or append-only suffix block.",
    ),
    (
        "mutable-version-counter",
        re.compile(r'"(?:version|kitVersion|skillsCount|sourceLines|turnCount|iteration|buildNumber)"\s*:\s*(?:"[^"]+"|\d+)'),
        "text-json",
        "Move mutable version/counter ({token}) after static instructions into an append-only suffix block.",
    ),
    (
        "mutable-version-counter",
        re.compile(r"\b(?:kitVersion|turnCount|iteration|buildNumber|promptVersion)\s*:\s*[^,\n}]+"),
        "ts-template",
        "Move mutable version/counter field ({token}) to the tail of the template/manifest payload.",
    ),
)


def line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, max(0, min(offset, len(text)))) + 1


def _split_words(name: str) -> list[str]:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)
    return [w for w in re.split(r"[^a-z0-9]+", s.lower()) if w]


def is_prompt_name(name: str) -> bool:
    words = _split_words(name)
    word_set = set(words)
    if any(w in _PROMPT_WORDS for w in words):
        return True
    return any(a in word_set and b in word_set for a, b in _PROMPT_PAIRS)


def mask_code(src: str, python: bool = False) -> str:
    """Blank comments, string/regex literals, and static template text to spaces while keeping newlines."""
    out = list(src)
    n = len(src)

    def blank(a: int, b: int) -> None:
        for k in range(max(0, a), min(b, n)):
            if out[k] != "\n":
                out[k] = " "

    holes: list[tuple[int, str]] = []
    depth = 0
    last = ""

    def scan_template(start_idx: int, quote: str = "`") -> int:
        j = start_idx
        while j < n and not src.startswith(quote, j):
            if src[j] == "\\":
                j += 2
            elif python and src.startswith("{{", j):
                j += 2
            elif (python and src[j] == "{") or (not python and src.startswith("${", j)):
                blank(start_idx, j)
                holes.append((depth, quote))
                return j + (1 if python else 2)
            else:
                j += 1
        blank(start_idx, j)
        if python and j < n:
            out[j] = ")"
        return j + len(quote)

    i = 0
    while i < n:
        c = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if python and c == "#":
            end = src.find("\n", i)
            end = n if end < 0 else end
            blank(i, end)
            i = end
        elif not python and c == "/" and nxt in ("/", "*"):
            if nxt == "/":
                end = src.find("\n", i)
                end = n if end < 0 else end
            else:
                e = src.find("*/", i + 2)
                end = n if e < 0 else e + 2
            blank(i, end)
            i = end
        elif c in ('"', "'"):
            quote = c * 3 if (python and src.startswith(c * 3, i)) else c
            prefix = src[max(0, i - 3) : i]
            if python and re.search(r"(?:^|[^A-Za-z0-9_])(?:fr?|rf)$", prefix, re.I):
                out[i] = "("
                i = scan_template(i + len(quote), quote)
                continue
            j = i + len(quote)
            while j < n and not src.startswith(quote, j) and (len(quote) == 3 or src[j] != "\n"):
                j += 2 if src[j] == "\\" else 1
            inner = src[i + 1 : j]
            after = src[j + len(quote) : j + len(quote) + 8]
            if not (re.fullmatch(r"(?:system|messages|prompt|instructions)", inner, re.I) and re.match(r"\s*:", after)):
                blank(i + 1, j)
            i = j + len(quote)
            last = c
        elif not python and c == "`":
            i = scan_template(i + 1, "`")
            last = "`"
        elif not python and c == "/" and (
            last == ""
            or bool(_REGEX_AFTER.match(last))
            or bool(_REGEX_KEYWORD.search(src[max(0, i - 8) : i]))
        ):
            j = i + 1
            in_cls = False
            while j < n and src[j] != "\n" and (in_cls or src[j] != "/"):
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == "[":
                    in_cls = True
                elif src[j] == "]":
                    in_cls = False
                j += 1
            blank(i + 1, j)
            i = j + 1
            last = "/"
        elif c == "}" and holes and holes[-1][0] == depth:
            _, q = holes.pop()
            i = scan_template(i + 1, q)
            last = "`"
        else:
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
            if not c.isspace():
                last = c
            i += 1
    return "".join(out)


def mask_markdown(text: str) -> str:
    """Blank fenced code blocks and inline code spans while preserving newlines and byte lengths."""
    fence: str | None = None
    out_lines: list[str] = []
    for line in text.split("\n"):
        m = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        tok = m.group(1) if m else None
        if fence is not None:
            if tok is not None and tok[0] == fence[0] and len(tok) >= len(fence) and line.strip() == tok:
                fence = None
            out_lines.append(" " * len(line))
            continue
        if tok is not None:
            fence = tok
            out_lines.append(" " * len(line))
            continue
        out_lines.append(re.sub(r"(`+)(.+?)\1(?!`)", lambda mm: " " * len(mm.group(0)), line))
    return "\n".join(out_lines)


def _extent(code: str, start: int, value: bool = False) -> int:
    opens = "([{"
    closes = ")]}"
    continues = set(")]}.?:+|&,=")
    stack: list[str] = []
    i = start
    n = len(code)
    while i < n:
        c = code[i]
        top = stack[-1] if stack else ""
        if c == "`":
            if top == "`":
                stack.pop()
            else:
                stack.append("`")
        elif top == "`":
            if c == "$" and i + 1 < n and code[i + 1] == "{":
                stack.append("${")
                i += 1
        elif c in opens:
            stack.append(c)
        elif value and not stack and (c in closes or c == ","):
            return i
        elif c in closes:
            if stack:
                stack.pop()
        elif c == ";" and not stack:
            return i + 1
        elif c == "\n" and not stack:
            if value:
                return i
            nxt = code[i + 1] if i + 1 < n else ""
            if nxt and not nxt.isspace() and nxt not in continues:
                return i
        i += 1
    return n


def _statement(code: str, at: int) -> str:
    start = at
    while start > 0 and code[start - 1] not in ";{}":
        start -= 1
    return code[start : _extent(code, at)]


def _array_objects(code: str, start_idx: int, end_idx: int) -> list[tuple[int, int]]:
    start = code.find("[", start_idx, end_idx)
    if start < 0:
        return []
    items: list[tuple[int, int]] = []
    depth = 0
    obj_start = -1
    for i in range(start, end_idx):
        c = code[i]
        if c in "[":
            depth += 1
        elif c == "(":
            depth += 1
        elif c in "])":
            depth -= 1
            if depth == 0:
                break
        elif c == "{":
            if depth == 1:
                obj_start = i
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 1 and obj_start >= 0:
                items.append((obj_start, i + 1))
                obj_start = -1
    return items


def _messages_cached_spans(code: str, src: str, start_idx: int, end_idx: int) -> list[tuple[str, int, int]]:
    items = _array_objects(code, start_idx, end_idx)
    if not items:
        return [("messages", start_idx, end_idx)]
    kept: list[tuple[str, int, int]] = []
    for idx, (a, b) in enumerate(items):
        raw = src[a:b]
        is_last = idx == len(items) - 1
        is_user = bool(re.search(r"[\"']?\brole[\"']?\s*[:=]\s*[\"']user[\"']", raw, re.I))
        has_cache = bool(re.search(r"[\"']?\bcache_control[\"']?\s*[:=]", raw))
        if is_last and is_user and not has_cache:
            continue
        kept.append(("messages", a, b))
    return kept


def _prompt_spans(code: str, python: bool, src: str) -> list[tuple[str, int, int]]:
    spans: list[tuple[str, int, int]] = []
    if not python:
        for m in _JS_DECL.finditer(code):
            name = m.group(1)
            if is_prompt_name(name):
                spans.append((name, m.start(), _extent(code, m.start())))
    for m in _VALUE_RE.finditer(code):
        name = m.group(1)
        if not is_prompt_name(name) and not re.fullmatch(r"system|messages", name, re.I):
            continue
        if not python and re.search(r":\s*$", code[max(0, m.start() - 12) : m.start()]):
            continue
        start_idx = m.end()
        end_idx = _extent(code, start_idx, value=True)
        if any(a <= start_idx < b for _, a, b in spans):
            continue
        if re.fullmatch(r"messages", name, re.I):
            if not re.search(r"\b(?:role|content)\b", src[start_idx:end_idx]):
                continue
            spans.extend(_messages_cached_spans(code, src, start_idx, end_idx))
        else:
            spans.append((name, start_idx, end_idx))
    if python:
        for m in _PY_DEF.finditer(code):
            name = m.group(2)
            if not is_prompt_name(name):
                continue
            indent = len(m.group(1))
            nxt = re.search(rf"\n[ \t]{{0,{indent}}}\S", code[m.start() :])
            end_idx = m.start() + nxt.start() if nxt else len(code)
            spans.append((name, m.start(), end_idx))
    return spans


def _tainted_vars(code: str, python: bool) -> dict[str, tuple[str, str, int]]:
    result: dict[str, tuple[str, str, int]] = {}
    assign_re = (
        re.compile(r"^[ \t]*([A-Za-z_]\w*)\s*(?::[^=\n]+)?=\s*([^\n]+)", re.M)
        if python
        else re.compile(r"(?:^|[;\n{])\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=;\n]+)?=\s*([^;\n]+)", re.M)
    )
    for m in assign_re.finditer(code):
        ident, rhs = m.group(1), m.group(2)
        if is_prompt_name(ident) or re.fullmatch(r"system|messages", ident, re.I):
            continue
        if python:
            clk = _PY_CLOCK.search(rhs)
            if clk:
                what = clk.group(0) if clk.group(0).endswith(")") else f"{clk.group(0)})"
                result[ident] = ("volatile-time", what, m.start())
                continue
            rnd = _PY_RANDOM.search(rhs)
            if rnd:
                result[ident] = ("entropy", f"{rnd.group(0)})", m.start())
        else:
            hit_clk = next(((rx, label) for rx, label in _JS_CLOCK if rx.search(rhs)), None)
            if hit_clk:
                result[ident] = ("volatile-time", hit_clk[1], m.start())
                continue
            hit_rnd = next(((rx, label) for rx, label in _JS_RANDOM if rx.search(rhs)), None)
            if hit_rnd:
                result[ident] = ("entropy", hit_rnd[1], m.start())
    return result


def _shadowed_params(body: str) -> set[str]:
    m = re.match(r"^(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function\s*\*?\s*[\w$]*|def\s+\w+)\s*\(([^)]*)\)", body)
    if not m:
        return set()
    return set(re.findall(r"\b([A-Za-z_$][\w$]*)\b", m.group(1)))


def _dedupe(findings: Sequence[CacheFinding]) -> list[CacheFinding]:
    seen: dict[tuple[str, int], CacheFinding] = {}
    for f in findings:
        seen.setdefault((f.code, f.line), f)
    return sorted(seen.values(), key=lambda f: (f.line, f.code))


def lint_code(file: str, src: str, whole: bool = False) -> list[CacheFinding]:
    """Lint JS/TS/Python prompt builders for volatile clocks, entropy, and unsorted keys."""
    python = file.endswith(".py")
    prompt_file = python and bool(re.search(r"(?:^|/)prompts?(?:/|\.py$)", file, re.I))
    if not whole and not prompt_file and not _CANDIDATE_RE.search(src):
        return []
    code = mask_code(src, python=python)
    spans = [(file, 0, len(code))] if (whole or prompt_file) else _prompt_spans(code, python, src)
    tainted = {} if (whole or prompt_file) else _tainted_vars(code, python)
    out: list[CacheFinding] = []

    def add(code_id: str, offset: int, msg: str) -> None:
        out.append(CacheFinding(code=code_id, file=file, line=line_of(src, offset), message=msg, fix=FIX[code_id]))

    for name, start_idx, end_idx in spans:
        body = code[start_idx:end_idx]
        params = _shadowed_params(body)
        for ident, (taint_code, what, defined_at) in tainted.items():
            if ident in params or (start_idx <= defined_at < end_idx):
                continue
            ref_re = re.compile(rf"(?<!\.)\b{re.escape(ident)}\b(?!\s*:)")
            for m in ref_re.finditer(body):
                add(taint_code, start_idx + m.start(), f"{ident} (from {what}) in prompt builder {name}: the prefix changes on every call")
        if python:
            for m in _PY_CLOCK.finditer(body):
                what = m.group(0) if m.group(0).endswith(")") else f"{m.group(0)})"
                add("volatile-time", start_idx + m.start(), f"{what} in prompt builder {name}")
            for m in _PY_RANDOM.finditer(body):
                add("entropy", start_idx + m.start(), f"{m.group(0)}) in prompt builder {name}")
            for m in _PY_KEYS.finditer(body):
                if not _SORTED_RE.search(_statement(code, start_idx + m.start())):
                    add("unsorted-keys", start_idx + m.start(), f"os.listdir() feeds prompt builder {name} unsorted")
            continue
        for rx, what in _JS_CLOCK:
            for m in rx.finditer(body):
                add("volatile-time", start_idx + m.start(), f"{what} in prompt builder {name}: the prefix changes on every call")
        for rx, what in _JS_RANDOM:
            for m in rx.finditer(body):
                add("entropy", start_idx + m.start(), f"{what} in prompt builder {name}: the prefix changes on every call")
        for m in _JS_KEYS.finditer(body):
            fn = re.sub(r"\s*\($", "", m.group(0))
            if not _SORTED_RE.search(_statement(code, start_idx + m.start())):
                add("unsorted-keys", start_idx + m.start(), f"{fn}() feeds prompt builder {name} unsorted: the order can differ between loads")
        for m in _JS_FOR_IN.finditer(body):
            add("unsorted-keys", start_idx + m.start(), f"for...in in prompt builder {name} walks keys unsorted")
    return _dedupe(out)


def lint_markdown(file: str, text: str) -> list[CacheFinding]:
    """Lint Markdown prompt/skill files for load-time clock/entropy injections and templates."""
    out: list[CacheFinding] = []

    def add(code_id: str, offset: int, msg: str) -> None:
        out.append(CacheFinding(code=code_id, file=file, line=line_of(text, offset), message=msg, fix=FIX[code_id]))

    for m in _INJECT_RE.finditer(text):
        cmd = m.group(1)
        if _CLOCK_CMD.search(cmd):
            add("volatile-time", m.start(), f"!`{cmd}` injects the clock into the prompt at load")
        elif _RANDOM_CMD.search(cmd):
            add("entropy", m.start(), f"!`{cmd}` injects a fresh random value into the prompt at load")
    masked = mask_markdown(text)
    for rx, what in _MD_CLOCK:
        for m in rx.finditer(masked):
            add("volatile-time", m.start(), f"{what} puts the clock in the prompt")
    for rx, what in _MD_RANDOM:
        for m in rx.finditer(masked):
            add("entropy", m.start(), f"{what} puts a random value in the prompt")
    return _dedupe(out)


def lint_budget(file: str, text: str) -> list[CacheFinding]:
    """Check AGENTS.md / CLAUDE.md (<=8 KB, <=100 lines) and SKILL.md (<=120 lines) budgets."""
    is_memory = bool(re.search(r"(?:^|/)(?:AGENTS|CLAUDE)\.md$", file))
    cap = MEMORY_LINES if is_memory else (SKILL_LINES if re.search(r"(?:^|/)SKILL\.md$", file) else None)
    if cap is None:
        return []
    trimmed = text[:-1] if text.endswith("\n") else text
    lines = len(trimmed.split("\n")) if trimmed else 0
    raw_bytes = text.encode("utf-8")
    out: list[CacheFinding] = []
    if lines > cap:
        out.append(CacheFinding("over-budget", file, cap + 1, f"{lines} lines over the {cap}-line budget", FIX["over-budget"]))
    if is_memory and len(raw_bytes) > MEMORY_BYTES:
        prefix_text = raw_bytes[:MEMORY_BYTES].decode("utf-8", errors="ignore")
        out.append(
            CacheFinding(
                "over-budget",
                file,
                line_of(text, len(prefix_text)),
                f"{len(raw_bytes)} bytes over the {MEMORY_BYTES}-byte budget (8 KB)",
                FIX["over-budget"],
            )
        )
    return out


def lint_kv_prefix_content(
    file: str,
    content: str,
    *,
    prefix_window_ratio: float = DEFAULT_PREFIX_WINDOW,
) -> list[KvCacheFinding]:
    """Scan a prompt, skill, JSON context packet, or template for KV-cache killers in its first N%."""
    total_bytes = len(content.encode("utf-8"))
    if total_bytes == 0:
        return []
    cutoff_bytes = int(-(-total_bytes * prefix_window_ratio // 1))  # math.ceil without import
    is_ts = bool(re.search(r"\.[cm]?tsx?$", file))
    lines = content.split("\n")
    seen: set[tuple[int, str]] = set()
    out: list[KvCacheFinding] = []

    for kind, pattern, mode, fix_tmpl in _KV_PATTERNS:
        if is_ts and mode == "text-json":
            continue
        if not is_ts and mode == "ts-template":
            continue
        for m in pattern.finditer(content):
            idx = m.start()
            byte_offset = len(content[:idx].encode("utf-8"))
            if byte_offset >= cutoff_bytes:
                continue
            line = line_of(content, idx)
            line_text = lines[line - 1] if 0 <= line - 1 < len(lines) else ""
            if is_ts:
                stripped = line_text.lstrip()
                if stripped.startswith(("//", "*", "/*")):
                    continue
                window_slice = lines[max(0, line - 6) : min(len(lines), line + 2)]
                if not any(_TEMPLATE_CONTEXT.search(l) for l in window_slice):
                    continue
            else:
                line_start = content.rfind("\n", 0, idx) + 1
                if _NEGATED_ADVICE.search(content[line_start:idx]):
                    continue
            key = (line, kind)
            if key in seen:
                continue
            seen.add(key)
            token = m.group(0).strip()[:64]
            out.append(
                KvCacheFinding(
                    file=file,
                    line=line,
                    location=f"{file}:{line}",
                    kind=kind,
                    token=token,
                    offset_ratio=round(byte_offset / total_bytes, 4),
                    prefix_bytes_invalidated=total_bytes - byte_offset,
                    total_bytes=total_bytes,
                    fix=fix_tmpl.format(token=token),
                )
            )
    return sorted(out, key=lambda f: (f.line, f.kind))


def check_price_drift(
    stack_decisions_text: str,
    prices: Sequence[ModelCachePrice] = DEFAULT_PRICES,
    *,
    file: str = "STACK-DECISIONS.json",
) -> list[CacheFinding]:
    """Compare STACK-DECISIONS.json promptCachePricing multipliers against the price table."""
    try:
        parsed = json.loads(stack_decisions_text)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, dict):
        return []
    block = parsed.get("promptCachePricing")
    if not isinstance(block, dict):
        return []
    read_raw = block.get("cacheReadMultiplier")
    write_raw = block.get("cacheWriteMultiplier")
    read_map = {k: float(v) for k, v in read_raw.items() if isinstance(v, (int, float)) and not isinstance(v, bool)} if isinstance(read_raw, dict) else {}
    write_map = {k: float(v) for k, v in write_raw.items() if isinstance(v, (int, float)) and not isinstance(v, bool)} if isinstance(write_raw, dict) else {}

    lines = stack_decisions_text.split("\n")
    start_line = next((i for i, l in enumerate(lines) if '"promptCachePricing"' in l), 0)

    def line_of_key(key: str) -> int:
        for i in range(start_line, len(lines)):
            if f'"{key}"' in lines[i]:
                return i + 1
        return start_line + 1

    out: list[CacheFinding] = []
    seen_msgs: set[tuple[int, str]] = set()

    def record(key: str, theirs: float, ours: float, what: str) -> None:
        if abs(theirs - ours) >= 1e-12:
            ln = line_of_key(key)
            msg = f"{what}: STACK says {theirs}, the price table says {ours}"
            if (ln, msg) not in seen_msgs:
                seen_msgs.add((ln, msg))
                out.append(CacheFinding("price-drift", file, ln, msg, FIX["price-drift"]))

    seen_models: set[str] = set()
    for p in prices:
        if p.model not in seen_models:
            seen_models.add(p.model)
            key = p.model if p.model in read_map else "default"
            if key in read_map:
                record(key, read_map[key], p.hit / p.base, f"{p.model} cache read multiplier")
        for key, ours in (("5m", p.write5m / p.base), ("1h", p.write1h / p.base)):
            if key in write_map:
                record(key, write_map[key], ours, f"{p.model} ({p.tier}) {key} cache write multiplier")
    return out


def scan_paths(paths: Sequence[Path], *, prefix_window_ratio: float = DEFAULT_PREFIX_WINDOW) -> dict[str, Any]:
    """Run code, markdown, budget, and KV-prefix checks across a list of files."""
    findings: list[CacheFinding] = []
    kv_findings: list[KvCacheFinding] = []
    for p in paths:
        if not p.is_file():
            continue
        rel = p.as_posix()
        text = p.read_text("utf-8", errors="replace")
        if p.name == "STACK-DECISIONS.json":
            findings.extend(check_price_drift(text, file=rel))
            continue
        if p.suffix.lower() == ".md":
            findings.extend(lint_markdown(rel, text))
            findings.extend(lint_budget(rel, text))
            kv_findings.extend(lint_kv_prefix_content(rel, text, prefix_window_ratio=prefix_window_ratio))
        elif p.suffix.lower() in (".py", ".ts", ".tsx", ".js", ".mjs", ".cjs"):
            findings.extend(lint_code(rel, text))
            kv_findings.extend(lint_kv_prefix_content(rel, text, prefix_window_ratio=prefix_window_ratio))
        elif p.suffix.lower() == ".json":
            kv_findings.extend(lint_kv_prefix_content(rel, text, prefix_window_ratio=prefix_window_ratio))
    return {
        "schema": "siso.cachelint/1",
        "ok": len(findings) == 0 and len(kv_findings) == 0,
        "findings": [f.to_dict() for f in findings],
        "kv_findings": [f.to_dict() for f in kv_findings],
    }
