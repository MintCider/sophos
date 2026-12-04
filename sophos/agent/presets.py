"""Built-in workflow definitions.

These are ordinary graph data and may later be replaced by WebUI-authored
definitions without changing the runtime.
"""

from sophos.agent.workflow import (
    CachePolicy,
    EdgeSpec,
    ModelPolicy,
    NodeSpec,
    PortSpec,
    ToolPolicy,
    WorkflowDefinition,
)


def collector_actor_workflow() -> WorkflowDefinition:
    """Default read-collect then output-act workflow."""

    return WorkflowDefinition(
        workflow_id="collector-actor",
        revision="1",
        entry_node="collector",
        nodes=(
            NodeSpec(
                node_id="collector",
                kind="llm",
                title="信息收集",
                system_prompt="{{prompt.persona.collector}}",
                instructions=(
                    "只调用读取工具收集回答当前请求所需的信息。"
                    "收集完成后调用 complete_collection。"
                    "如果现有上下文已经足够，可以不调用任何读取工具，直接调用 complete_collection。"
                ),
                model=ModelPolicy(slot="collector", require_tool_call=True),
                tools=ToolPolicy(include_categories=("input",), exclude_names=("generate_image",)),
                cache=CachePolicy(scope="conversation"),
                input_ports=(PortSpec("initial"), PortSpec("follow_up")),
                output_ports=(
                    PortSpec(
                        "complete_collection",
                        "现有上下文和工具调用历史足以交给输出节点时调用；无需新增信息时可直接调用。",
                        model_callable=True,
                    ),
                ),
            ),
            NodeSpec(
                node_id="actor",
                kind="llm",
                title="回复",
                system_prompt="{{prompt.persona.system}}",
                instructions=(
                    "根据完整对话和工具历史完成请求。"
                    "手头已有工具直接调用；仅当缺外部或历史信息且当前无对应工具时，"
                    "才调用 request_more_information 交给收集节点。"
                ),
                model=ModelPolicy(slot="default", require_tool_call=True),
                tools=ToolPolicy(
                    include_categories=("output",),
                    include_names=(
                        "list_image_assets",
                        "check_image_queue",
                        "view_image",
                        "view_avatar",
                        "search_stickers",
                        "check_tasks",
                    ),
                ),
                cache=CachePolicy(scope="conversation"),
                input_ports=(PortSpec("collected"),),
                output_ports=(
                    PortSpec(
                        "request_more_information",
                        "需补充外部或历史信息且当前无对应工具时调用；已有工具直接调，勿回退。",
                        payload_schema={
                            "type": "object",
                            "properties": {
                                "requirements": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "需要收集节点补充的具体信息",
                                }
                            },
                            "required": ["requirements"],
                        },
                        model_callable=True,
                    ),
                    PortSpec("completed", "输出工具成功执行后由宿主触发。"),
                ),
            ),
            NodeSpec(
                node_id="done",
                kind="terminal",
                title="完成",
                input_ports=(PortSpec("input"),),
            ),
        ),
        edges=(
            EdgeSpec(
                edge_id="collection_complete",
                from_node="collector",
                from_port="complete_collection",
                to_node="actor",
                to_port="collected",
                trigger="model",
            ),
            EdgeSpec(
                edge_id="more_information_requested",
                from_node="actor",
                from_port="request_more_information",
                to_node="collector",
                to_port="follow_up",
                trigger="model",
                max_traversals=3,
            ),
            EdgeSpec(
                edge_id="response_completed",
                from_node="actor",
                from_port="completed",
                to_node="done",
                to_port="input",
                trigger="host",
            ),
        ),
    )
