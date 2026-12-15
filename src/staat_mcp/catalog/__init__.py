"""Tools, backends and apps as data: the published catalog of agent-workspace-api, served next to the
code tools.

    specs.py       BackendSpec, ToolSpec, AppSpec: the records, and the "${args.x}" templates
    snapshot.py    Catalog: fetches the published catalog in the background, keeps the last good one
    tool.py        CatalogProvider + DeclarativeTool: the catalog tools on the MCP side
    apps.py        CatalogAppsProvider: the catalog apps as ui:// resources (MCP Apps)
    test_route.py  POST /catalog/test: try a draft tool as the caller (catalog.admin_users only)

Off unless catalog.enabled is true; the server is then exactly the code tools of features/.
"""
