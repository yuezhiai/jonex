"""两类模态目标的 prompt（spec §5.6）。

**本期引擎内置，不走 KB 下发** —— `prompt_ids` 那条通道只存在于旧链路
（平台 → atomic-rag），新引擎的 `insert` action 只认 `document_id` / `file_url`
（spec §11 与 P3a spec §10 的关系表）。

两段式输出格式（自然语言 + JSON）是 D5 定的形态，```` ```json ```` 围栏让
`domain/modality/content.py::_split_reply` 能稳定切分。
"""

from __future__ import annotations

_SHARED_TAIL = """
按下面两段输出，不要有别的内容：
第一段：一到三句自然语言，把图里的关键信息讲清楚（供检索用）。
第二段：```json 围栏包住的 JSON 对象（供结构化消费）。

数值按刻度估读，不确定的在 JSON 的 `uncertain` 数组里说明；不要编造图里没有的数据。
"""

CHART_PROMPT = """这是一张图表。抽出**结构化数据**，不是泛泛描述。

JSON 用这些字段（没有的省略，不要编）：
chart_type / title / x_axis{label,unit,values} / y_axis{label,unit,range} /
series[{name,points:[[x,y],…]}] / annotations / uncertain
""" + _SHARED_TAIL

IMAGE_PROMPT = """描述这张图的内容。

JSON 用这些字段（没有的省略，不要编）：
subject / kind（photo|diagram|schematic|logo|other）/ labels（图里出现的文字标注）/
visible_text / uncertain
""" + _SHARED_TAIL


def chart_prompt(caption: str | None) -> str:
    """`caption` 是**标题不是内容**（P2 §5.7）—— 作上下文喂给模型，
    绝不用它替代 VLM 的输出。"""
    if caption and caption.strip():
        return f"{CHART_PROMPT}\n图的标题/注记（仅供参考，可能不完整）：{caption.strip()}"
    return CHART_PROMPT


def image_prompt(caption: str | None) -> str:
    if caption and caption.strip():
        return f"{IMAGE_PROMPT}\n图的标题/注记（仅供参考，可能不完整）：{caption.strip()}"
    return IMAGE_PROMPT
