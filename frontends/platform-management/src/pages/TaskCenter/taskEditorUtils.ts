import type { ApiError } from '@jonex/shared-lib';
import type { FieldSpec, FlowConfig, FlowStep } from '../../api/taskCenterDefinitions';

/** 编辑器里的一个流程入参。数组而不是对象：名字要能边输入边改，对象键做不到。 */
export interface StartInput {
  name: string;
  spec: FieldSpec;
}

/** 编辑器里的一个结束节点产出声明（只声明，不引用上游）。 */
export interface EndOutput {
  name: string;
  spec: FieldSpec;
}

/** 编辑器里的一个步骤。页面态，保存时再展开成 `FlowStep`。 */
export interface StepState {
  nodeId: string;
  stepCode: string;
  timeoutSeconds: number;
  maxRetries: number;
  onRetryExhausted: 'terminate';
  downstreamOnRetry: boolean;
  downstreamOnStop: boolean;
  /**
   * catalog 字段名 → 绑定值。
   * 常见形态是字符串表达式（`@task.inputs.x` / `@node.outputs.y`），但后端契约
   * 也允许 JSON 常量与多来源数组；这些原值必须原样保留，不能因编辑器只认字符串而丢。
   */
  bindings: Record<string, unknown>;
}

export const TASK_INPUT_PREFIX = '@task.inputs.';

/**
 * 开始入参的可选类型：执行接口只收**一个文件**，界面再收窄到三种。
 *
 * `boolean` / `object` / `array` 不再开放 —— 手动执行只需要「文件 + 字符串/数字参数」，
 * 少给选项能避开「选了却存不进 / 跑不通」的形态。
 */
export const START_INPUT_TYPES = ['string', 'number', 'file'];

/**
 * 变量名的合法格式，与后端引用解析器同口径（`expressions.py` 的 `_SEGMENT_RE`）：
 * 以字母或下划线开头，之后只允许字母、数字、下划线、连字符。
 * 名字不合法时 `@task.inputs.<name>` 解析不出来，发版才会被拒 —— 提前在这里拦。
 */
export const VARIABLE_NAME_RE = /^[A-Za-z_][A-Za-z0-9_-]*$/;

/** 抽象类型标记：不展开子字段的 object / array 必须显式写 `abstract: true`（N17 的豁免条件）。 */
export const isAbstractType = (type: string): boolean => type === 'object' || type === 'array';

/** 切换类型时整份重建 spec：不把上一个类型的 `abstract` / `properties` / `items` 留下来。 */
export const fieldSpecFor = (type: string, required = false): FieldSpec => ({
  type,
  ...(required ? { required: true } : {}),
  ...(isAbstractType(type) ? { abstract: true } : {}),
});

/** 类型的展示文案：文档口径把抽象形态写作 `Object` / `Array<Object>`。 */
export const fieldTypeLabel = (spec: Pick<FieldSpec, 'type' | 'abstract'>): string => {
  if (spec.type === 'object' && spec.abstract) return 'Object';
  if (spec.type === 'array' && spec.abstract) return 'Array<Object>';
  return spec.type;
};

/**
 * 绑定候选按**变量类型**精确过滤：只列 `type` 相同的来源。
 *
 * 后端 N12 按「标量 / file / 数组」三桶判（标量之间可互绑），前端收得更严：
 * 绑错的后果是运行期拿到类型不符的值被丢掉，下拉里从来用不上的候选只会增加误选。
 */
export const sameType = (left: string | undefined, right: string | undefined): boolean =>
  Boolean(left) && left === right;

export const isNotFound = (e: unknown): boolean => (e as { status?: number } | undefined)?.status === 404;

export const isBindingEmpty = (value: unknown): boolean =>
  value === undefined || value === null || (typeof value === 'string' && value.trim() === '');

export const formatBindingValue = (value: unknown): string => {
  if (value === undefined || value === null) return '—';
  if (typeof value === 'string') return value || '—';
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
};

export const REMOVED_BINDING = Symbol('removed-binding');

export const isPlainRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

/** 递归改写绑定中的字符串引用（覆盖数组 / 对象内的嵌套表达式）。 */
export function mapBindingStrings(value: unknown, replace: (text: string) => string): unknown {
  if (typeof value === 'string') return replace(value);
  if (Array.isArray(value)) return value.map((item) => mapBindingStrings(item, replace));
  if (isPlainRecord(value)) {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, mapBindingStrings(item, replace)]),
    );
  }
  return value;
}

