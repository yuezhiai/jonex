import { useEffect } from 'react';
import { useSearchParams } from 'react-router-dom';
import { SPACE_URL_PARAM, readPersistedSpaceId } from '@jonex/shell-sdk';
import { useStore } from '@/store';

/**
 * URL 上的 `space_id` 与全局当前空间的双向同步。
 *
 * 方向一（写回 URL）：全局空间变了就把 URL 改成当前空间 —— 切换空间后刷新页面
 * 仍然停在同一个空间。
 *
 * 方向二（从 URL 采纳）：**只有在 URL 与全局持久化值一致（或还没有全局值时）才采纳**。
 * 反向直接采纳会把「别的子应用刚切好的空间」改回旧值：子应用是独立文档，离开本应用
 * 期间 URL 里的 `space_id` 不会跟着全局切换更新，回到本页时它就是一份过期快照。
 *
 * 空间选择是全局态（localStorage 为唯一事实来源），URL 只是它在当前页的镜像。
 */
export default function useSpaceUrlSync(): void {
  const { global } = useStore();
  const [searchParams, setSearchParams] = useSearchParams();

  // 挂载时：URL 与持久化一致才采纳；不一致说明 URL 过期，等下面的写回纠正
  useEffect(() => {
    const urlSpaceId = searchParams.get(SPACE_URL_PARAM);
    if (!urlSpaceId) return;
    const persisted = readPersistedSpaceId();
    if (persisted && persisted !== urlSpaceId) return;
    if (global.spaces.some((space) => space.id === urlSpaceId)) {
      global.setCurrentSpaceId(urlSpaceId, { persist: true, broadcast: false });
    }
    // 只在挂载时执行一次：跑在 spaces 加载完成前时，由 store 的初始化逻辑兜底
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 全局空间变化 → 写回 URL
  useEffect(() => {
    if (!global.currentSpaceId) return;
    const spaceId = global.currentSpaceId;
    // 判定放进函数式更新里：拿渲染时的 searchParams 比较会读到还没落地的旧值，
    // 连续切换时最后一次写入可能被更早的排队更新盖回去
    setSearchParams(
      (prev) => {
        if (prev.get(SPACE_URL_PARAM) === spaceId) return prev;
        const next = new URLSearchParams(prev);
        next.set(SPACE_URL_PARAM, spaceId);
        return next;
      },
      { replace: true },
    );
    // searchParams 不进依赖：它正是被这里改写的对象，放进来会自激
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [global.currentSpaceId]);
}
