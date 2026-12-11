"""Pure parsing and task-label formatting for Cockpit subagents."""

from __future__ import annotations

import re
import shlex
from pathlib import PurePath


def dispatch_patterns(uuid_pat: str) -> tuple[re.Pattern[str], ...]:
    return (
        re.compile(
            r"""(?<![\w.-])sa-run\.sh["']?\s+(?:(\d+)\s+([12])\s+)?"""
            r"""("[^"\r\n]*\.jsonl"|'[^'\r\n]*\.jsonl'|[^\s"';&|]+\.jsonl)\s+(?:--\s+)?"""
            r"""("[^"\r\n]+"|'[^'\r\n]+'|[^\s"';&|]+)"""
        ),
        re.compile(rf"""\b(?:agy|sa-agy)["']?\s+--conversation\s+({uuid_pat})"""),
        re.compile(
            rf"""\b(?:codex\s+exec\s+resume|sa-codex["']?(?=\s)[^\r\n]*?\s(?:resume|--conversation))\s+({uuid_pat})"""
        ),
        re.compile(rf"""\b(?:droid\s+exec|sa-droid)\b["']?(?=\s).*?\s-s\s+({uuid_pat})"""),
        re.compile(rf"""\b(?:grok|sa-grok)\b["']?(?=\s).*?\s(?:-r|--resume|-s|--session-id)\s+({uuid_pat})"""),
        re.compile(rf"""\b(?:pi|sa-pi)\b["']?(?=\s).*?\s(?:-s|--session)\s+({uuid_pat})"""),
    )


def dispatch_paths(match: re.Match[str], home: PurePath) -> tuple[str, str]:
    raw, wrapper = match.group(3, 4)
    prog = wrapper.strip("\"'")
    return raw.strip("\"'").replace("~", str(home)), "cli" if prog == "--role" else PurePath(prog).name


_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]")
_EMPTY_WORDS = frozenset((
    "的", "与", "和", "及", "对", "进行", "做", "任务", "目标", "问题", "请",
    "a", "an", "the", "and", "or", "of", "to", "for", "task", "goal", "please",
))
_ACTION_ONLY = frozenset(("修复", "完成", "补齐", "优化", "实现", "排查", "fix", "review", "implement", "check", "investigate"))
_TRAILING = re.compile(r"(?:\b(?:and|or|of|in|for|to|with|the)|[与和及的并且以把将从向])$", re.I)
_GENERIC_ROLES = frozenset(("subagent", "self", "research"))
_GENERIC_CLI_WORDS = frozenset((
    "codex", "agy", "pi", "droid", "grok", "claude", "cli", "scout", "standard", "deep", "expert", "panel",
    "subagent", "agent", "worker", "task", "brief", "prompt", "run", "log", "out", "output", "tmp", "sa",
    "astra", "sol", "opus", "neon", "hydrogen", "carbon", "flash", "pro", "gemini", "gpt",
    "sonnet", "haiku", "xhigh", "high", "medium", "low",
))
_CODEX_INJECTED_USER = re.compile(
    r"^\s*(?:# AGENTS\.md instructions\b"
    r"|<(?:INSTRUCTIONS|environment_context|permissions instructions|user_instructions"
    r"|collaboration_mode|turn_aborted|system-reminder)\b)",
    re.I,
)


def _trim(text: str) -> str:
    return re.sub(r"^[\W_]+|[\W_]+$", "", text)


def is_generic_cli_label(label: str) -> bool:
    clean = _trim(label).casefold()
    return not clean or all(
        token in _GENERIC_CLI_WORDS or re.fullmatch(r"[rvp]?\d+", token)
        for token in re.split(r"[-_\s]+", clean)
    )


def is_codex_injected_user_message(text: str) -> bool:
    return not text.strip() or bool(_CODEX_INJECTED_USER.match(text))


is_injected_user_message = is_codex_injected_user_message


