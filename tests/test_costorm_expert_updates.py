import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from knowledge_storm.collaborative_storm.engine import CoStormRunner, DiscourseManager


class TestCoStormExpertUpdates(unittest.TestCase):
    def setUp(self):
        self.manager = DiscourseManager.__new__(DiscourseManager)
        self.manager.runner_argument = SimpleNamespace(
            topic="History",
            max_num_round_table_experts=3,
            rag_only_baseline_mode=False,
            disable_moderator=True,
            disable_multi_experts=False,
        )
        self.manager.lm_config = self.manager.logging_wrapper = None
        self.manager.rm = self.manager.callback_handler = None
        self.previous_experts = [object()]
        self.manager.experts = self.previous_experts
        self.manager.general_knowledge_provider = object()
        self.manager.next_turn_moderator_override = False
        self.manager.generate_expert_module = Mock()
        constructor_patch = patch(
            "knowledge_storm.collaborative_storm.engine.CoStormExpert",
            side_effect=SimpleNamespace,
        )
        self.constructor = constructor_patch.start()
        self.addCleanup(constructor_patch.stop)

    def update(self, names):
        self.manager.generate_expert_module.return_value = SimpleNamespace(
            experts=names
        )
        self.manager._update_expert_list_from_utterance("focus", "background")

    def test_preserves_later_colons_in_a_single_description(self):
        self.update(" Historian : author of Europe: 1914 ")
        self.assertEqual(self.manager.experts[0].role_name, "Historian")
        self.assertEqual(
            self.manager.experts[0].role_description, "author of Europe: 1914"
        )

    def test_keeps_valid_experts_in_order_and_reports_each_bad_entry(self):
        with self.assertLogs(
            "knowledge_storm.collaborative_storm.engine", level="WARNING"
        ) as logs:
            self.update(
                [
                    "missing separator",
                    "Historian: author of Europe: 1914",
                    ": no role",
                    "Economist: trade specialist",
                    "Empty:  ",
                ]
            )
        self.assertEqual(
            [
                (expert.role_name, expert.role_description)
                for expert in self.manager.experts
            ],
            [
                ("Historian", "author of Europe: 1914"),
                ("Economist", "trade specialist"),
            ],
        )
        self.assertEqual(len(logs.records), 3)
        self.assertEqual(self.constructor.call_count, 2)

        history = [SimpleNamespace(utterance_type="Statement")]
        historian, economist = self.manager.experts
        dry_policy = self.manager.get_next_turn_policy(history, dry_run=True)
        self.assertIs(dry_policy.agent, historian)
        self.assertEqual(self.manager.experts, [historian, economist])

        policy = self.manager.get_next_turn_policy(history)
        self.assertIs(policy.agent, historian)
        self.assertEqual(self.manager.experts, [economist, historian])

    def test_preserves_roster_when_all_entries_are_invalid(self):
        with self.assertLogs(
            "knowledge_storm.collaborative_storm.engine", level="WARNING"
        ):
            self.update(["missing separator", ": ", "no description:"])
        self.assertIs(self.manager.experts, self.previous_experts)
        self.constructor.assert_not_called()

    def test_preserves_roster_when_no_entries_are_returned(self):
        with self.assertLogs(
            "knowledge_storm.collaborative_storm.engine", level="WARNING"
        ):
            self.update([])
        self.assertIs(self.manager.experts, self.previous_experts)
        self.constructor.assert_not_called()

    def test_uses_general_provider_if_there_is_no_roster_yet(self):
        self.manager.experts = []
        with self.assertLogs(
            "knowledge_storm.collaborative_storm.engine", level="WARNING"
        ):
            self.update(["malformed"])
        history = [SimpleNamespace(utterance_type="Statement")]
        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run):
                policy = self.manager.get_next_turn_policy(history, dry_run=dry_run)
                self.assertIs(policy.agent, self.manager.general_knowledge_provider)
        self.assertEqual(self.manager.experts, [])

    def test_runner_step_can_continue_after_an_invalid_roster_refresh(self):
        runner = CoStormRunner.__new__(CoStormRunner)
        runner.discourse_manager = self.manager
        runner.runner_argument = self.manager.runner_argument
        runner.callback_handler = None
        runner.knowledge_base = Mock()
        runner.logging_wrapper = SimpleNamespace(
            log_pipeline_stage=lambda **kwargs: nullcontext(),
            log_event=lambda event: nullcontext(),
        )
        first_answer = SimpleNamespace(
            utterance_type="Statement", raw_utterance="Answer"
        )
        follow_up = SimpleNamespace(
            utterance_type="Statement", raw_utterance="More context"
        )
        self.manager.general_knowledge_provider = Mock()
        self.manager.general_knowledge_provider.generate_utterance.side_effect = [
            first_answer,
            follow_up,
        ]
        self.manager.experts = []
        self.manager.generate_expert_module.return_value = SimpleNamespace(
            experts=["bad entry"]
        )
        question = SimpleNamespace(
            utterance_type="Original Question", raw_utterance="Question"
        )
        runner.conversation_history = [question]
        with self.assertLogs(
            "knowledge_storm.collaborative_storm.engine", level="WARNING"
        ):
            self.assertIs(runner.step(), first_answer)
        self.assertIs(runner.step(), follow_up)
        self.assertEqual(
            runner.conversation_history, [question, first_answer, follow_up]
        )
        self.manager.generate_expert_module.assert_called_once()
        self.assertEqual(runner.knowledge_base.update_from_conv_turn.call_count, 2)


if __name__ == "__main__":
    unittest.main()
