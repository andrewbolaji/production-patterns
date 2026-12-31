import unittest

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from mcp_trace.client import call_tool

exporter = InMemorySpanExporter()
provider = TracerProvider()
provider.add_span_processor(SimpleSpanProcessor(exporter))
trace.set_tracer_provider(provider)


def answer(status, **body):
    return lambda message: (status, {"jsonrpc": "2.0", "id": message["id"], **body})


def tool_result(text, is_error):
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


class McpTraceTest(unittest.TestCase):
    def setUp(self):
        exporter.clear()

    def span(self):
        (span,) = exporter.get_finished_spans()
        return span

    def test_a_failed_tool_inside_http_200_is_an_error(self):
        reply = call_tool(answer(200, result=tool_result("scope denied", True)), "query_ledger", {})
        self.assertEqual(reply["result"]["content"][0]["text"], "scope denied")
        self.assertEqual(self.span().name, "tools/call query_ledger")
        self.assertEqual(self.span().attributes["http.response.status_code"], 200)
        self.assertEqual(self.span().attributes.get("error.type"), "tool_error")
        self.assertIs(self.span().status.status_code, trace.StatusCode.ERROR)

    def test_a_good_answer_is_not_an_error(self):
        call_tool(answer(200, result=tool_result("42 rows", False)), "query_ledger", {})
        self.assertNotIn("error.type", self.span().attributes)
        self.assertIsNot(self.span().status.status_code, trace.StatusCode.ERROR)

    def test_protocol_and_http_failures_keep_their_own_code(self):
        unknown_tool = {"code": -32602, "message": "Unknown tool"}
        cases = [
            (answer(200, error=unknown_tool), "-32602"),
            (answer(400, error=unknown_tool), "-32602"),
            (answer(503), "503"),
            (answer(401, error="invalid_token"), "401"),
            (answer(200), "invalid_response"),
        ]
        for send, expected in cases:
            with self.subTest(expected):
                exporter.clear()
                call_tool(send, "query_ledger", {})
                self.assertEqual(self.span().attributes["error.type"], expected)

    def test_a_dropped_connection_is_an_error_and_still_raises(self):
        def drop(_):
            raise ConnectionError("reset by peer")

        with self.assertRaises(ConnectionError):
            call_tool(drop, "query_ledger", {})
        self.assertEqual(self.span().attributes["error.type"], "ConnectionError")
        self.assertIs(self.span().status.status_code, trace.StatusCode.ERROR)

    def test_the_server_receives_the_callers_trace(self):
        sent = []

        def send(message):
            sent.append(message)
            return 200, {"result": tool_result("ok", False)}

        with trace.get_tracer("app").start_as_current_span("handle question") as caller:
            call_tool(send, "query_ledger", {})

        span = exporter.get_finished_spans()[0]
        self.assertEqual(span.parent.span_id, caller.get_span_context().span_id)
        _, trace_id, parent_id, _ = sent[0]["params"]["_meta"]["traceparent"].split("-")
        self.assertEqual(trace_id, f"{span.context.trace_id:032x}")
        self.assertEqual(parent_id, f"{span.context.span_id:016x}")


if __name__ == "__main__":
    unittest.main()
