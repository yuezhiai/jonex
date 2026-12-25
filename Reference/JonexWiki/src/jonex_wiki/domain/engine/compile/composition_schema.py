"""Wire contract shared with the knowledge-base service. No engine imports."""
import json
from typing import Literal, Optional

from pydantic.v1 import BaseModel, Field, StrictBool, StrictStr, root_validator, validator


def label(value: str) -> str:
    text = value.strip()
    if not text or len(text) > 40 or not text.isprintable():
        raise ValueError("栏目和关键词应为 1 至 40 个可打印字符")
    return text


class StrictModel(BaseModel):
    class Config:
        extra = "forbid"


class ColumnRule(StrictModel):
    include: list[StrictStr] = Field(default_factory=list, max_items=20)
    exclude: list[StrictStr] = Field(default_factory=list, max_items=20)

    _terms = validator("include", "exclude", each_item=True, allow_reuse=True)(label)


class CompositionPlan(StrictModel):
    field: StrictStr = ""
    secondary: Literal["none", "topic", "workflow", "source", "field"] = "none"
    secondary_field: StrictStr = ""
    object_field: StrictStr = ""
    cross_source: StrictBool = False
    layout: Literal["auto", "encyclopedia", "comparison", "faq", "custom"] = "auto"
    sections: list[StrictStr] = Field(default_factory=list, max_items=16)
    multiple: StrictBool = True
    rules: dict[StrictStr, ColumnRule] = Field(default_factory=dict)
    pins: dict[StrictStr, list[StrictStr]] = Field(default_factory=dict)

    _sections = validator("sections", each_item=True, allow_reuse=True)(label)

    @validator("field", "secondary_field", "object_field")
    def _field(cls, value):
        return label(value) if value else ""

    @validator("pins")
    def _paths(cls, pins):
        if len(pins) > 200:
            raise ValueError("一次最多指定 200 篇文章")
        for path, names in pins.items():
            if (not path.startswith("articles/authored/") or not path.endswith(".md")
                    or len(path) > 512 or not path.isprintable() or "\\" in path
                    or any(p in {"", ".", ".."} for p in path.split("/"))
                    or path.split("/")[-1] in {"index.md", "coverage.md"}
                    or not names or len(set(names)) != len(names)):
                raise ValueError("文章路径或归属无效")
        return pins


class WikiContentComposition(StrictModel):
    directory: Literal["auto", "topic", "workflow", "custom", "field", "source"] = "auto"
    articles: Literal["auto", "item", "topic", "source", "object"] = "auto"
    columns: list[StrictStr] = Field(default_factory=list, max_items=12)
    reader: StrictStr = Field(default="", max_length=500)
    plan: Optional[CompositionPlan] = None

    _columns = validator("columns", each_item=True, allow_reuse=True)(label)

    @validator("reader")
    def _trim_reader(cls, value):
        return value.strip()

    @root_validator(skip_on_failure=True)
    def _validate_plan(cls, values):
        directory, articles = values["directory"], values["articles"]
        columns, plan = values["columns"], values["plan"]
        if directory == "custom" and not columns:
            raise ValueError("自定栏目至少需要一个栏目名称")
        if plan is None:
            if directory in ("field", "source") or articles in ("object", "source"):
                raise ValueError("缺少编排设置")
            values["columns"] = list(dict.fromkeys(columns)) if directory == "custom" else []
            return values
        if ((directory == "custom") != bool(columns) or len(set(columns)) != len(columns)
                or "待归类" in columns):
            raise ValueError("请使用互不重复的自定栏目，待归类为系统保留名称")
        if ((directory == "field") != bool(plan.field)
                or (plan.secondary == "field") != bool(plan.secondary_field)
                or (articles == "object") != bool(plan.object_field)):
            raise ValueError("请指定分类或文章对象所用的字段")
        if plan.cross_source and articles != "object":
            raise ValueError("跨资料合篇需要明确的对象标识字段")
        if directory == plan.secondary and plan.field == plan.secondary_field:
            raise ValueError("一、二级目录不能相同")
        if (plan.layout == "custom") != bool(plan.sections) or len(set(plan.sections)) != len(plan.sections):
            raise ValueError("自定章节须填写且不能重复")
        if (set(plan.rules) - set(columns)
                or any(set(names) - set(columns) or (not plan.multiple and len(names) > 1)
                       for names in plan.pins.values())):
            raise ValueError("规则或指定归属引用了无效栏目")
        if len(json.dumps(plan.dict(), ensure_ascii=False).encode()) > 32000:
            raise ValueError("编排规则过长，请精简关键词或指定归属")
        return values


class PreviewComposition(StrictModel):
    composition: WikiContentComposition
    instruction: StrictStr = Field(default="", max_length=1500)
    sample: StrictStr = Field(default="", max_length=8000)
    trial_path: StrictStr = Field(default="", max_length=512)
    revision: StrictStr = Field(default="", max_length=128)
    offset: int = Field(default=0, ge=0, le=1000000)