def clamp_task_label(text: str, max_chars: int = 16) -> str:
    """Use integer twentieths: ASCII costs 11 units, a CJK character costs 20."""
    text = re.sub(r"\[([^\[\]]+)\]\([^)]+\)", r"\1", text.strip())
    text = re.sub(r"^(?:\s*(?:[-+*>]|\d+[.)])\s+)+", "", text)
    text = re.sub(r"[*`~]|__+", "", text)
    text = _trim(re.sub(r"\s+", " ", text))
    text = re.sub(r"([,，、;；:：!?！？])[,，、;；:：!?！？]+", r"\1", text)
    tokens = re.findall(r"[A-Za-z0-9]+(?:[.'_][A-Za-z0-9]+)*|[^A-Za-z0-9]", text)
    width = 0
    end = 0
    for token in tokens:
        width += sum(11 if ch.isascii() else 20 for ch in token)
        if width > max_chars * 20:
            break
        end += len(token)
    label = _trim(text[:end])
    if end < len(text):
        while match := _TRAILING.search(label):
            label = _trim(label[:match.start()])
    return label if label.casefold() not in _EMPTY_WORDS else ""


_HEREDOC = re.compile(
    r"""(?P<head><<-?\s*(?P<quote>['"]?)(?P<delimiter>[A-Za-z0-9_-]+)(?P=quote)[ \t]*\r?\n)"""
    r"(?P<body>.*?)^[ \t]*(?P=delimiter)(?=\r?\n|$|[ \t);&|])",
    re.M | re.S,
)
_SHELL_PATH = r"""("[^"\r\n]+"|'[^'\r\n]+'|[^\s)"';&|<>]+)"""
_FILE_SUBSTITUTION = rf"(?:cat\s+|<(?!<)\s*){_SHELL_PATH}"
_SHELL_VAR = re.compile(r"^\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))$")


def strip_heredocs(cmd: str) -> str:
    return _HEREDOC.sub(r"\g<head>", cmd)


def _expand_prompt_var(cmd: str, name: str) -> str:
    # Consume whole assignments so neither quoted values nor heredoc bodies look like assignments.
    assignment = re.compile(
        rf"(?<![^\s;&|()])(?P<name>[A-Za-z_][A-Za-z0-9_]*)="
        rf'(?:(?P<wrap>"?)(?P<subst>\$\(\s*(?:cat[ \t]+{_HEREDOC.pattern}[ \t\r\n]*'
        rf'|{_FILE_SUBSTITUTION}\s*)\))(?P=wrap)'
        r"""|(?P<literal>"(?:\\.|[^"\\])*"|'[^']*')|[^\s;&|()]*)""",
        re.M | re.S,
    )
    value = ""
    for match in assignment.finditer(cmd):
        if match["name"] != name:
            continue
        if match["body"] is not None:
            value = match["body"].rstrip("\r\n")
        else:
            value = match["subst"] or (match["literal"] or "")[1:-1]
    return value


def _role_prompt(args):
    for arg in args:
        if arg in ("--role", "--expert", "--seat", "--resume", "--resume-engine"):
            next(args, "")
        elif arg == "--":
            return next(args, "")
        elif arg != "--read-only":
            return arg
    return ""


def _prompt_arg(cmd: str, prog: str = "") -> str:
    args = shlex.shlex(strip_heredocs(cmd), posix=True, punctuation_chars=True)
    args.whitespace_split = True
    prompt = ""
    short_pending = False
    try:
        for arg in args:
            if prog == "cli" and arg == "--role":
                next(args, "")
                prompt = _role_prompt(args)
                break
            if short_pending:
                short_pending = False
                if not arg.startswith("-"):
                    prompt = arg
                    continue
            if arg == "--prompt":
                prompt = next(args, "")
            elif arg.startswith("--prompt=") or (prog != "pi" and arg.startswith("-p=")):
                prompt = arg.partition("=")[2]
            elif prog != "pi" and arg == "-p":
                short_pending = True
    except ValueError:
        # Malformed shell syntax: only use a prompt already parsed in full.
        pass
    if ref := _SHELL_VAR.fullmatch(prompt):
        return _expand_prompt_var(cmd, ref[1] or ref[2])
    return prompt


