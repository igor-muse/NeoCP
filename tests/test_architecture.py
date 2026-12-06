"""Guards for the package layout: the MCP contract of every tool and the direction of imports."""
import ast
import asyncio
import json
from pathlib import Path

from neocp import server as S
from neocp.clients.directaccess import DirectAccess, da

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "neocp"
CONTRACT = Path(__file__).parent / "data" / "tool_contract.json"


def _contract():
    out = {}
    for t in asyncio.run(S.mcp.list_tools()):
        schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema")
        props = schema.get("properties", {})
        out[t.name] = {"description": t.description,
                       "params": {k: props[k].get("default", "<required>") for k in sorted(props)},
                       "required": sorted(schema.get("required", []))}
    return out


def test_tool_contract_unchanged():
    """Every tool keeps its name, description, parameters and defaults (update tests/data/tool_contract.json
    on purpose when a tool is added or changed)."""
    want = json.loads(CONTRACT.read_text(encoding="utf-8"))
    got = _contract()
    assert sorted(got) == sorted(want), {"missing": sorted(set(want) - set(got)), "new": sorted(set(got) - set(want))}
    for name in want:
        assert got[name] == want[name], name


def test_resources_and_prompts():
    res = sorted(str(r.uri) for r in asyncio.run(S.mcp.list_resources()))
    prompts = sorted(p.name for p in asyncio.run(S.mcp.list_prompts()))
    assert res == ["neocp://commands", "neocp://drum-map"]
    assert prompts == ["mix_check", "produce_track", "transcribe_reference"]


def test_server_reexports_every_tool():
    for name in _contract():
        assert callable(getattr(S, name, None)), name


def _imports(path):
    """Modules a file imports, as dotted names inside neocp (relative imports resolved)."""
    mod = ".".join(path.relative_to(ROOT).with_suffix("").parts)
    pkg = mod.rsplit(".", 1)[0]
    out = set()
    for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(n, ast.ImportFrom):
            if n.level:
                base = pkg.split(".")
                base = base[: len(base) - (n.level - 1)]
                target = ".".join(base + ([n.module] if n.module else []))
            else:
                target = n.module or ""
            if n.module is None or target == "neocp":
                out |= {f"{target}.{a.name}" for a in n.names}
            else:
                out.add(target)
        elif isinstance(n, ast.Import):
            out |= {a.name for a in n.names}
    return {m for m in out if m.startswith("neocp")}


def _layer(m):
    if m.startswith("neocp.tools") or m == "neocp.server":
        return "tools"
    if m.startswith("neocp.clients"):
        return "clients"
    if m == "neocp.app":
        return "app"
    return m


def test_import_direction():
    """tools -> clients -> bridge; nothing below imports the tools, analysis never touches Cubase."""
    analysis = {"audio", "voice", "music", "genres", "transcribe", "render", "automation"}
    for path in PKG.rglob("*.py"):
        mod = ".".join(path.relative_to(ROOT).with_suffix("").parts)
        deps = _imports(path)
        layer = _layer(mod)
        if layer == "clients":
            bad = [d for d in deps if _layer(d) == "tools"]
            assert not bad, (mod, bad)
        if layer == "app":
            assert not [d for d in deps if _layer(d) in ("tools", "clients")], mod
        if path.parent == PKG and path.stem in analysis:
            bad = [d for d in deps if d.split(".")[1] in ("app", "bridge", "server", "tools", "clients", "link")]
            assert not bad, (mod, bad)
        if layer == "tools" and mod != "neocp.server":
            assert "neocp.server" not in deps, mod


class _FakeBridge:
    def __init__(self, pages=None):
        self.calls = []
        self.pages = pages or {}

    def request(self, op, timeout=5.0, **params):
        self.calls.append((op, params))
        if op == "da_params":
            n = self.pages.get(params.get("offset", 0), 0)
            return {"params": [{"tag": params.get("offset", 0) + i, "title": "p", "value": 0.5, "display": "x",
                                "units": "", "extra": 1} for i in range(n)]}
        return {"op": op}


def test_directaccess_client_maps_operations():
    fb = _FakeBridge()
    c = da(fb)
    assert isinstance(c, DirectAccess)
    c.tree(root="mixconsole", depth=1)
    c.find(root="selected", text="Gain")
    c.set(root="selected", object_id=3, tag=7, value=0.25)
    c.plugin_slots(root="selected", depth=5)
    c.reset_plugin(root="selected", object_id=9)
    assert [op for op, _ in fb.calls] == ["da_tree", "da_find", "da_set", "da_plugin_slots", "da_reset_plugin"]
    assert fb.calls[2][1] == {"root": "selected", "object_id": 3, "tag": 7, "value": 0.25}


def test_directaccess_reads_all_parameter_pages():
    fb = _FakeBridge(pages={0: 64, 64: 64, 128: 10})
    got = da(fb).all_params(42, 138)
    assert len(got) == 138 and got[-1]["tag"] == 137
    assert set(got[0]) == {"tag", "title", "value", "display", "units"}
    assert [p["offset"] for _, p in fb.calls] == [0, 64, 128]
