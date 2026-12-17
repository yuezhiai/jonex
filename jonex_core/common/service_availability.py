"""领域服务「可检索 / 可授权」谓词的内核唯一定义点。

为什么放在内核：knowledge_base 的服务包 ``services/__init__`` 会连带引入
TBox 编辑器、解析器编排等重依赖，而 platform 镜像不带这条依赖链 —— 为了一个
布尔判定 import 别的能力，会让容器启动即 ``ModuleNotFoundError``（与
``tenant_admin`` 收进内核是同一个教训）。因此把谓词上移，knowledge_base 与
platform 都只做引用，不再各写一份。

判定口径（三处闸门共用）：

- 服务必须未软删、``status='active'``，且 ``COALESCE(enabled, 1) <> 0``；
- ``enabled`` 是 ``SmallInteger`` 且可为 NULL，只能写 ``COALESCE(enabled, 1) <> 0``，
  **不能**写 ``enabled = 1``（NULL 会被误判为停用）；
- 停用口径取「或」：页面停用按钮写 ``status``、``/disable`` 端点写 ``enabled``，
  两条写入口都要覆盖。
"""

from sqlalchemy import func

#: 单服务可用性谓词（SQL 版，参数名固定为 ``:t`` = tenant_id）。
#: 依赖它的模块改口径时必须重跑各自闸门测试。
#: ⚠️ 本常量会被 f-string 直接拼进 ``text()`` SQL：只允许静态字面量，禁止插入
#: 任何请求参数、外部注册表或格式化占位符；防漂移测试见
#: ``tests/unit/test_dynamic_sql_whitelist_lock.py``。
SERVICE_SEARCHABLE_WHERE = (
    "tenant_id=:t AND is_deleted=0 AND status='active' "
    "AND COALESCE(enabled,1)<>0"
)


def searchable_service_conditions(model) -> list:
    """ORM 版可用性谓词，供列表查询拼进 ``WHERE``（与 SQL 版同口径）。

    检索面候选过滤（``DomainServiceService.list(scope="search")``）用它把停用服务
    从下拉里剔除。改谓词必须与 :data:`SERVICE_SEARCHABLE_WHERE` 同步，否则会出现
    「列表能看到、进去 3028」的不一致。
    """
    return [model.status == "active", func.coalesce(model.enabled, 1) != 0]