/** 递归移除以 `shouldRemove` 命中的引用；仅当容器因此被删空时整体移除。 */
export function filterBindingStrings(
  value: unknown,
  shouldRemove: (text: string) => boolean,
): unknown | typeof REMOVED_BINDING {
  if (typeof value === 'string') return shouldRemove(value) ? REMOVED_BINDING : value;
  if (Array.isArray(value)) {
    const next: unknown[] = [];
    let changed = false;
    for (const item of value) {
      const mapped = filterBindingStrings(item, shouldRemove);
      if (mapped === REMOVED_BINDING) {
        changed = true;
        continue;
      }
      if (mapped !== item) changed = true;
      next.push(mapped);
    }
    if (!changed) return value;
    return next.length === 0 ? REMOVED_BINDING : next;
  }
  if (isPlainRecord(value)) {
    const entries: [string, unknown][] = [];
    let changed = false;
    for (const [key, item] of Object.entries(value)) {
      const mapped = filterBindingStrings(item, shouldRemove);
      if (mapped === REMOVED_BINDING) {
        changed = true;
        continue;
      }
      if (mapped !== item) changed = true;
      entries.push([key, mapped]);
    }
    if (!changed) return value;
    return entries.length === 0 ? REMOVED_BINDING : Object.fromEntries(entries);
  }
  return value;
}

export function mapStepBindings(
  bindings: Record<string, unknown>,
  transform: (value: unknown) => unknown | typeof REMOVED_BINDING,
): Record<string, unknown> {
  const entries: [string, unknown][] = [];
  for (const [field, value] of Object.entries(bindings)) {
    const mapped = transform(value);
    if (mapped !== REMOVED_BINDING) entries.push([field, mapped]);
  }
  return Object.fromEntries(entries);
}

export const isNodeOutputRefTo = (text: string, removedIds: Set<string>): boolean => {
  const match = /^@([^.]+)\.outputs(?:\.|$)/.exec(text);
  return Boolean(match && removedIds.has(match[1]));
};

export const isTaskInputRefTo = (text: string, name: string): boolean => {
  const ref = `${TASK_INPUT_PREFIX}${name}`;
  return text === ref || text.startsWith(`${ref}.`);
};

/** 保存被拒时后端把校验问题放在 `error_details.issues`，逐条展示比一句「保存失败」有用。 */
export function saveErrorMessage(e: unknown, fallback: string): string {
  const issues = (e as ApiError).errorDetails?.issues;
  if (Array.isArray(issues) && issues.length > 0) return issues.join('；');
  return e instanceof Error && e.message ? e.message : fallback;
}

/**
 * 某个步骤最终生效的输入绑定。
 *
 * 知识编译的输入**不自由绑定**：`chunks` / `document_id` 固定取「文档解析」的产出，
 * `knowledge_id` 沿用解析那一步的来源（通常就是流程入参）。展示、校验、保存都用这份
 * 推导结果，解析节点改来源时编译自动跟着变，不会出现两处不一致。
 */
export function bindingsFor(steps: StepState[], step: StepState): Record<string, unknown> {
  if (step.stepCode !== 'compile') return step.bindings;
  const parseStep = steps.find((item) => item.stepCode === 'parse');
  if (!parseStep) return step.bindings;
  const knowledgeBinding =
    parseStep.bindings.knowledge_id ?? parseStep.bindings.knowledge_base_id;
  return {
    chunks: `@${parseStep.nodeId}.outputs.chunks`,
    document_id: `@${parseStep.nodeId}.outputs.document_id`,
    // 旧契约里知识库入参叫 knowledge_base_id，运行时由 `_fill_inputs` 归一化；
    // 编译沿用解析那一步的来源，两种键名都认
    knowledge_id: typeof knowledgeBinding === 'string' ? knowledgeBinding : '',
  };
}

/**
 * 页面态 → 后端契约。**不做校验**：脏检查与保存共用这一份序列化，
 * 才能保证「载入时的快照」和「此刻的配置」用同一把尺子比较。
 */
export function serializeConfig(
  startInputs: StartInput[],
  steps: StepState[],
  endOutputs: EndOutput[],
): FlowConfig {
  const nodeIds = steps.map((step) => step.nodeId);
  const flowSteps: FlowStep[] = steps.map((step, index) => ({
    node_id: step.nodeId,
    step_code: step.stepCode,
    // 画布是单链：上一个节点是唯一依赖，下一个节点是唯一后继
    depends_on: index === 0 ? [] : [nodeIds[index - 1]],
    next_steps: index === nodeIds.length - 1 ? [] : [nodeIds[index + 1]],
    sort: index + 1,
    timeout_seconds: step.timeoutSeconds,
    max_retries: step.maxRetries,
    on_retry_exhausted: step.onRetryExhausted,
    downstream_on_retry: step.downstreamOnRetry,
    downstream_on_stop: step.downstreamOnStop,
    bind_inputs: Object.fromEntries(
      Object.entries(bindingsFor(steps, step)).filter(([, value]) => !isBindingEmpty(value)),
    ),
  }));

  return {
    start: {
      node_id: 'start',
      inputs: Object.fromEntries(
        startInputs.map((item) => [item.name.trim(), { ...item.spec, required: item.spec.required === true }]),
      ),
    },
    steps: flowSteps,
    end: {
      node_id: 'end',
      outputs: Object.fromEntries(
        endOutputs.map((item) => [item.name.trim(), { ...item.spec, required: item.spec.required === true }]),
      ),
    },
  };
}
