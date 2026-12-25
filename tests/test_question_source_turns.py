import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock


def _load_storm_modules():
    """Load storm_dataclass and knowledge_curation with lightweight stubs when dspy is absent."""
    repo_root = Path(__file__).resolve().parents[1]

    if "dspy" not in sys.modules:
        dspy_stub = types.ModuleType("dspy")

        class _Module:
            pass

        class _Signature:
            pass

        class _Prediction:
            def __init__(self, **kwargs):
                for k, v in kwargs.items():
                    setattr(self, k, v)

        class _Ctx:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        dspy_stub.Module = _Module
        dspy_stub.Signature = _Signature
        dspy_stub.Prediction = _Prediction
        dspy_stub.InputField = lambda **kwargs: None
        dspy_stub.OutputField = lambda **kwargs: None
        dspy_stub.ChainOfThought = lambda sig: MagicMock()
        dspy_stub.Predict = lambda sig: MagicMock()
        dspy_stub.dsp = types.SimpleNamespace(LM=object, HFModel=object)
        dspy_stub.settings = types.SimpleNamespace(context=lambda **kwargs: _Ctx())
        sys.modules["dspy"] = dspy_stub

    for mod_name in (
        "sentence_transformers",
        "sklearn",
        "sklearn.metrics",
        "sklearn.metrics.pairwise",
        "langchain_text_splitters",
        "trafilatura",
    ):
        if mod_name not in sys.modules:
            sys.modules[mod_name] = types.ModuleType(mod_name)
    sys.modules["sentence_transformers"].SentenceTransformer = object
    sys.modules["sklearn.metrics.pairwise"].cosine_similarity = lambda *a, **kw: None
    sys.modules["langchain_text_splitters"].RecursiveCharacterTextSplitter = object
    sys.modules["trafilatura"].extract = lambda *a, **kw: ""

    lm_stub = types.ModuleType("knowledge_storm.lm")
    lm_stub.LitellmModel = object
    sys.modules.setdefault("knowledge_storm.lm", lm_stub)
    for pkg, path in [
        ("knowledge_storm", repo_root / "knowledge_storm"),
        ("knowledge_storm.storm_wiki", repo_root / "knowledge_storm" / "storm_wiki"),
        ("knowledge_storm.storm_wiki.modules", repo_root / "knowledge_storm" / "storm_wiki" / "modules"),
    ]:
        if pkg not in sys.modules:
            m = types.ModuleType(pkg)
            m.__path__ = [str(path)]
            sys.modules[pkg] = m

    for name, rel in [
        ("knowledge_storm.interface", "knowledge_storm/interface.py"),
        ("knowledge_storm.utils", "knowledge_storm/utils.py"),
        ("knowledge_storm.storm_wiki.modules.callback", "knowledge_storm/storm_wiki/modules/callback.py"),
        ("knowledge_storm.storm_wiki.modules.persona_generator", "knowledge_storm/storm_wiki/modules/persona_generator.py"),
        ("knowledge_storm.storm_wiki.modules.storm_dataclass", "knowledge_storm/storm_wiki/modules/storm_dataclass.py"),
        ("knowledge_storm.storm_wiki.modules.knowledge_curation", "knowledge_storm/storm_wiki/modules/knowledge_curation.py"),
    ]:
        if name not in sys.modules:
            spec = importlib.util.spec_from_file_location(name, repo_root / rel)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)

    return (
        sys.modules["knowledge_storm.storm_wiki.modules.storm_dataclass"],
        sys.modules["knowledge_storm.storm_wiki.modules.knowledge_curation"],
    )


def test_dialogue_turn_logs_and_roundtrips_source_turn_ids():
    storm_dataclass, _ = _load_storm_modules()
    DialogueTurn = storm_dataclass.DialogueTurn

    turn = DialogueTurn(
        agent_utterance="Answer from turn 1",
        user_utterance="Follow-up question",
        search_queries=["q1"],
        search_results=[],
        source_turn_ids=[0],
    )
    logged = turn.log()
    assert logged["source_turn_ids"] == [0]

    restored = DialogueTurn(**logged)
    assert restored.source_turn_ids == [0]

    # Backward compatibility when source_turn_ids is omitted
    legacy = DialogueTurn(
        agent_utterance="Legacy answer",
        user_utterance="Legacy question",
        search_queries=[],
        search_results=[],
    )
    assert "source_turn_ids" not in legacy.log()


def test_wiki_writer_records_last_four_answered_turn_ids():
    storm_dataclass, knowledge_curation = _load_storm_modules()
    DialogueTurn = storm_dataclass.DialogueTurn
    WikiWriter = knowledge_curation.WikiWriter

    writer = WikiWriter(engine=MagicMock())
    writer.ask_question_with_persona = MagicMock(
        return_value=types.SimpleNamespace(question="Next question?")
    )

    turns = [
        DialogueTurn(agent_utterance=f"Answer {i}", user_utterance=f"Q{i}", search_results=[])
        for i in range(6)
    ]
    pred = writer.forward(topic="Test", persona="Researcher", dialogue_turns=turns)
    assert pred.question == "Next question?"
    # Only the last 4 turns have their expert answers included in conv
    assert pred.source_turn_ids == [2, 3, 4, 5]
