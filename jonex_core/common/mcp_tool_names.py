"""MCP 公开工具名的唯一权威清单。

平台侧保存领域服务的 Tool 配置时，需要拒绝与 MCP 公开工具重名
（``capabilities/platform/services/mcp_service.py::save_tool_config``）：
两个命名空间出现在同一产品界面，重名会让「服务发布的 tool」看起来像是
覆盖了某个内置工具。

MCP Server 侧另有漂移测试（``mcp_server/tests/test_registration_parity.py``）
保证实际注册的工具集与本清单逐名一致；新增/删除/改名工具时，
本文件与注册处必须同步修改，否则测试失败。

本模块刻意保持零依赖：``mcp_server`` 的测试按文件路径直接加载它，
不触发 ``jonex_core.common`` 包的初始化。
"""

# 25 个公开工具（与 tools/list 输出一致，顺序无关）。
MCP_PUBLIC_TOOL_NAMES = frozenset(
    {
        # 文档上传
        "confirm_upload",
        "generate_upload_url",
        "get_upload_status",
        "list_documents",
        # 检索反馈与检索
        "submit_search_feedback",
        "search_ontology",
        "search_deep",
        "search_llmwiki",
        "search_jonex_wiki",
        "search_mix",
        "read_source",
        # 领域服务目录
        "list_domain_services",
        # 本体浏览
        "list_ontology_entity_types",
        "list_ontology_instances",
        "expand_ontology_neighbors",
        # Wiki 浏览
        "list_wiki_topics",
        "list_wiki_pages",
        "read_wiki_page",
        "expand_wiki_links",
        "list_wiki_claims",
        # 结构化数据
        "list_data_sources",
        "ask_data",
        "ask_data_multi",
        "ask_metric",
        "get_schema",
    }
)
