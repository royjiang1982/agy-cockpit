"""Label priority, quoted runner parsing, and panel discovery regressions."""

import json
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import metric_session
import subagent_commands
import subagent_discovery
import subagents
from metric_codex import read_codex
from subagent_labels import (
    clamp_task_label, dispatch_paths, extract_cli_task_label, extract_prompt_title, format_native_label,
    is_generic_cli_label, prompt_file_refs,
)
from test_orchestrator_recognition import _build_db, _field_bytes


def _cli_label(prompt="", stem="", cat_stem="", **args):
    return extract_cli_task_label("sa-codex --prompt " + shlex.quote(prompt), args, "codex", stem, cat_stem)


def _tool_payload(tool, **args):
    return _field_bytes(1, tool.encode()) + _field_bytes(2, json.dumps(args, ensure_ascii=False).encode())


def _write_jsonl(path, *records):
    path.write_text("".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records), encoding="utf-8")


def _user_event(message):
    return {"type": "event_msg", "payload": {"type": "user_message", "message": message}}


def _user_response(*texts):
    return {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": text} for text in texts
    ]}}


class SubagentLabelTests(unittest.TestCase):
    def assertLabel(self, actual, expected):
        self.assertEqual(actual, expected)
        self.assertLessEqual(sum(11 if ch.isascii() else 20 for ch in actual), 320)

    def test_clamp_cleans_markdown_and_drops_partial_words_and_punctuation(self):
        self.assertLabel(clamp_task_label("  ## **修复接口**！！ "), "修复接口")
        self.assertLabel(clamp_task_label("一二三四五六七八九十甲乙丙丁戊己庚"), "一二三四五六七八九十甲乙丙丁戊己")
        self.assertLabel(clamp_task_label("修复接口、 LongIdentifierTooManyLetters"), "修复接口")
        self.assertLabel(clamp_task_label("repair config and route behavior"), "repair config and route")
        self.assertLabel(clamp_task_label("repair configuration and synchronization"), "repair configuration")
        self.assertEqual(clamp_task_label("检查接口连接", max_chars=4), "检查接口")

    def test_explicit_title_overrides_stem_and_goal(self):
        cmd = 'sa-codex --prompt "## Title\n**\\"会话绑定修复\\"**\n\n## Goal\n修复日志读取"'
        self.assertLabel(extract_cli_task_label(cmd, {}, "codex", "子代理名称优化"), "会话绑定修复")
        self.assertLabel(_cli_label("## 标题\n复查配置", stem="规则脚本评审"), "复查配置")
        self.assertLabel(_cli_label("## 任务标题\n复查配置"), "复查配置")
        self.assertLabel(_cli_label("## 任务名\n复查配置"), "复查配置")
        self.assertLabel(_cli_label("任务名：终审路由"), "终审路由")
        self.assertLabel(_cli_label("任务标题：终审路由"), "终审路由")
        self.assertLabel(_cli_label("Title: Router's review"), "Router's review")

    def test_chinese_log_stem_overrides_goal_and_removes_round_suffix(self):
        self.assertLabel(_cli_label("## Goal\n分析调用路径", stem="sa-tmp-子代理名称优化-r2"), "子代理名称优化")

    def test_extracts_chinese_and_english_goals(self):
        cases = (
            ("## Goal\n修复 AGY Cockpit 的规则/Skill 文档与路由解析层缺陷。其次补单测。", "修复规则与路由缺陷"),
            ("## 目标\n对 `sidecars/cockpit/subagents.py`（不改文件）进行高危改动独立验收。", "高危改动独立验收"),
            ("## Goal\n对当前工作区未提交的 commit abc1234 做终审只读 Review。", "终审只读Review"),
            ("## Goal\nFix AGY Cockpit's parser defects in the current workspace. No edits.", "Fix parser defects"),
            ("修复", "backend-routing"),
        )
        for prompt, expected in cases:
            with self.subTest(prompt=prompt):
                self.assertLabel(_cli_label(prompt, stem="subagent-backend-routing-r2"), expected)

    def test_extracts_short_card_and_dispatch_header(self):
        self.assertLabel(_cli_label("2. **问题**：排查新版登录路由失败？只读查看。"), "排查登录路由失败")
        self.assertLabel(_cli_label("【被派出子代理 · 只读】\n检查路由配置。列出证据。"), "检查路由配置")

    def test_fallback_priority(self):
        self.assertLabel(_cli_label(stem="sa-metrics-r3", toolSummary="统计成本", cat_stem="路由"), "metrics")
        self.assertLabel(_cli_label("## Goal\n修复 `/tmp/project/entry.py`。", toolSummary="**统计成本**", cat_stem="路由"), "统计成本")
        self.assertLabel(_cli_label(cat_stem="规则脚本评审"), "规则脚本评审")
        self.assertLabel(_cli_label(), "codex-cli")

    def test_generic_stems_yield_to_tool_summary(self):
        for stem in ("codex-deep", "codex-expert", "codex-r2", "deep-1", " CLI_TMP v4-p3-r1 ", ""):
            with self.subTest(stem=stem):
                self.assertTrue(is_generic_cli_label(stem))
                self.assertLabel(_cli_label(stem=stem, toolSummary="统计成本"), "统计成本")
        for stem in ("metrics", "backend-routing", "codex_weekly"):
            with self.subTest(stem=stem):
                self.assertFalse(is_generic_cli_label(stem))
                self.assertLabel(_cli_label(stem=stem, toolSummary="统计成本"), stem)
        self.assertLabel(_cli_label(stem="codex-deep", cat_stem="routes"), "routes")
        self.assertLabel(_cli_label(stem="codex-deep"), "codex-deep")

    def test_extract_prompt_title_requires_structure(self):
        cases = (
            ("## Goal\n检查路由\n\n## Title\n路由评审", "路由评审"),
            ("## 标题\n名称优化", "名称优化"),
            ("任务名：配置审查", "配置审查"),
            ("Title: Review routes", "Review routes"),
            ("## Goal\nReview routes. List findings.", "Review routes"),
            ("## 目标\n排查缓存统计偏差。", "排查缓存统计偏差"),
            ("- **问题**：排查失败路径。保持只读。", "排查失败路径"),
            ("目标: 检查路由配置。列出证据。", "检查路由配置"),
            ("任务目标: 检查路由配置。列出证据。", "检查路由配置"),
            ("被派出子代理任务书（SA_SUBAGENT=1）\n\n## 任务目标\n检查路由配置。", "检查路由配置"),
            ("被派出子代理任务书\n修复接口。补单测。", "修复接口"),
            ("【被派出子代理任务书】\n修复接口。补单测。", "修复接口"),
            ("查找面板入口。", ""),
        )
        for prompt, expected in cases:
            with self.subTest(prompt=prompt):
                self.assertLabel(extract_prompt_title(prompt), expected)

    def test_native_label_prefers_structured_prompt_then_specific_role_then_plain_prompt(self):
        self.assertLabel(format_native_label("**Review**", "## Title\n路由评审"), "路由评审")
        self.assertLabel(format_native_label("Review", "## 目标\n排查缓存统计偏差。"), "排查缓存统计偏差")
        for role in ("Projection Drift Investigator", "Read-only Codebase Explorer"):
            with self.subTest(role=role):
                self.assertLabel(format_native_label(role, "查找面板入口。"), role)
        for role in ("subagent", "self", "research", ""):
            with self.subTest(role=role):
                self.assertLabel(format_native_label(role, "\n查找面板入口。\n汇报结果"), "查找面板入口")
                self.assertLabel(format_native_label(role), role or "subagent")
        self.assertLabel(format_native_label("research", "## Goal\n修复"), "research")

    def test_sa_run_matches_quoted_paths_and_optional_separator(self):
        for command, path in (
            ('"$PLUGIN_BIN/sa-run.sh" tmp/run/foo.jsonl "$PLUGIN_BIN/sa-codex" --prompt hi', "tmp/run/foo.jsonl"),
            ("'/plugin bin/sa-run.sh' 'tmp/run logs/foo.jsonl' -- '/plugin bin/sa-codex'", "tmp/run logs/foo.jsonl"),
            ("sa-run.sh 20 2 tmp/run/foo.jsonl -- sa-codex", "tmp/run/foo.jsonl"),
        ):
            with self.subTest(command=command):
                match = subagent_commands.RE_SA_RUN.search(command)
                self.assertIsNotNone(match)
                self.assertEqual(dispatch_paths(match, Path("/home/example")), (path, "sa-codex"))

    def test_quoted_wrapper_resumes(self):
        sid = str(uuid4())
        for engine, option, pattern in (
            ("agy", "--conversation", subagent_commands.RE_AGY_RESUME),
            ("codex", "resume", subagent_commands.RE_CODEX_RESUME),
            ("codex", "--model example --conversation", subagent_commands.RE_CODEX_RESUME),
            ("droid", "-s", subagent_commands.RE_DROID_RESUME),
            ("grok", "--resume", subagent_commands.RE_GROK_RESUME),
            ("pi", "--session", subagent_commands.RE_PI_RESUME),
        ):
            for quote in ("\"", "'", ""):
                with self.subTest(engine=engine, quote=quote):
                    match = pattern.search(f"{quote}$PLUGIN_BIN/sa-{engine}{quote} {option} {sid}")
                    self.assertIsNotNone(match)
                    self.assertEqual(match[1], sid)

    def test_dispatch_resolves_prompt_files_relative_to_cwd_or_home(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            work = home / "work"
            (work / "tmp").mkdir(parents=True)
            relative = "tmp/name with spaces.md"
            file = work / relative
            file.write_bytes(b"## Title\n\xff" + "路由名称\n".encode())
            for decoy in ("README.md", "AGENTS.md", "EOF"):
                (work / decoy).write_text("## Title\n不应读取", encoding="utf-8")
            (work / "plain.md").write_text("不含标题", encoding="utf-8")
            quoted = shlex.quote(relative)
            cases = (
                f'--prompt "$(cat {quoted})"',
                f'--prompt "$(cat {shlex.quote(str(file))})"',
                '--prompt "$(cat \'~/work/tmp/name with spaces.md\')"',
                f'--prompt "$(< {quoted})"',
                f'"$(cat {quoted})"',
                f'"$(< {quoted})"',
                "--prompt " + shlex.quote(f"请阅读 README.md 和 AGENTS.md，任务书见 `plain.md`、`{relative}`。"),
                f"< {quoted}",
                f"--prompt '请查看 `{relative}`'",
            )
            with patch.object(subagent_commands, "HOME", home):
                for suffix in cases:
                    with self.subTest(suffix=suffix):
                        dispatch = subagent_commands.parse_dispatch({
                            "Cwd": str(home), "CommandLine": f"cd work && sa-codex {suffix}",
                        })
                        self.assertIsNotNone(dispatch)
                        self.assertLabel(dispatch.label, "路由名称")
                        self.assertEqual(dispatch.label_source, "title")
                for command, expected in (
                    (f"cat {quoted} | sa-codex", "路由名称"),
                    ("sa-codex --prompt '请查看 README.md'", "codex-cli"),
                    ("sa-codex <<'EOF'\nhello\nEOF", "codex-cli"),
                    (f"sa-codex < {quoted} --prompt '## Title\n内联标题'", "内联标题"),
                ):
                    with self.subTest(command=command):
                        dispatch = subagent_commands.parse_dispatch({"CommandLine": command, "Cwd": str(work)})
                        self.assertIsNotNone(dispatch)
                        self.assertLabel(dispatch.label, expected)

    def test_prompt_file_refs_keep_first_occurrence_without_heredoc(self):
        cmd = "sa-codex \"$(< first.md)\" \"$(cat 'second file.md')\" <<'EOF' --prompt \"$(cat first.md)\""
        self.assertEqual(prompt_file_refs(cmd), ["first.md", "second file.md"])
        self.assertEqual(prompt_file_refs("sa-codex --prompt 'Use docs/briefing.txt'"), ["docs/briefing.txt"])

    def test_dispatch_uses_real_conversation_option_not_resume_text_in_prompt(self):
        sid, decoy = str(uuid4()), str(uuid4())
        prompt = shlex.quote(f"被派出子代理任务书\n## 任务目标\n检查路由配置。\nsa-codex resume {decoy}")
        with tempfile.TemporaryDirectory() as temp:
            for options, expected in ((f"--model example --conversation {sid}", sid), ("", None)):
                with self.subTest(options=options):
                    dispatch = subagent_commands.parse_dispatch({
                        "Cwd": temp, "CommandLine": f"sa-codex {options} --prompt {prompt}",
                    })
                    self.assertEqual((dispatch.agent, dispatch.resume_id, dispatch.label_source), ("codex", expected, "goal"))
                    self.assertLabel(dispatch.label, "检查路由配置")

    def test_discovery_binds_relative_log_and_returns_core_panel_labels(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = root / "app"
            (app / "conversations").mkdir(parents=True)
            first, resumed = str(uuid4()), str(uuid4())
            for cwd_args in ({"Cwd": str(root / "work")}, {}):
                with self.subTest(cwd_args=cwd_args):
                    parent = str(uuid4())
                    dev = Path(cwd_args.get("Cwd") or root / "Dev")
                    log = dev / "agy-cockpit/tmp/logs with spaces/规则脚本评审-r2.jsonl"
                    log.parent.mkdir(parents=True)
                    log.write_text(json.dumps({"type": "thread.started", "thread_id": first}) + "\n", encoding="utf-8")
                    run = 'cd agy-cockpit && "$PLUGIN_BIN/sa-run.sh" "tmp/logs with spaces/规则脚本评审-r2.jsonl" -- "$PLUGIN_BIN/sa-codex"'
                    resume = f'"$PLUGIN_BIN/sa-codex" resume {resumed} --prompt "## Title\n恢复执行"'
                    rows = [
                        (1, 132, 2, b"", _tool_payload("run_command", CommandLine=run, **cwd_args)),
                        (2, 132, 2, b"", _tool_payload("run_command", CommandLine=resume)),
                        (3, 132, 2, b"", _tool_payload("invoke_subagent", TypeName="research", Task="## 目标\n排查缓存统计偏差。")),
                    ]
                    _build_db(app / "conversations" / f"{parent}.db", [], rows)
                    with (
                        patch.object(subagent_discovery, "APP_DIRS", [("App", app)]),
                        patch.object(subagent_commands, "HOME", root),
                        patch.object(subagents, "analyze_codex_thread", return_value=None),
                    ):
                        stubs = {stub["id"]: stub for stub in subagent_discovery.discover_subagent_stubs(parent)}
                        _, items = subagents.collect_subagents(parent)
                    self.assertEqual(stubs[first]["raw_file"], str(log))
                    self.assertTrue(Path(stubs[first]["raw_file"]).is_absolute())
                    self.assertLabel(stubs[first]["label"], "规则脚本评审")
                    self.assertLabel(stubs[resumed]["label"], "恢复执行")
                    self.assertLabel(stubs["pending-3"]["label"], "排查缓存统计偏差")
                    self.assertEqual(
                        {item["id"]: item["label"] for item in items},
                        {first: "规则脚本评审", resumed: "恢复执行", "pending-3": "排查缓存统计偏差"},
                    )

    def _codex_labels(self, root, sid, stem, user_records, first_args="", resumes=()):
        app = root / "app"
        (app / "conversations").mkdir(parents=True)
        sessions = root / "sessions"
        sessions.mkdir()
        _write_jsonl(root / f"{stem}.jsonl", {"type": "thread.started", "thread_id": sid})
        rollout = sessions / f"rollout-{sid}.jsonl"
        _write_jsonl(rollout, *user_records, {"type": "token_usage_record", "payload": {"usage": {}}})
        parent = str(uuid4())
        commands = (f"sa-run.sh {stem}.jsonl -- sa-codex {first_args}", *resumes)
        rows = [(i, 132, 5, b"", _tool_payload("run_command", CommandLine=cmd, Cwd=str(root)))
                for i, cmd in enumerate(commands, start=1)]
        _build_db(app / "conversations" / f"{parent}.db", [], rows)
        with (
            patch.object(subagent_discovery, "APP_DIRS", [("App", app)]),
            patch.object(subagent_commands, "HOME", root),
            patch.object(metric_session, "CODEX_SESSIONS_DIR", sessions),
        ):
            stubs = subagent_discovery.discover_subagent_stubs(parent)
            _, items = subagents.collect_subagents(parent)
        self.assertEqual([stub["id"] for stub in stubs], [sid])
        self.assertEqual([item["id"] for item in items], [sid])
        return stubs[0], items[0], rollout

    def test_codex_rollout_restores_title_after_prompt_file_is_deleted(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            brief = root / "prompt.md"
            brief.write_text("## Title\n恢复原任务", encoding="utf-8")
            header, title = brief.read_text(encoding="utf-8").splitlines()
            brief.unlink()
            records = (
                _user_response("# AGENTS.md instructions for work\n## Title\n仓库说明"),
                _user_event(" \n<environment_context>\n## Title\n环境信息"),
                _user_response(""),
                _user_response(header, title),
                _user_event("## Title\n续接不应改名"),
            )
            sid = str(uuid4())
            stub, item, rollout = self._codex_labels(root, sid, "codex-deep", records, '--prompt "$(cat prompt.md)"')
            self.assertEqual((stub["label"], stub["label_source"]), ("codex-deep", "generic"))
            data = read_codex(rollout, rollout.stat().st_mtime)
            self.assertEqual((data["prompt_title"], data["prompt_title_explicit"]), (title, True))
            self.assertLabel(item["label"], title)

    def test_codex_rollout_explicit_title_but_not_goal_replaces_han_stem(self):
        for prompt, expected in (("## Goal\n补齐缓存数据", "原日志名称"), ("## Title\n缓存统计", "缓存统计")):
            with self.subTest(prompt=prompt), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                records = (_user_event(prompt), _user_event("## Title\n第二轮名称"))
                stub, item, _ = self._codex_labels(root, str(uuid4()), "原日志名称", records)
                self.assertEqual((stub["label"], stub["label_source"]), ("原日志名称", "han_stem"))
                self.assertLabel(item["label"], expected)

    def test_codex_resume_upgrades_generic_label_and_preserves_first_specific_label(self):
        label = "事件路由审查"
        title = "--prompt " + shlex.quote(f"## Title\n{label}")
        for stem, args in (("deep-1", ""), ("codex-expert", title)):
            with self.subTest(stem=stem), tempfile.TemporaryDirectory() as temp:
                sid = str(uuid4())
                resumes = (
                    f"sa-codex --conversation {sid} {title}" if not args else f"sa-codex resume {sid}",
                    f"sa-run.sh codex-r2.jsonl -- sa-codex resume {sid}",
                )
                records = (_user_event("## Title\n旧日志标题"), _user_event("## Title\n续接标题"))
                stub, item, _ = self._codex_labels(Path(temp), sid, stem, records, args, resumes)
                self.assertEqual(stub["step_idx"], 3)
                self.assertEqual(Path(stub["raw_file"]).name, "codex-r2.jsonl")
                self.assertEqual((stub["label"], stub["label_source"]), (label, "title"))
                self.assertLabel(item["label"], label)

    def test_codex_does_not_rename_from_a_later_prompt_if_first_has_no_title(self):
        with tempfile.TemporaryDirectory() as temp:
            rollout = Path(temp) / "rollout.jsonl"
            _write_jsonl(rollout, _user_event("先检查路由。"), _user_event("## Title\n第二轮名称"))
            data = read_codex(rollout, rollout.stat().st_mtime)
            self.assertEqual((data["prompt_title"], data["prompt_title_explicit"]), ("", False))


if __name__ == "__main__":
    unittest.main()
