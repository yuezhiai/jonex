import type { WikiCompilationState } from '@/api/domainKnowledge';

/** 活跃态（有排队/编译中任务、待解析源或进行中的 source change）才值得 5s 轮询。 */
export const WIKI_COMPILATION_ACTIVE_POLL_MS = 5000;
/** 空闲态降频到 1 分钟：保留最终一致性，避免静置页面每 5s 打一次链路口径。 */
export const WIKI_COMPILATION_IDLE_POLL_MS = 60000;

export function wikiCompilationNeedsPolling(state: WikiCompilationState | null): boolean {
  if (!state) return false;
  // tasks 接口只返回 queued / compiling / paused；paused 不会自行推进，不算活跃。
  if ((state.tasks || []).some((task) => task.status !== 'paused')) return true;
  if ((state.pending_source_count || 0) > 0) return true;
  const change = state.latest_source_change;
  return Boolean(change && ['preparing', 'submitting', 'compiling'].includes(change.status));
}

export function wikiCompilationStatus(state: WikiCompilationState | null, error = false): string {
  if (error) return 'loadFailed';
  if (!state) return 'loading';
  if (state.paused) return 'paused';
  if (state.tasks.some(t => t.status === 'compiling')) return 'active';
  if (state.pending_source_count) return 'parsing';
  if (state.tasks.length) return 'queued';
  if (state.waiting_source_count) return 'waiting';
  if (state.failed_source_count || state.last_task_status === 'failed' || state.last_task_status === 'cancelled') return 'failed';
  if (state.parsed_source_count > state.published_source_count) return 'waiting';
  return state.parsed_source_count ? 'complete' : 'empty';
}
