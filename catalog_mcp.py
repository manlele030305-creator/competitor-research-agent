"""Read-only MCP stdio server for the project's dated public-source excerpts."""

import hashlib
import json
import sys
from pathlib import Path
from unicodedata import normalize

from research_tools import search_sources, validate_sources


PROTOCOL = "2025-11-25"
CATALOG = Path(__file__).with_name("data") / "mcp_catalog.json"
CONNECTORS = {
    "ecommerce_rules": ("电商售后规则", "京东自营、天猫的退货期限与运费", {"京东", "天猫"}),
    "video_memberships": ("视频会员权益", "爱奇艺、芒果TV的会员档位与设备登录规则", {"爱奇艺", "芒果TV"}),
}
ALIASES = {"京东自营": "京东", "jd": "京东", "jd.com": "京东", "tmall": "天猫",
           "iqiyi": "爱奇艺", "爱奇艺视频": "爱奇艺", "芒果tv": "芒果TV", "mgtv": "芒果TV"}
SCHEMA = {
    "type": "object", "required": ["products", "question"], "additionalProperties": False,
    "properties": {
        "products": {"type": "array", "minItems": 1, "maxItems": 8, "uniqueItems": True,
                     "items": {"type": "string", "minLength": 1, "maxLength": 120}},
        "question": {"type": "string", "minLength": 1, "maxLength": 16000},
    },
}


def query_catalog(tool, args):
    products, question = args.get("products"), args.get("question")
    if (set(args) != {"products", "question"} or not isinstance(products, list)
            or not 1 <= len(products) <= 8 or not isinstance(question, str)
            or not 1 <= len(question.strip()) <= 16000
            or any(not isinstance(p, str) or not 1 <= len(p.strip()) <= 120 for p in products)
            or len(set(products)) != len(products)):
        raise ValueError("请提供研究问题和 1 至 8 个产品名。")
    sources = validate_sources(json.loads(CATALOG.read_text(encoding="utf-8")))
    indexed = {card["id"]: card for card in sources}
    cards = []
    for product in products:
        normalized = normalize("NFKC", product.strip()).casefold().replace(" ", "")
        canonical = ALIASES.get(normalized, product.strip())
        if canonical not in CONNECTORS[tool][2]:
            continue
        # A product name alone must not make an unrelated excerpt eligible.
        subject = question.casefold()
        for name in sorted({*products, *ALIASES, *CONNECTORS[tool][2]}, key=len, reverse=True):
            subject = subject.replace(name.casefold(), "")
        for match in search_sources(sources, canonical, subject):
            card = dict(indexed[match["id"]], source_kind="public_report_excerpt", product=product)
            if product != canonical:
                card["id"] += "-" + hashlib.sha256(product.encode()).hexdigest()[:10]
            cards.append(card)
    return cards


def serve(input_stream, output_stream):
    initialized = ready = False
    for line in input_stream:
        request_id = None
        try:
            msg = json.loads(line)
            if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
                raise ValueError("Invalid request")
            request_id, method = msg.get("id"), msg.get("method")
            params = msg.get("params", {})
            if request_id is None:
                if method == "notifications/initialized" and initialized:
                    ready = True
                continue
            if method == "initialize":
                initialized = True
                result = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                          "serverInfo": {"name": "research-catalog", "version": "1.0"}}
            elif method == "ping":
                result = {}
            elif not ready:
                raise ValueError("Initialize the session first")
            elif method == "tools/list":
                result = {"tools": [{"name": key, "title": name, "description": description,
                                     "inputSchema": SCHEMA, "annotations": {"readOnlyHint": True}}
                                    for key, (name, description, _) in CONNECTORS.items()]}
            elif method == "tools/call" and isinstance(params, dict) and params.get("name") in CONNECTORS:
                args = params.get("arguments")
                if not isinstance(args, dict):
                    raise ValueError("Invalid tool arguments")
                cards = query_catalog(params["name"], args)
                result = {"content": [{"type": "text", "text": json.dumps(cards, ensure_ascii=False)}]}
            else:
                raise LookupError("Unknown method or tool")
            response = {"result": result}
        except json.JSONDecodeError:
            response = {"error": {"code": -32700, "message": "Parse error"}}
        except (ValueError, LookupError, TypeError) as error:
            response = {"error": {"code": -32601 if isinstance(error, LookupError) else -32602,
                                  "message": str(error)}}
        response.update(jsonrpc="2.0", id=request_id)
        output_stream.write(json.dumps(response, ensure_ascii=False).encode("utf-8") + b"\n")
        output_stream.flush()


if __name__ == "__main__":
    serve(sys.stdin.buffer, sys.stdout.buffer)
