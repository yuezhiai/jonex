import type { DocPhase } from './docPhase';
import { isLlmWikiType } from './kbType';

export interface FailureReasonInput {
  phase: DocPhase | null;
  /** 后端 `error_code`（如 `err.kb.task_center.step_timeout`）。 */
  errorCode?: string | null;
  /** `error_code` 的占位符参数（如 `{step, seconds}`）。 */
  errorParams?: Record<string, unknown> | null;
  /** 解析失败的兜底文案（后端 `error_message`）。 */
  errorMessage?: string | null;
  /** 编译失败的兜底文案（lightrag）。 */
  ontologyError?: string | null;
  /** 编译失败的兜底文案（llm-wiki）。 */
  llmWikiCompileError?: string | null;
  kbType?: string | null;
  /** `i18n.exists`：词条不认识时回落到后端给的兜底文案，绝不把 key 漏到界面。 */
  hasMessage: (key: string) => boolean;
  translate: (key: string, params?: Record<string, unknown>) => string;
}

/**
 * 失败态的 hover 文案（2026-11-27 抽成纯函数，便于单测钉「代号优先、兜底其次」）。
 *
 * - 只对 `parse_failed` / `compile_failed` 给文案；
 * - **代号优先**：后端存的是代号 + 参数，前端按当前语言渲染（超时这类文案才跟语言走）；
 * - 代号不在词表里 → 回落后端给的 `error_message` / 编译错误原文，不看原始 key；
 * - 都没有 → `undefined`（徽章不挂 tooltip）。
 */
export function failureReasonText(input: FailureReasonInput): string | undefined {
  const {
    phase,
    errorCode,
    errorParams,
    errorMessage,
    ontologyError,
    llmWikiCompileError,
    kbType,
    hasMessage,
    translate,
  } = input;
  if (phase !== 'parse_failed' && phase !== 'compile_failed') return undefined;

  const fallback =
    phase === 'parse_failed'
      ? errorMessage
      : isLlmWikiType(kbType)
        ? llmWikiCompileError
        : ontologyError;

  if (errorCode && hasMessage(errorCode)) {
    const params = { ...(errorParams ?? {}) };
    // `step` 存的是**机器代号**（parse / compile），界面换成本地文案再插值；
    // 未知代号原样保留（排查时看到代号比看到空更好）。
    if (typeof params.step === 'string') {
      const stepKey = `domainKnowledge.statusStep.${params.step}`;
      if (hasMessage(stepKey)) params.step = translate(stepKey);
    }
    return translate(errorCode, params);
  }
  return fallback ?? undefined;
}