def _strip_runtime_wrapper(prompt: str) -> str:
    prompt = prompt.replace("<USER_REQUEST>", "").replace("</USER_REQUEST>", "")
    prefix = re.match(r"^\s*你是被派出的子代理[^\r\n]*(?:\r\n?|\n)", prompt)
    if prefix and prompt[prefix.end():].strip():
        return prompt[prefix.end():]
    return prompt


def _section(prompt: str, *names: str) -> str:
    active = False
    for line in prompt.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            if active:
                break
            header = re.fullmatch(r"#{1,6}\s+(.+?)\s*#*", line)
            active = bool(header and header[1].strip("*_ ").casefold() in names)
        elif active:
            return line
    return ""


def _inline(prompt: str, *names: str) -> str:
    fields = "|".join(names)
    match = re.search(
        rf"(?mi)^[ \t]*(?:(?:#{{1,6}}|[-+*]|\d+[.)])[ \t]+)?[*_]*(?:{fields})[*_]*[ \t]*[:：][*_ \t]*(.+)$",
        prompt,
    )
    return re.sub(r"\s+#+\s*$", "", match[1]) if match else ""


def _raw_explicit_title(prompt: str) -> str:
    prompt = _strip_runtime_wrapper(prompt)
    return _section(prompt, "title", "标题", "任务标题", "任务名") or _inline(
        prompt, "任务名", "任务标题", "标题", "title"
    )


def _explicit_title(prompt: str) -> str:
    return clamp_task_label(_raw_explicit_title(prompt))


_DISPATCH_HEADER = re.compile(r"^\s*(?:#{1,6}\s+)?[*_]*(?:【被派出子代理[^】]*】|被派出子代理[^\r\n]*)\s*")
_SAFETY_LINE = re.compile(r"^(?:(?:安全须知|只读限制|红线|禁令|注意)[：:]|(?:严禁|禁止|不得|请勿|不要|切勿|不允许))")
_FRAMING_CLAUSE = re.compile(
    r"^(?:在[^，,]*?(?:前提下|基础上|内|中)|围绕[^，,]{2,}|基于[^，,]{2,}|针对[^，,]{2,}"
    r"|从[^，,]{2,}?出发|鉴于[^，,]{2,}|根据[^，,]{2,}|结合[^，,]{2,}|按照[^，,]{2,})[，,]\s*"
)
_DIRECTIVE_CLAUSE = re.compile(r"[，,]\s*(?:要求|需要|现需|请)(?:先)?(?!(?:同时|并|顺便|另外|再))(.+)")
_PARENS = re.compile(r"[（(][^()（）]*[）)]")
_PATH = re.compile(
    r"(?<![\w/])(?:https?://[^\s，。]+|(?:[.~]?/)[A-Za-z0-9._/-]+)"
    r"|(?<![A-Za-z0-9._/-])(?:[A-Za-z0-9._~-]+/)+[A-Za-z0-9._-]+"
)
_COMMIT = re.compile(r"(?<![\w-])(?:commit\s+)?[0-9a-f]{7,40}(?![\w-])", re.I)
_BOILERPLATE = re.compile(
    r"AGY[ -]+Cockpit(?:['’]s)?\s*的?|当前工作区(?:未提交)?(?:中的|的)?|新版|完整|全部"
    r"|\b(?:the|all|uncommitted|in (?:the )?current workspace)\b",
    re.I,
)


def _first_line(prompt: str) -> str:
    return next((line for line in prompt.splitlines() if line.strip()), "")


def _is_safety_line(line: str) -> bool:
    clean = re.sub(r"^(?:\s*(?:[-+*>]|\d+[.)])\s+)+", "", line.strip())
    clean = re.sub(r"[*`~_]+", "", clean).lstrip()
    return bool(_SAFETY_LINE.match(clean))


