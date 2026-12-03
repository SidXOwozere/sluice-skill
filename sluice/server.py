"""Read-only stdio MCP adapter. Repository scope is fixed at process launch."""

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from .retrieval import EvidenceView, tool_result

FILES = {"type": "array", "maxItems": 24, "items": {"type": "string", "minLength": 1, "maxLength": 512}}
NULLABLE_INTEGER = {"anyOf": [{"type": "integer"}, {"type": "null"}]}
DELTA = {"type": "object", "required": ["complexity", "hotspot"], "properties": {
    "complexity": NULLABLE_INTEGER, "hotspot": NULLABLE_INTEGER,
}}
METRIC_ROW = {"type": "object", "required": ["metric_deltas"], "properties": {"metric_deltas": DELTA}}
HOTSPOTS = {"type": "array", "maxItems": 24, "items": METRIC_ROW}
EVIDENCE_ROW = {
    "type": "object", "required": [*METRIC_ROW["required"], "id", "repo", "path", "note"],
    "properties": {**METRIC_ROW["properties"], "id": {"type": "string"},
                   "repo": {"type": "string"}, "path": {"type": "string"}, "note": {"type": "string"}},
}
RECEIPT = {
    "bundle_id": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
    "requires_bundle": {"type": "boolean"}, "truncated": {"type": "boolean"},
}
TOOLS = [
    types.Tool(
        name="retrieve_similar_follies",
        description="Retrieve locked deltas and historical examples before planning a structural change.",
        inputSchema={
            "type": "object", "additionalProperties": False, "required": ["files", "intent"],
            "properties": {
                "files": FILES, "intent": {"type": "string", "minLength": 1, "maxLength": 500},
                "limit": {"type": "integer", "minimum": 1, "maximum": 8, "default": 5},
                "include_observed_repairs": {"type": "boolean", "default": False},
            },
        },
        outputSchema={
            "type": "object", "required": [*RECEIPT, "status", "examples", "hotspots"],
            "additionalProperties": False, "properties": {
                **RECEIPT,
                "status": {"enum": ["ok", "no_evidence"]},
                "examples": {"type": "array", "maxItems": 8, "items": EVIDENCE_ROW},
                "hotspots": HOTSPOTS,
            },
        },
        annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
    ),
    types.Tool(
        name="local_hotspots",
        description="Look up last-observed hotspot evidence for files in the bound repository.",
        inputSchema={
            "type": "object", "additionalProperties": False, "required": ["files"],
            "properties": {"files": FILES},
        },
        outputSchema={
            "type": "object", "required": [*RECEIPT, "tip", "hotspots"],
            "additionalProperties": False, "properties": {
                **RECEIPT, "tip": {"anyOf": [{"type": "string"}, {"type": "null"}]}, "hotspots": HOTSPOTS,
            },
        },
        annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
    ),
]


async def serve(index, repo, allowed_repos):
    evidence = EvidenceView(index, repo, allowed_repos)
    server = Server("sluice")

    @server.list_tools()
    async def list_tools():
        return TOOLS

    @server.call_tool()
    async def call_tool(name, arguments):
        methods = {
            "retrieve_similar_follies": evidence.retrieve,
            "local_hotspots": evidence.local_hotspots,
        }
        return types.CallToolResult.model_validate(tool_result(methods[name](**arguments)))

    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())
