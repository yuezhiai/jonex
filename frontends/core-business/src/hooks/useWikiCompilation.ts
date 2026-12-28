import { useCallback, useEffect, useRef, useState } from 'react';
import { getWikiCompilationState, setWikiCompilationPaused } from '@/api/domainKnowledge';
import type { WikiCompilationState } from '@/api/domainKnowledge';
import {
  WIKI_COMPILATION_ACTIVE_POLL_MS,
  WIKI_COMPILATION_IDLE_POLL_MS,
  wikiCompilationNeedsPolling,
  wikiCompilationStatus,
} from '@/utils/wikiCompilationState';

export function useWikiCompilation(kbId: string, enabled: boolean) {
  const [state, setState] = useState<WikiCompilationState | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(false);
  const sequence = useRef(0);
  const mutating = useRef(false);
  const currentKb = useRef(kbId);
  currentKb.current = kbId;
  // 上一份状态的签名：轮询每 5 秒都会拿到一个新对象，但状态没变时不该 setState——
  // 下游（DocumentLibrary）依赖 state 引用变化来重取文档列表，无脑换对象会让
  // 列表每 5 秒跟着刷一次（loading / 请求噪音，见 2026-11-12 真机反馈）。
  const lastSignature = useRef('');
  // 最新一份状态供轮询决策（refresh 可能因并发请求作废返回 null）。
  const latestState = useRef<WikiCompilationState | null>(null);
  // 手动触发（toggle 恢复编译 / 上传确认）后立即重新调度轮询，不等空闲定时器。
  const wakeRef = useRef<(() => void) | null>(null);
  const refresh = useCallback(async (): Promise<WikiCompilationState | null> => {
    if (mutating.current) return null;
    const request = ++sequence.current;
    try {
      const next = await getWikiCompilationState(kbId);
      if (currentKb.current === kbId && request === sequence.current) {
        const signature = JSON.stringify(next);
        if (signature !== lastSignature.current) {
          lastSignature.current = signature;
          latestState.current = next;
          setState(next);
        }
        setError(false);
        return next;
      }
    } catch {
      if (currentKb.current === kbId && request === sequence.current) setError(true);
    }
    return null;
  }, [kbId]);
  useEffect(() => {
    lastSignature.current = '';
    latestState.current = null;
    setState(null); setError(false); setLoading(false);
    if (!enabled || !kbId) return;
    let alive = true;
    let timer: number | undefined;
    const clearTimer = () => {
      if (timer !== undefined) {
        window.clearTimeout(timer);
        timer = undefined;
      }
    };
    function schedule(delay: number) {
      clearTimer();
      timer = window.setTimeout(() => { void poll(); }, delay);
    }
    async function poll() {
      const next = await refresh();
      if (!alive) return;
      const current = next ?? latestState.current;
      // 有在途编译/解析/换源才保持 5s 快轮询；空闲降频到 60s，页面不可见时再降。
      const active = wikiCompilationNeedsPolling(current);
      const hidden = typeof document !== 'undefined' && document.hidden;
      schedule(hidden || !active ? WIKI_COMPILATION_IDLE_POLL_MS : WIKI_COMPILATION_ACTIVE_POLL_MS);
    }
    const onVisibilityChange = () => {
      if (alive && typeof document !== 'undefined' && !document.hidden) {
        clearTimer();
        void poll();
      }
    };
    wakeRef.current = () => {
      if (alive) {
        clearTimer();
        void poll();
      }
    };
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibilityChange);
    }
    void poll();
    return () => {
      alive = false;
      ++sequence.current;
      clearTimer();
      wakeRef.current = null;
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibilityChange);
      }
    };
  }, [kbId, enabled, refresh]);
  const status = wikiCompilationStatus(state, error);
  const canToggle = !!state && !error && !loading && (state.paused || ['active', 'queued', 'waiting', 'parsing'].includes(status));
  const toggle = useCallback(async () => {
    if (!state || !canToggle || mutating.current) return;
    mutating.current = true;
    const request = ++sequence.current;
    setLoading(true);
    try {
      const next = await setWikiCompilationPaused(kbId, !state.paused);
      if (currentKb.current === kbId && request === sequence.current) {
        lastSignature.current = JSON.stringify(next);
        latestState.current = next;
        setState(next); setError(false);
        // 恢复编译后马上按活跃态重新轮询，不必等空闲轮询的 60s。
        wakeRef.current?.();
      }
    } catch {
      if (currentKb.current === kbId && request === sequence.current) setError(true);
    } finally {
      mutating.current = false;
      if (currentKb.current === kbId) setLoading(false);
    }
  }, [kbId, state, canToggle]);
  return { state, loading, error, status, canToggle, refresh, toggle };
}
