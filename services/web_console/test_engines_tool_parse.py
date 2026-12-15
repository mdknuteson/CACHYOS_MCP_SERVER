#!/usr/bin/env python3
"""Regression tests for leaked raw JSON / DSML / <tool_call> parsing in engines.py."""

from __future__ import annotations

import json
import sys
import unittest

sys.path.insert(0, "/mnt/nvme-fast/cloud-stack/antigravity-web-console")
import engines  # noqa: E402


class TestLeakedToolCallParsing(unittest.TestCase):
    def test_fenced_function_json_extracted(self):
        raw = '```json\n{"function": "run_shell", "arguments": {"command": "ls -la"}}\n```'
        cleaned, calls = engines._extract_text_tool_calls(raw)
        self.assertEqual(cleaned, "")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], "run_shell")
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"command": "ls -la"})

    def test_bare_json_tool_call_extracted(self):
        raw = '{"name": "read_file", "arguments": {"path": "/etc/hostname"}}'
        cleaned, calls = engines._extract_text_tool_calls(raw)
        self.assertEqual(cleaned, "")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], "read_file")

    def test_non_tool_json_preserved(self):
        raw = 'Here is config:\n```json\n{"function": "not_a_real_tool", "value": 42}\n```'
        cleaned, calls = engines._extract_text_tool_calls(raw)
        self.assertEqual(calls, [])
        self.assertIn('"value": 42', cleaned)

    def test_sanitize_leaked_history_breaks_parrot_loop(self):
        hist = [
            {"role": "user", "content": "What is the next step"},
            {"role": "assistant", "content": '```json\n{"function": "run_shell", "arguments": {"command": "echo hi"}}\n```'},
            {"role": "user", "content": "Tell me what you actually did."},
        ]
        san = engines._sanitize_leaked_tool_history(hist)
        self.assertNotIn("```json", san[1]["content"])
        self.assertIn("run_shell", san[1]["content"])


if __name__ == "__main__":
    unittest.main()
