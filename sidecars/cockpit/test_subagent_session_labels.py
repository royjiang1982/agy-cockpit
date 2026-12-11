"""Offline regressions for multi-engine dispatch labels and session title recovery."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import metric_agy
import metric_session
import subagents
from metric_agy import analyze_agy_transcript_fallback, read_agy_db_prompt_title
from metric_droid import read_droid
from subagent_commands import bind_dispatch, parse_dispatch
from subagent_labels import (
    choose_session_label, extract_cli_task_label_info, extract_prompt_title_info, format_native_label,
    prompt_file_refs,
)
from subagent_session_index import SessionMatcher
from test_orchestrator_recognition import _build_db, _field_bytes


def _write_jsonl(path, *rows):
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def _wrapped(prompt):
    return f"<USER_REQUEST>\n你是被派出的子代理（SA_SUBAGENT=1）。只遵守任务书。\n{prompt}\n</USER_REQUEST>"


def _stub(sid, agent, label="astra", source="generic", **extra):
    return {"id": sid, "agent": agent, "label": label, "label_source": source, "step_status": 2, **extra}


class SubagentSessionLabelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def dispatch(self, command, **args):
        result = parse_dispatch({"Cwd": str(self.root), "CommandLine": command, **args})
        self.assertIsNotNone(result)
        return result

    def test_heredoc_prompt_cannot_supply_dispatch_metadata(self):
        sid, decoy = str(uuid4()), str(uuid4())
        body = (
            f"cd wrong; sa-codex resume {decoy}\n"
            "sa-run.sh tmp/wrong.jsonl sa-grok\n"
            "cat wrong.md | sa-droid\n"
            "An unmatched ' is prompt data, not shell syntax.\n"
            "## Title\n修复会话路由"
        )
        for assignment in (f"PROMPT=$(cat <<'EOF'\n{body}\nEOF)",
                           f'PROMPT="$(cat <<\'EOF\'\n{body}\nEOF\n)"'):
            with self.subTest(assignment=assignment):
                cmd = f'{assignment}; cd work && sa-agy --conversation {sid} -p "${{PROMPT}}"'
                result = self.dispatch(cmd)
                self.assertEqual((result.agent, result.resume_id), ("agy", sid))
                self.assertEqual(result.cwd, str(self.root / "work"))
                self.assertEqual((result.label, result.label_source), ("修复会话路由", "title"))
                self.assertEqual(prompt_file_refs(cmd, "agy"), [])

    def test_variable_file_substitutions_prioritize_the_referenced_assignment(self):
        (self.root / "older.md").write_text("## Title\n错误任务", encoding="utf-8")
        (self.root / "file.md").write_text("## Title\n审查路由", encoding="utf-8")
        for substitution in ('"$(cat file.md)"', "$(< file.md)"):
            with self.subTest(substitution=substitution):
                cmd = (
                    'FIRST="$(cat older.md)"; '
                    f'PROMPT={substitution}; sa-droid -p="$PROMPT"'
                )
                self.assertEqual(prompt_file_refs(cmd, "droid"), ["file.md", "older.md"])
                result = self.dispatch(cmd)
                self.assertEqual((result.label, result.label_source), ("审查路由", "title"))

    def test_short_prompt_switch_is_only_a_flag_for_pi(self):
        for cmd, agent, label in (
            ('VAR="## Title\n旧名"; VAR="## Title\n复查参数"; sa-agy --prompt "$VAR"', "agy", "复查参数"),
            ("VAR='## Title\n复查参数'; sa-agy -p \"$VAR\"", "agy", "复查参数"),
            ('grok -p "## Title\n读取短参数"', "grok", "读取短参数"),
            ('sa-droid -p --prompt "## Title\n读取长参数"', "droid", "读取长参数"),
            ('sa-pi -p "## Title\n并非提示参数"', "pi", "pi-cli"),
            ('sa-pi -p --prompt "## Title\n读取长参数"', "pi", "读取长参数"),
        ):
            with self.subTest(cmd=cmd):
                result = self.dispatch(cmd)
                self.assertEqual((result.agent, result.label), (agent, label))

    def test_dispatch_filters_help_only_in_the_dispatch_segment(self):
        for command in (
            "sa-codex --help", "sa-codex -h", "python3 --version && sa-codex --help",
            "sa-run.sh log.jsonl -- sa-codex -h", "python3 -c 'print(\"sa-codex --prompt hi\")'",
        ):
            with self.subTest(command=command):
                self.assertIsNone(parse_dispatch({"CommandLine": command}))
        for command in (
            "sa-codex --prompt '--help'", 'sa-codex --prompt "Explain -h && --help"',
            "sa-codex --prompt=--help", "sa-codex -- --help",
            "python3 --help && sa-codex --prompt hi", "sa-droid -h && sa-codex --prompt hi",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.dispatch(command).agent, "codex")

    def test_role_dispatch_is_visible_before_output_and_binds_pi_raw_init(self):
        log = self.root / "tmp" / "review with spaces.jsonl"
        dispatch = self.dispatch(
            'sa-run.sh "tmp/review with spaces.jsonl" --role panel --expert "Code Review" --read-only '
            '--resume old-id --resume-engine pi -- "## Title\n会审路由\n-m pretend"'
        )
        self.assertEqual((dispatch.agent, dispatch.raw_file, dispatch.label), ("cli", log, "会审路由"))
        self.assertEqual((dispatch.model_hint, dispatch.resume_id), ("", None))
        with patch.object(subagents, "discover_subagent_stubs", return_value=[
            _stub("pending-1", dispatch.agent, dispatch.label, dispatch.label_source),
        ]):
            _, items = subagents.collect_subagents("parent")
        self.assertEqual([(item["agent"], item["label"], item["status"]) for item in items],
                         [("cli", "会审路由", "running")])
        log.parent.mkdir()
        sid = str(uuid4())
        _write_jsonl(log, {"event": "init", "agent": "pi", "model": "route-model",
                           "conversation_id": f"/tmp/session-{sid}.jsonl", "session_id": sid})
        self.assertEqual(bind_dispatch(dispatch, "", "parent", 0, SessionMatcher())[0], sid)
        self.assertEqual((dispatch.agent, dispatch.model_hint), ("pi", "route-model"))

    def test_cli_status_keeps_parent_markers_when_session_is_missing_or_unfinished(self):
        for agent, reader in (
            ("codex", "analyze_codex_thread"), ("pi", "analyze_pi_session"),
            ("droid", "analyze_droid_session"), ("grok", "analyze_grok_session"),
        ):
            for data in (None, {"calls": 0, "is_done": False}, {"calls": 1, "is_done": False}):
                for expected, markers in (
                    ("running", {}), ("done", {"has_done_marker": True}),
                    ("error", {"has_err_marker": True}), ("killed", {"killed": True}),
                ):
                    with (
                        self.subTest(agent=agent, data=data, markers=markers),
                        patch.object(subagents, reader, return_value=data),
                        patch.object(subagents, "discover_subagent_stubs",
                                     return_value=[_stub("child", agent, **markers)]),
                    ):
                        _, (item,) = subagents.collect_subagents("parent")
                        self.assertEqual(item["status"], expected)

    def test_model_like_stems_yield_to_summary_and_session_title(self):
        for agent, stem in (
            ("droid", "opus"), ("agy", "neon"), ("grok", "astra"), ("codex", "codex-astra"), ("pi", "deep-sol"),
        ):
            with self.subTest(stem=stem):
                command = f"sa-run.sh tmp/{stem}.jsonl sa-{agent}"
                summary = self.dispatch(command, toolSummary="检查使用指标")
                self.assertEqual((summary.label, summary.label_source), ("检查使用指标", "summary"))
                result = self.dispatch(command)
                self.assertEqual((result.label, result.label_source), (stem, "generic"))
                self.assertEqual(choose_session_label(
                    result.label, "检查会话数据", label_source=result.label_source,
                ), "检查会话数据")

    def test_safety_boilerplate_is_not_a_title_but_structured_goals_are(self):
        safety = "【被派出子代理 · 纯只读】严禁写/改/删任何文件，只能读取仓库。"
        self.assertEqual(extract_prompt_title_info(safety), ("", False))
        self.assertEqual(extract_prompt_title_info("【被派出子代理】\n红线：严禁执行git操作。"), ("", False))
        for stem, expected in (("router", ("router", "stem")), ("neon", ("检查会话数据", "summary"))):
            label = extract_cli_task_label_info(
                f"sa-agy --prompt '{safety}'", {"toolSummary": "检查会话数据"}, "agy", stem,
            )
            self.assertEqual(label, expected)
        question = f"{safety}\n\n## 问题\n为何路由失效？"
        self.assertEqual(extract_prompt_title_info(question), ("为何路由失效", False))
        self.assertEqual(extract_prompt_title_info("## 问题\n1. 盘点全部测试资产。"), ("盘点测试资产", False))
        self.assertEqual(format_native_label("research", _wrapped(question)), "为何路由失效")
        self.assertEqual(extract_prompt_title_info(
            "【被派出子代理 · 只读】\n检查路由配置。"
        ), ("检查路由配置", False))
        self.assertEqual(extract_prompt_title_info(_wrapped("## 任务\n核查绑定记录。")), ("核查绑定记录", False))

    def test_agy_reads_first_user_step_and_supports_legacy_text_chunks(self):
        for layout in ("direct", "chunks"):
            with self.subTest(layout=layout):
                db = self.root / f"{layout}.db"
                wrong = _field_bytes(19, _field_bytes(2, "## Title\n不应采用".encode()))
                text = _wrapped("## Title\n数据库任务").encode()
                if layout == "direct":
                    payload = _field_bytes(2, text)
                else:
                    midpoint = len(text) // 2
                    payload = _field_bytes(3, _field_bytes(1, text[:midpoint]))
                    payload += _field_bytes(3, _field_bytes(1, text[midpoint:]))
                _build_db(db, [], [
                    (1, 15, 3, b"", wrong),
                    (4, 14, 3, b"", wrong),
                    (3, 14, 3, b"", _field_bytes(19, payload)),
                ])
                self.assertEqual(read_agy_db_prompt_title(db, db.stat().st_mtime), ("数据库任务", True))
        self.assertEqual(read_agy_db_prompt_title(self.root / "missing.db", 0.0), ("", False))

    def test_agy_db_label_is_available_before_metrics_but_never_overwrites_dispatch_title(self):
        sid = str(uuid4())
        db = self.root / "conversations" / f"{sid}.db"
        db.parent.mkdir()
        payload = _field_bytes(19, _field_bytes(2, "## Title\n恢复数据库标题".encode()))
        _build_db(db, [], [(1, 14, 2, b"", payload)])
        roots = [("CLI", self.root)]
        with (
            patch.object(subagents, "SUBAGENT_APP_DIRS", roots),
            patch.object(metric_agy, "SUBAGENT_APP_DIRS", roots),
            patch.object(subagents, "discover_subagent_stubs", return_value=[_stub(sid, "agy")]) as discover,
        ):
            _, items = subagents.collect_subagents("parent")
            self.assertEqual([item["label"] for item in items], ["恢复数据库标题"])
            discover.return_value = [_stub(sid, "agy", label="派发标题", source="title")]
            with patch.object(subagents, "read_agy_db_prompt_title") as read_title:
                _, items = subagents.collect_subagents("parent")
            read_title.assert_not_called()
            self.assertEqual([item["label"] for item in items], ["派发标题"])

    def test_agy_transcript_recovers_wrapped_first_input_from_either_event_shape(self):
        title = _wrapped("## Title\n恢复记录标题")
        for name, first in (
            ("original", {"type": "USER_INPUT", "content": title}),
            ("step-update", {"event": "step_update", "step_update": {"step_type": "user_input", "text": title}}),
        ):
            with self.subTest(name=name):
                logs = self.root / name
                logs.mkdir()
                transcript = logs / "transcript.jsonl"
                _write_jsonl(transcript, first, {"type": "USER_INPUT", "content": "## Title\n不应采用"})
                result = analyze_agy_transcript_fallback(transcript)
                self.assertEqual((result["prompt_title"], result["prompt_title_explicit"]), ("恢复记录标题", True))
        stub = _stub(str(uuid4()), "agy", raw_file=str(transcript))
        with (
            patch.object(subagents, "SUBAGENT_APP_DIRS", [("CLI", self.root)]),
            patch.object(subagents, "discover_subagent_stubs", return_value=[stub]),
        ):
            _, items = subagents.collect_subagents("parent")
        self.assertEqual([item["label"] for item in items], ["恢复记录标题"])

    def test_droid_skips_reminders_in_messages_and_text_blocks(self):
        sid = str(uuid4())
        settings = self.root / f"{sid}.settings.json"
        settings.write_text('{"tokenUsage": {"inputTokens": 1}}', encoding="utf-8")
        log = self.root / f"{sid}.jsonl"
        reminder = "<system-reminder>\n## Title\n注入内容\n</system-reminder>"
        _write_jsonl(
            log,
            {"type": "session_start", "title": "弱兜底"},
            {"type": "message", "message": {"role": "user", "content": reminder}},
            {"type": "message", "message": {"role": "user", "content": [
                {"type": "text", "text": reminder},
                {"type": "text", "text": "## Title"},
                {"type": "text", "text": "恢复Droid标题"},
            ]}},
            {"type": "message", "message": {"role": "user", "content": "## Title\n不应采用"}},
        )
        result = read_droid(settings, None, log, log.stat().st_mtime)
        self.assertEqual((result["prompt_title"], result["prompt_title_explicit"]), ("恢复Droid标题", True))
        with (
            patch.object(metric_session, "FACTORY_SESSIONS_DIR", self.root),
            patch.object(subagents, "discover_subagent_stubs", return_value=[_stub(sid, "droid", label="opus")]),
        ):
            _, items = subagents.collect_subagents("parent")
        self.assertEqual([item["label"] for item in items], ["恢复Droid标题"])

    def test_droid_session_start_title_is_weak_and_default_title_is_ignored(self):
        settings = self.root / "settings.json"
        settings.write_text('{"tokenUsage": {}}', encoding="utf-8")
        for index, (session_title, expected) in enumerate((
            ("**Factory 会话**", "Factory 会话"), ("New Session", ""), ("  nEW sESsION  ", ""),
        )):
            with self.subTest(session_title=session_title):
                log = self.root / f"session-{index}.jsonl"
                _write_jsonl(
                    log,
                    {"type": "session_start", "title": session_title},
                    {"type": "message", "message": {"role": "user", "content": "请排查。"}},
                    {"type": "message", "message": {"role": "user", "content": "## Title\n不应采用"}},
                )
                result = read_droid(settings, None, log, log.stat().st_mtime)
                self.assertEqual((result["prompt_title"], result["prompt_title_explicit"]), (expected, False))

    def test_heading_inline_titles_and_goals_skip_markdown_redlines(self):
        p1 = (
            "被派出子代理（SA_SUBAGENT=1）。你的工作目录是独立隔离的 worktree：`/tmp/wt`。\n"
            "**红线**：严禁执行 `git pull`/`merge` 或操作主仓库目录 `/tmp/repo`；严禁放宽任何既有安全约束。\n\n"
            "## 任务目标：落地 ADR 0003 的 P1（红叉隐藏驻留 + 明确后台指示）"
        )
        self.assertEqual(extract_prompt_title_info(p1), ("落地ADR 0003的P1", False))
        self.assertEqual(extract_prompt_title_info("## 标题：路由核对"), ("路由核对", True))
        self.assertEqual(extract_prompt_title_info("## Goal: Fix route parser"), ("Fix route parser", False))
        self.assertEqual(extract_prompt_title_info("# 任务目标\n修复路由"), ("修复路由", False))

    def test_markdown_safety_lines_are_skipped_without_crossing_headings(self):
        self.assertEqual(extract_prompt_title_info("**红线**：严禁执行 git 操作。"), ("", False))
        self.assertEqual(extract_prompt_title_info("- **安全须知**：不得修改宿主数据。"), ("", False))
        review = (
            "# 被派出子代理只读终审任务书（禁止派生子代理 · read_only: true）\n"
            "严禁写入/修改/删除任何文件、严禁派生子代理。\n"
            "请只读核查 Batch E 的最终修复（确保映射正确）。"
        )
        self.assertEqual(extract_prompt_title_info(review), ("请只读核查Batch E的最终修复", False))
        heading_stop = "被派出子代理任务书\n**红线**：严禁写文件。\n## Anchors\n- `foo.py`"
        self.assertEqual(extract_prompt_title_info(heading_stop), ("", False))

    def test_framing_clauses_and_long_background_directive_extraction(self):
        framed = "## 任务目标\n围绕“提升Agent工作效率”的目标，独立审查以下两份自动采集材料。"
        self.assertEqual(extract_prompt_title_info(framed), ("独立审查以下两份自动采集材料", False))
        nested_framed = "## 任务目标\n在隔离工作区内，在不放松安全契约的前提下，修复冷启动隐患。"
        self.assertEqual(extract_prompt_title_info(nested_framed), ("修复冷启动隐患", False))
        narrative = (
            "## 任务目标\n"
            "项目负责人 Roy Jiang 于 2026-11-30 明确拍板批准「启动与鉴权极限简化 P0–P5 完整路线」，"
            "要求先按仓库文档治理规范落盘架构 ADR 与分阶段执行计划。"
        )
        self.assertEqual(extract_prompt_title_info(narrative), ("按仓库文档治理规范落盘架构ADR", False))
        short_primary = "## 任务目标\n检查路由配置，请同时补齐单测。"
        self.assertEqual(extract_prompt_title_info(short_primary), ("检查路由配置", False))
