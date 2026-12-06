import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from study_core.llm import (
    LlmClient,
    check_env,
    get_embed_config,
    get_llm_config,
    load_env_file,
    parse_json,
)

ENV = {
    "LLM_BASE_URL": "https://qwen.example/v1",
    "LLM_API_KEY": "sk-qwen",
    "FAST_BASE_URL": "https://ds.example/v1",
    "FAST_API_KEY": "sk-fast",
}


class ConfigTest(unittest.TestCase):
    @patch.dict(os.environ, ENV, clear=True)
    def test_roles(self):
        reason = get_llm_config("reason")
        self.assertEqual(reason.model, "deepseek-reasoner")
        self.assertEqual(reason.base_url, "https://ds.example/v1")
        self.assertEqual(get_llm_config("fast").model, "deepseek-chat")
        self.assertEqual(get_llm_config("extract").model, "deepseek-chat")
        # 看图必须走 qwen 的地址与 Key
        vision = get_llm_config("vision")
        self.assertEqual(vision.model, "qwen3-vl-plus")
        self.assertEqual(vision.base_url, "https://qwen.example/v1")

    @patch.dict(os.environ, ENV, clear=True)
    def test_embed(self):
        cfg = get_embed_config()
        self.assertEqual(cfg.model, "text-embedding-v3")
        self.assertEqual(cfg.dim, 1024)
        self.assertEqual(cfg.api_key, "sk-qwen")

    @patch.dict(os.environ, {"LLM_BASE_URL": "your-key-here"}, clear=True)
    def test_placeholder_counts_as_missing(self):
        self.assertEqual(check_env()["missing"], ["LLM_BASE_URL", "LLM_API_KEY", "EMBED_API_KEY"])
        with self.assertRaises(RuntimeError):
            get_llm_config("extract")

    @patch.dict(os.environ, ENV, clear=True)
    def test_check_env_ok(self):
        out = check_env()
        self.assertTrue(out["ok"])
        self.assertTrue(any("AGGREGATOR_URL" in w for w in out["warns"]))


class ClientTest(unittest.TestCase):
    def test_transport_is_injectable(self):
        seen = {}

        def transport(role, messages, json_mode):
            seen["role"] = role
            seen["json"] = json_mode
            return '{"ok": true}'

        client = LlmClient(transport=transport)
        out = client.chat("extract", [{"role": "user", "content": "hi"}], json_mode=True)
        self.assertEqual(out, '{"ok": true}')
        self.assertEqual(seen, {"role": "extract", "json": True})

    def test_parse_json_strips_fence(self):
        self.assertEqual(parse_json('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(parse_json('前言 {"a": [1,2]} 后记'), {"a": [1, 2]})
        with self.assertRaises(ValueError):
            parse_json("not json")


class EnvFileTest(unittest.TestCase):
    def test_load_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / ".env"
            p.write_text("# 注释\nSC_TEST_KEY=abc\nSC_TEST_QUOTED='x y'\n", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(load_env_file(p), 2)
                self.assertEqual(os.environ["SC_TEST_KEY"], "abc")
                self.assertEqual(os.environ["SC_TEST_QUOTED"], "x y")
                os.environ["SC_TEST_KEY"] = "keep"
                self.assertEqual(load_env_file(p), 0)  # 已存在的变量不覆盖
                self.assertEqual(os.environ["SC_TEST_KEY"], "keep")

    def test_missing_file_is_noop(self):
        self.assertEqual(load_env_file("no-such-.env"), 0)


if __name__ == "__main__":
    unittest.main()
