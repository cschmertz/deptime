# site/ — rename-map pages and landing page (DT-GTM-01, DT-GTM-02)

Static pages generated **from the index**, never written by hand. That way every fact (removed symbol, version boundary, replacement) traces back to the same data the MCP tools serve.

Generator: `uv run python -m deptime.site build --out site/dist [--index PATH] [--base-url URL]` (`src/deptime/site.py`). For each migration below, between the newest release of the old series and the newest of the new one, it:
1. lists the names and arguments that were removed, moved or deprecated and what the index says replaces them (the library's deprecation text, the project's migration guide as a curated hint, or the same object at another path), with the evidence quoted and escaped;
2. lists the module-level names removed with no stated replacement;
3. writes one page per migration, `index.html`, `llms.txt` and, with `--base-url`, `sitemap.xml`.

The maps, `MIGRATIONS` in `src/deptime/site.py` (a new one goes there and here):

| Page | From |
|---|---|
| MCP Python SDK 1.x → 2.x | `mcp` |
| LangChain 0.3 → 1.x | `langchain`, `langchain-core` |
| google-generativeai → google-genai | `google-generativeai`'s curated hints |
| pydantic v1 → v2 | `pydantic` |
| openai 0.x → 1.x | `openai` |
| httpx 0.27 → 0.28 | `httpx` |
| NumPy 1.x → 2.0 | `numpy` |
| pandas 1.x → 2.x | `pandas` |
| pandas 2.x → 3.x | `pandas` |
| Polars 0.20 → 1.x | `polars` |
| Polars 1.x → 2.x | `polars` |
| Gradio 3.x → 4.x | `gradio` |
| Gradio 4.x → 5.x | `gradio` |
| Gradio 5.x → 6.x | `gradio` |
| FastMCP 2.x → 3.x | `fastmcp` |
| FastMCP 3.x → 4.x | `fastmcp` |
| Pydantic AI 1.x → 2.x | `pydantic-ai-slim` |
| huggingface_hub 0.x → 1.x | `huggingface-hub` |
| Pillow 9.x → 10.x | `pillow` |
| urllib3 1.x → 2.x | `urllib3` |
| marshmallow 3.x → 4.x | `marshmallow` |
| Werkzeug 2.x → 3.x | `werkzeug` |
| pypdf 3.x → 4.x | `pypdf` |

Published at <https://cschmertz.github.io/deptime/> (GitHub Pages) by `.github/workflows/pages.yml`, after every index build and
when the generator changes. Nothing here is deployed by hand.
