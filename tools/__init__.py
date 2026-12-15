"""Tool integrations that need more than one module.

`browser/` is the browsing tool: one interface, two engines (`custom` and
`browseruse`), selected in `config/server.json`. `websearch/` is the web search
tool: one interface, one file per provider. `tls-dev/` holds developer scripts,
not importable Python.
"""