def _goal_label(prompt: str) -> str:
    prompt = _strip_runtime_wrapper(prompt)
    head = _DISPATCH_HEADER.match(prompt)
    goal = _section(prompt, "goal", "目标", "任务目标", "问题", "任务") or _inline(
        prompt, "goal", "问题", "目标", "任务目标", "任务"
    )
    if not goal and head:
        for line in prompt[head.end():].splitlines():
            if not line.strip() or _is_safety_line(line):
                continue
            if not re.match(r"^\s*#{1,6}\s", line):
                goal = line
            break
    if not goal or _is_safety_line(goal):
        return ""
    goal = re.sub(r"^(?:\s*(?:[-+*>]|\d+[.)])\s+)+", "", goal)
    while _PARENS.search(goal):
        goal = _PARENS.sub(" ", goal)
    goal = _PATH.sub(" ", goal.replace("`", ""))
    goal = _COMMIT.sub(" ", goal)
    goal = re.split(r"[。！？；]|[.!?;](?=\s|$)", goal, maxsplit=1)[0]
    goal = _BOILERPLATE.sub(" ", goal)
    goal = re.sub(r"(?<=规则)\s*[/／]\s*Skill\s*文档", "", goal, flags=re.I)
    goal = goal.replace("路由解析层", "路由")
    goal = _trim(goal)
    while framing := _FRAMING_CLAUSE.match(goal):
        rest = _trim(goal[framing.end():])
        if not rest:
            break
        goal = rest
    action = re.match(r"^对.*?(?:进行|做(?:一次)?)\s*(.+)", goal)
    if action:
        goal = action[1]
    first_clause = re.split(r"[，,：:]", goal, maxsplit=1)[0].strip()
    if (
        sum(11 if ch.isascii() else 20 for ch in first_clause) > 320
        and (directive := _DIRECTIVE_CLAUSE.search(goal))
        and len(_HAN.findall(directive[1])) >= 4
    ):
        goal = directive[1].strip()
        first_clause = re.split(r"[，,：:]", goal, maxsplit=1)[0].strip()
    if len(_HAN.findall(first_clause)) >= 4:
        goal = first_clause
    goal = re.sub(r"(?<=[\u3400-\u9fff])\s+|\s+(?=[\u3400-\u9fff])", "", goal)
    label = clamp_task_label(goal)
    return label if label.casefold() not in _ACTION_ONLY else ""


def extract_prompt_title_info(prompt: str) -> tuple[str, bool]:
    """Return a label only for a prompt with a structured title or goal."""
    prompt = _strip_runtime_wrapper(prompt)
    if title := _explicit_title(prompt):
        return title, True
    return _goal_label(prompt), False


def extract_prompt_title(prompt: str) -> str:
    return extract_prompt_title_info(prompt)[0]


_PROMPT_SUBSTITUTION = re.compile(rf"\$\(\s*{_FILE_SUBSTITUTION}\s*\)")
_CAT_PROMPT_PIPE = rf"\bcat\s+{_SHELL_PATH}\s*\|(?!\|)"
CAT_PROMPT_PIPE = re.compile(_CAT_PROMPT_PIPE)
_PROMPT_STDIN = re.compile(rf"{_CAT_PROMPT_PIPE}|(?<!<)<(?!<)\s*(?!\(){_SHELL_PATH}")
_PROMPT_FILE_REFERENCE = re.compile(
    r"""(?P<quote>["'`])(?P<quoted>[^"'`\r\n]+\.(?:md|txt))(?P=quote)"""
    r"""|(?<![\w./~-])(?P<bare>(?:[.~]?/)?[\w.-]+(?:/[\w.-]+)*\.(?:md|txt))(?![\w/-]|\.\w)""",
    re.I,
)
_PROMPT_HINT = re.compile(r"任务书|\b(?:brief|prompt|task|spec)\b", re.I)
_PROMPT_FILENAME = re.compile(r"brief|prompt|task|spec", re.I)


