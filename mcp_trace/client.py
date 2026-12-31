"""Trace an MCP tool call so that a failed tool looks like a failure.

MCP answers a failed tool call with a normal response: HTTP 200, and
`isError: true` inside the result. A monitor that reads status codes counts it
as a success. This client reads the body, and it sends the caller's W3C trace
context in `_meta` so the server's span joins the same trace.

The official Python SDK does this for you from version 2.4. Use this shape in a
gateway, a proxy or a hand-written client.
"""

from __future__ import annotations

from typing import Any, Callable

from opentelemetry import propagate, trace
from opentelemetry.trace import SpanKind, StatusCode

tracer = trace.get_tracer("mcp_trace")

# Sends one JSON-RPC message, returns the HTTP status and the decoded body.
Transport = Callable[[dict[str, Any]], "tuple[int, dict[str, Any]]"]


def call_tool(send: Transport, tool: str, arguments: dict[str, Any], request_id: int = 1) -> dict[str, Any]:
    attributes = {
        "mcp.method.name": "tools/call",
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": tool,
        "jsonrpc.request.id": str(request_id),
    }
    with tracer.start_as_current_span(f"tools/call {tool}", kind=SpanKind.CLIENT, attributes=attributes) as span:
        meta: dict[str, Any] = {}
        propagate.inject(meta)
        message = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments, "_meta": meta},
        }
        try:
            status, body = send(message)
        except Exception as error:
            span.set_attribute("error.type", type(error).__qualname__)
            raise
        span.set_attribute("http.response.status_code", status)

        failure = _failure(status, body)
        if failure:
            span.set_attribute("error.type", failure)
            span.set_status(StatusCode.ERROR)
        return body


def _failure(status: int, body: dict[str, Any]) -> str | None:
    """Name what went wrong, or None if nothing did. A JSON-RPC code says more than the HTTP status."""
    error, result = body.get("error"), body.get("result")
    if isinstance(error, dict) and "code" in error:
        return str(error["code"])
    if status >= 400:
        return str(status)
    if not isinstance(result, dict):
        return "invalid_response"
    return "tool_error" if result.get("isError") else None
