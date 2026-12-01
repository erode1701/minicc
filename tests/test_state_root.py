import ast
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src.adapters.storage.json_file import read_json, state_root, update_json
from src.harness.agent_loop.run_turn import ApprovalRequest, ModelReply
from src.harness.permission.workspace import Workspace
from src.harness.tools.base import ToolCall
from src.harness.tools.builtins.read import ReadTool
from src.harness.tools.builtins.write import WriteTool
from src.harness.tools.registry import ToolRegistry
from src.runtime.session.chat_session import ChatSession


class StateAndArchitectureTests(TestCase):
    def test_default_state_directory_is_minicc_home_even_when_xdg_is_set(self):
        with TemporaryDirectory() as temporary:
            home = Path(temporary) / "home"
            xdg = Path(temporary) / "xdg-state"
            home.mkdir()
            with patch.dict(os.environ, {"HOME": str(home), "XDG_STATE_HOME": str(xdg)}):
                self.assertEqual(state_root(), home / ".minicc")

    def test_json_file_read_and_update_handle_missing_and_corrupt_files(self):
        with TemporaryDirectory() as temporary:
            target = Path(temporary) / "prefs.json"
            self.assertEqual(read_json(target, {"enabled": True}), {"enabled": True})
            update_json(target, {}, lambda d: d.update(disabled=["bash"]))
            self.assertEqual(read_json(target, {}), {"disabled": ["bash"]})
            target.write_text("{corrupt", encoding="utf-8")
            self.assertEqual(read_json(target, {"fallback": 1}), {"fallback": 1})

    def test_architecture_layer_boundaries_and_30_percent_loc_budget(self):
        repo = Path(__file__).resolve().parents[1]
        src_root = repo / "src"
        py_files = sorted(src_root.rglob("*.py"))
        total_lines = sum(len(path.read_text(encoding="utf-8").splitlines()) for path in py_files)
        # Baseline was 8,601 lines; >= 30% reduction requires <= 6,020 lines
        self.assertLessEqual(
            total_lines,
            6020,
            f"src/ has {total_lines} lines, exceeding the <= 6,020 line budget (>=30% reduction from 8,601)",
        )
        for removed in (
            "harness/memory/tokenization.py",
            "harness/memory/retrieval.py",
            "harness/skills/state.py",
            "harness/skills/models.py",
            "harness/skills/matcher.py",
        ):
            self.assertFalse((src_root / removed).exists(), f"{removed} should be merged/removed")

        for path in py_files:
            rel = path.relative_to(src_root).as_posix()
            pkg_parts = ["src", *rel.split("/")[:-1]]
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            imports: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.extend(alias.name for alias in node.names if alias.name.startswith("src."))
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        base = ".".join(pkg_parts[: max(1, len(pkg_parts) - node.level + 1)])
                        imports.append(f"{base}.{node.module}" if node.module else base)
                    elif node.module and node.module.startswith("src."):
                        imports.append(node.module)
            if not rel.startswith(("app/", "client/")):
                self.assertFalse(
                    any(mod == "src.client" or mod.startswith("src.client.") for mod in imports),
                    f"{rel} must not depend on src.client",
                )
            if rel.startswith("adapters/"):
                self.assertFalse(
                    any(mod.startswith(("src.runtime", "src.harness.memory")) for mod in imports),
                    f"{rel} must not reverse-import runtime or memory store: {imports}",
                )

    def test_multi_call_batch_checkpoint_resume_does_not_replay_completed_call(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary) / "ws"
            state = Path(temporary) / "state"
            root.mkdir()
            state.mkdir()
            (root / "seed.txt").write_text("seed\n", encoding="utf-8")

            reads = []
            ws = Workspace(root)

            class CountingRead(ReadTool):
                def execute(self, arguments, checkpoint):
                    reads.append(arguments["path"])
                    return super().execute(arguments, checkpoint)

            reg1 = ToolRegistry((CountingRead(ws), WriteTool(ws)))
            replies1 = iter((
                ModelReply(
                    None,
                    (
                        ToolCall("c-read", "read", '{"path":"seed.txt"}'),
                        ToolCall("c-write", "write", '{"path":"out.txt","content":"ok\\n"}'),
                    ),
                ),
            ))
            s1 = ChatSession(lambda m, t, to: next(replies1), reg1, history_path=state / "session.json")
            pause = s1.send("Read seed and write out in one assistant batch")
            self.assertIsInstance(pause, ApprovalRequest)
            self.assertEqual(reads, ["seed.txt"])
            self.assertFalse((root / "out.txt").exists())

            reg2 = ToolRegistry((CountingRead(ws), WriteTool(ws)))
            s2 = ChatSession(lambda m, t, to: ModelReply("batch resumed"), reg2, history_path=state / "session.json")
            self.assertTrue(s2.has_pending_checkpoint)
            self.assertEqual(s2.resume(True), "batch resumed")
            # Crucial invariant: c-read must NOT be executed a second time on resume!
            self.assertEqual(reads, ["seed.txt"])
            self.assertEqual((root / "out.txt").read_text(encoding="utf-8"), "ok\n")

    def test_checkpoint_restore_is_side_effect_free_on_external_file_change_and_sees_late_tools(self):
        from src.harness.tools.builtins.edit import EditTool
        from src.harness.orchestration.subagents.runner import DelegateSubAgentTool, SubAgentRunner

        with TemporaryDirectory() as temporary:
            root = Path(temporary) / "ws"
            state = Path(temporary) / "state"
            root.mkdir()
            state.mkdir()
            app_file = root / "app.py"
            app_file.write_text("value = 1\n", encoding="utf-8")

            ws = Workspace(root)
            reg1 = ToolRegistry((ReadTool(ws), EditTool(ws)))
            s1 = ChatSession(
                lambda m, t, to: ModelReply(
                    None, (ToolCall("e1", "edit", '{"path":"app.py","old_text":"value = 1","new_text":"value = 2"}'),)
                ),
                reg1,
                history_path=state / "session.json",
            )
            pause = s1.send("edit app.py")
            self.assertIsInstance(pause, ApprovalRequest)

            # Simulate external modification while process is offline
            app_file.write_text("value = 999\n", encoding="utf-8")

            llm_calls: list[tuple[str, ...]] = []

            def complete2(messages, offered, timeout):
                llm_calls.append(tuple(t.name for t in offered))
                return ModelReply("Handled external change.")

            reg2 = ToolRegistry((ReadTool(ws), EditTool(ws)))
            s2 = ChatSession(complete2, reg2, history_path=state / "session.json")
            # Register subagent tool AFTER ChatSession.__init__ (matching src/app/chat.py startup order)
            reg2.register(DelegateSubAgentTool(SubAgentRunner(s2.get_model, reg2)))

            # P0-2: Zero LLM calls during __init__, checkpoint remains pending
            self.assertEqual(llm_calls, [])
            self.assertTrue(s2.has_pending_checkpoint)

            # Resuming cleanly reports EDIT_NOT_UNIQUE to the model, clears checkpoint, and includes late-registered tool
            self.assertEqual(s2.resume(True), "Handled external change.")
            self.assertFalse((state / "checkpoint.json").exists())
            self.assertEqual(len(llm_calls), 1)
            self.assertIn("delegate_subagent", llm_calls[0])

    def test_skill_frontmatter_blocks_yaml_alias_bombs_and_preserves_indented_ellipsis(self):
        from src.harness.skills import SkillRegistry

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            bomb_dir = root / "skills/alias-bomb"
            bomb_dir.mkdir(parents=True)
            (bomb_dir / "SKILL.md").write_text(
                "---\nname: alias-bomb\ndescription: bomb\n"
                "a: &a [x, x, x, x, x]\nb: &b [*a, *a, *a, *a]\ntags: [*b]\n---\nBody\n",
                encoding="utf-8",
            )
            valid_dir = root / "skills/ellipsis-desc"
            valid_dir.mkdir(parents=True)
            (valid_dir / "SKILL.md").write_text(
                "---\nname: ellipsis-desc\ndescription: |\n  First line\n  ...\n  Second line\n---\nActual body.\n",
                encoding="utf-8",
            )
            reg = SkillRegistry(root, skills_root=root / "skills", state_path=root / "skills.json")
            skills = reg.all_skills()
            self.assertEqual([s.name for s in skills], ["ellipsis-desc"])
            self.assertIn("Second line", skills[0].description)
            self.assertEqual(reg.load("ellipsis-desc").content, "Actual body.")