def prompt_file_refs(cmd: str, prog: str = "") -> list[str]:
    prompt = _prompt_arg(cmd, prog)
    refs = _PROMPT_SUBSTITUTION.findall(prompt)
    if not extract_prompt_title(prompt):
        has_hint = _PROMPT_HINT.search(prompt)
        for match in _PROMPT_FILE_REFERENCE.finditer(prompt):
            ref = match["quoted"] or match["bare"]
            filename = PurePath(ref).name
            if filename.casefold() in {"readme.md", "agents.md"}:
                continue
            if has_hint or ref.removeprefix("./").startswith(("/tmp/", "tmp/")) or _PROMPT_FILENAME.search(filename):
                refs.append(ref)
    clean_cmd = strip_heredocs(cmd)
    refs.extend(_PROMPT_SUBSTITUTION.findall(clean_cmd))
    cmd_head = clean_cmd.split("--prompt", 1)[0]
    refs.extend(pipe or redirect for pipe, redirect in _PROMPT_STDIN.findall(cmd_head))
    return list(dict.fromkeys(ref.strip("\"'") for ref in refs))


def _clean_stem(stem: str) -> str:
    stem = re.sub(r"^(?:(?:sa|subagent|tmp)[-_])+", "", stem.strip(), flags=re.I)
    return re.sub(r"(?:[-_]r\d+)+$", "", stem, flags=re.I)


def extract_cli_task_label_info(
    cmd: str, args: dict, prog: str, stem: str = "", cat_stem: str = "", prompt_text: str = "",
) -> tuple[str, str]:
    inline_prompt = _prompt_arg(cmd, prog)
    prompt = inline_prompt if extract_prompt_title(inline_prompt) else prompt_text or inline_prompt
    stem = _clean_stem(stem)
    raw_title = _raw_explicit_title(prompt)
    title = clamp_task_label(raw_title)
    han_stem = clamp_task_label(stem) if _HAN.search(stem) else ""
    if han_stem and title and len(title) < len(_trim(raw_title)):
        title = han_stem
    clean_stem = clamp_task_label(stem)
    specific_stem = "" if is_generic_cli_label(clean_stem) else clean_stem
    clean_cat = clamp_task_label(cat_stem)
    specific_cat = "" if is_generic_cli_label(clean_cat) else clean_cat
    for label, source in (
        (title, "title"),
        (han_stem, "han_stem"),
        (_goal_label(prompt), "goal"),
        (specific_stem, "stem"),
        (clamp_task_label(str(args.get("toolSummary") or "")), "summary"),
        (specific_cat, "cat_stem"),
        (clean_stem or clean_cat, "generic"),
    ):
        if label:
            return label, source
    return clamp_task_label(f"{prog}-cli") or "cli", "fallback"


def extract_cli_task_label(cmd: str, args: dict, prog: str, stem: str = "", cat_stem: str = "") -> str:
    return extract_cli_task_label_info(cmd, args, prog, stem, cat_stem)[0]


def choose_session_label(
    current_label: str, session_title: str, *, explicit: bool = False, label_source: str = "",
) -> str:
    if not session_title or label_source == "title":
        return current_label
    if explicit:
        return session_title
    if label_source in ("han_stem", "goal"):
        return current_label
    if not label_source and not is_generic_cli_label(current_label) and _HAN.search(current_label):
        return current_label
    return session_title


def format_native_label(role: str, prompt: str = "") -> str:
    if title := extract_prompt_title(prompt):
        return title
    role = clamp_task_label(role)
    if role and role.casefold() not in _GENERIC_ROLES:
        return role
    line = _first_line(prompt).lstrip()
    if not (re.match(r"#{1,6}\s", line) or _DISPATCH_HEADER.match(line) or _is_safety_line(line)
            or _inline(line, "任务名", "任务标题", "标题", "title", "goal", "问题", "目标", "任务目标", "任务")):
        role = clamp_task_label(line) or role
    return role or "subagent"
