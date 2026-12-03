"""多模型配置：403 自动换下一个，用完的模型落盘、下次运行直接跳过。"""

from __future__ import annotations

import json

import pytest

import ai_analyzer
from ai_analyzer import FatalLLMError, LLMClient, LLMError
from config import Settings, parse_model_list
from model_quota import ExhaustedModelStore

BASE = "https://api.example.com/v1"


class _Resp:
    def __init__(self, status_code=200, text="", payload=None):
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self.text = text
        self._payload = payload

    def json(self):
        return self._payload


def _ok(text='{"ok": true}'):
    return _Resp(200, payload={"choices": [{"message": {"content": text}}]})


def _forbidden():
    return _Resp(403, text='{"code":"AllocationQuota.FreeTierOnly"}')


class _Session:
    """按调用顺序返回预置响应，并记下每次请求用的模型。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.models_sent: list[str] = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.models_sent.append(json["model"])
        return self.responses.pop(0)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(ai_analyzer.time, "sleep", lambda s: None)


def _client(models, session, store=None):
    return LLMClient(api_key="k", base_url=BASE, model=models,
                     session=session, exhausted_store=store)


# ------------------------------------------------------------ 配置解析


class TestParseModelList:
    @pytest.mark.parametrize("raw, expected", [
        ("glm-5.2", ["glm-5.2"]),
        ("glm-5.2, qwen-plus ,deepseek-v3", ["glm-5.2", "qwen-plus", "deepseek-v3"]),
        ('["glm-5.2", "qwen-plus"]', ["glm-5.2", "qwen-plus"]),
        ("['glm-5.2', 'qwen-plus']", ["glm-5.2", "qwen-plus"]),   # 手写单引号
        ("[glm-5.2, qwen-plus]", ["glm-5.2", "qwen-plus"]),       # 忘了引号
        ("a,,a, b", ["a", "b"]),                                  # 去空、去重
        ("", []),
    ])
    def test_formats(self, raw, expected):
        assert parse_model_list(raw) == expected

    def test_settings_reads_list_from_env_file(self, tmp_path):
        (tmp_path / "config.env").write_text(
            'LLM_MODEL=["glm-5.2","qwen-plus"]\n', encoding="utf-8"
        )
        assert Settings().llm_models == ["glm-5.2", "qwen-plus"]

    def test_single_model_still_works(self):
        assert Settings(llm_model="gpt-4o").llm_models == ["gpt-4o"]


# ------------------------------------------------------------ 本轮内切换


class TestSwitchOn403:
    def test_403_switches_to_next_model_immediately(self, monkeypatch):
        sleeps = []
        monkeypatch.setattr(ai_analyzer.time, "sleep", sleeps.append)
        session = _Session([_forbidden(), _ok()])
        client = _client(["a", "b"], session)

        assert client.complete("s", "u") == '{"ok": true}'
        assert session.models_sent == ["a", "b"]
        assert client.model == "b"
        assert sleeps == []  # 403 不是瞬时故障，不该等待

    def test_later_calls_start_from_switched_model(self):
        session = _Session([_forbidden(), _ok(), _ok()])
        client = _client(["a", "b"], session)
        client.complete("s", "u")
        client.complete("s", "u")
        assert session.models_sent == ["a", "b", "b"]

    def test_all_403_is_fatal_and_stops_sending(self):
        session = _Session([_forbidden(), _forbidden()])
        client = _client(["a", "b"], session)
        with pytest.raises(FatalLLMError, match="403"):
            client.complete("s", "u")
        # 已确认全部用完，后续项目不再白发请求
        with pytest.raises(FatalLLMError):
            client.complete("s", "u")
        assert session.models_sent == ["a", "b"]

    def test_new_model_gets_its_own_retries(self):
        session = _Session([_Resp(500), _forbidden(), _Resp(500), _Resp(500), _ok()])
        client = _client(["a", "b"], session)
        assert client.complete("s", "u")
        assert session.models_sent == ["a", "a", "b", "b", "b"]

    def test_non_403_errors_do_not_switch(self):
        session = _Session([_Resp(500)] * 3)
        client = _client(["a", "b"], session)
        with pytest.raises(LLMError):
            client.complete("s", "u")
        assert session.models_sent == ["a", "a", "a"]

    def test_401_stays_fatal_without_switching(self):
        session = _Session([_Resp(401)])
        with pytest.raises(FatalLLMError, match="401"):
            _client(["a", "b"], session).complete("s", "u")


# ------------------------------------------------------------ 跨运行记忆


class TestRememberAcrossRuns:
    def test_exhausted_model_skipped_next_run(self, tmp_path):
        store = ExhaustedModelStore(tmp_path / "exhausted_models.json")

        first_run = _Session([_forbidden(), _ok()])
        _client(["a", "b"], first_run, store).complete("s", "u")

        second_run = _Session([_ok()])
        client = _client(["a", "b"], second_run, store)
        assert client.model == "b"
        client.complete("s", "u")
        assert second_run.models_sent == ["b"]  # 没有再去撞 a

    def test_skips_exhausted_models_in_the_middle(self, tmp_path):
        store = ExhaustedModelStore(tmp_path / "x.json")
        store.mark(BASE, "b")
        session = _Session([_forbidden(), _ok()])
        _client(["a", "b", "c"], session, store).complete("s", "u")
        assert session.models_sent == ["a", "c"]

    def test_all_recorded_exhausted_sends_nothing(self, tmp_path):
        store = ExhaustedModelStore(tmp_path / "x.json")
        store.mark(BASE, "a")
        store.mark(BASE, "b")
        session = _Session([])
        with pytest.raises(FatalLLMError):
            _client(["a", "b"], session, store).complete("s", "u")
        assert session.models_sent == []

    def test_newly_added_model_is_used(self, tmp_path):
        store = ExhaustedModelStore(tmp_path / "x.json")
        store.mark(BASE, "a")
        session = _Session([_ok()])
        _client(["a", "new"], session, store).complete("s", "u")
        assert session.models_sent == ["new"]

    def test_same_model_on_other_endpoint_not_skipped(self, tmp_path):
        store = ExhaustedModelStore(tmp_path / "x.json")
        store.mark("https://other.example.com/v1", "a")
        assert _client(["a", "b"], _Session([]), store).model == "a"

    def test_trailing_slash_does_not_matter(self, tmp_path):
        store = ExhaustedModelStore(tmp_path / "x.json")
        store.mark(BASE + "/", "a")
        assert store.exhausted_models(BASE) == {"a"}

    def test_file_is_readable_and_deduplicated(self, tmp_path):
        path = tmp_path / "x.json"
        store = ExhaustedModelStore(path)
        store.mark(BASE, "a", "quota")
        store.mark(BASE, "a", "quota")
        data = json.loads(path.read_text(encoding="utf-8"))
        assert len(data["exhausted"]) == 1
        assert data["exhausted"][0]["model"] == "a"
        assert "说明" in data

    def test_corrupt_file_treated_as_empty(self, tmp_path):
        path = tmp_path / "x.json"
        path.write_text("{not json", encoding="utf-8")
        assert ExhaustedModelStore(path).exhausted_models(BASE) == set()
