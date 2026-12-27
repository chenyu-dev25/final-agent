"""Synthetic Codex relay checks. No network, credentials or local sessions required."""
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import codex_tools
import runtime_protocols as protocols


SF = "https://api.siliconflow.cn/v1"
OTHER = "https://api.siliconflow.cn.example.invalid/v1"
MODEL = "org/model"


def namespace():
    return dict(type="namespace", name="docs", description="Shared docs policy", tools=[
        dict(type="function", name="read", description="Read a document"),
        dict(type="function", name="list", description="List documents")])


class Response(io.BytesIO):
    status = 200

    def getheader(self, name, default):
        return default


def relay(request, response=b"", url=SF):
    body = json.dumps(request).encode()
    server = SimpleNamespace(rt="codex", model=MODEL, token="local", expected_images=0,
                             actual_model="", profile=dict(url=url, key="fixture"))
    handler = SimpleNamespace(server=server, path="/v1/responses",
                              headers={"Authorization": "Bearer local", "Content-Length": str(len(body))},
                              rfile=io.BytesIO(body), wfile=io.BytesIO(), send_error=Mock(),
                              send_response=Mock(), send_header=Mock(), end_headers=Mock())
    with patch.object(protocols, "connection") as connect:
        connect.return_value.getresponse.return_value = Response(response)
        protocols._TaskRelay.do_POST(handler)
    return handler, connect


class CodexToolsTests(unittest.TestCase):
    def test_namespace_round_trip_through_relay(self):
        previous = dict(type="function_call", name="read", namespace="docs", call_id="p", arguments="{}")
        output = dict(type="function_call_output", call_id="p", output="docs__list")
        request = dict(model=MODEL, tools=[namespace(), dict(type="web_search")], input=[previous, output])
        call = dict(type="function_call", name="docs__list", call_id="q", arguments="{}")
        events = [dict(type="response.output_item.added", item=call),
                  dict(type="response.completed", response=dict(model=MODEL, output=[call]))]
        stream = b"".join(b"data: " + json.dumps(e).encode() + b"\r\n\r\n" for e in events) + b"data: [DONE]\r\n\r\n"
        handler, connect = relay(request, stream)
        handler.send_response.assert_called_once_with(200)
        wire = connect.return_value.request.call_args.args[2]
        self.assertEqual(wire.count(b"Shared docs policy"), 1)
        sent = json.loads(wire)
        self.assertEqual(sent["input"], [dict(type="function_call", name="docs__read", call_id="p", arguments="{}"), output])
        self.assertEqual(sent["tools"][-1], dict(type="web_search"))
        self.assertEqual(handler.server.actual_model, MODEL)
        added, done, marker, empty = handler.wfile.getvalue().split(b"\r\n\r\n")
        self.assertEqual((marker, empty), (b"data: [DONE]", b""))
        expected = dict(call, namespace="docs", name="list")
        self.assertEqual(json.loads(added[5:])["item"], expected)
        self.assertEqual(json.loads(done[5:])["response"]["output"], [expected])

    def test_collision_and_long_name_round_trip(self):
        tool = namespace()
        tool["tools"][1]["name"] = "x" * 80
        request = dict(input="query", tools=[tool, dict(type="function", name="docs__read")])
        aliases = codex_tools.prepare(request)
        self.assertEqual(len(aliases), 2)
        self.assertNotIn("docs__read", aliases)
        for name, pair in aliases.items():
            self.assertRegex(name, r"^[A-Za-z0-9_-]{1,64}$")
            reply = json.dumps(dict(output=[dict(type="function_call", name=name)])).encode()
            item = json.loads(codex_tools.restore(reply, aliases))["output"][0]
            self.assertEqual((item["namespace"], item["name"]), pair)

    def test_unauthorized_model_and_duplicate_tools_rejected_before_forwarding(self):
        for request in [dict(model="other", tools=[namespace()]),
                        dict(model=MODEL, tools=[namespace(), namespace()])]:
            handler, connect = relay(request)
            handler.send_error.assert_called_once_with(400)
            connect.assert_not_called()

    def test_other_provider_or_no_namespace_preserves_wire_bytes(self):
        for url, tools in [(OTHER, [namespace()]), (SF, [dict(type="function", name="list")])]:
            request = dict(model=MODEL, tools=tools)
            reply = b'data: {"item":{"type":"function_call","name":"docs__list"}}\n\n'
            handler, connect = relay(request, reply, url)
            self.assertEqual(connect.return_value.request.call_args.args[2], json.dumps(request).encode())
            self.assertEqual(handler.wfile.getvalue(), reply)

    @patch.object(protocols, "ThreadingHTTPServer")
    def test_cli_overrides_only_for_siliconflow_codex(self, http):
        http.return_value.__enter__.return_value.server_port = 12345
        with tempfile.TemporaryDirectory() as tmp:
            for url in (SF, OTHER):
                cmd = ["codex", "exec", "--model", MODEL]
                profile = dict(id="test", url=url)
                with protocols.task_endpoint(profile, "codex", MODEL, {}, cmd, Path(tmp)):
                    self.assertEqual("features.apps=false" in cmd, url == SF)
                    self.assertEqual("analytics.enabled=false" in cmd, url == SF)
                    self.assertIn('model_provider="fa"', cmd)
