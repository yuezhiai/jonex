import useAsyncData, { type UseAsyncDataOptions } from './useAsyncData';

/** 列表取数封装：在 useAsyncData 基础上把 data 归一为空数组，并保留错误原始信息 */
export default function useAsyncList<T>(load: () => Promise<T[]>, options?: UseAsyncDataOptions) {
  const { data, loading, error, reload } = useAsyncData<T[]>(load, options);
  return {
    items: data ?? [],
    loading,
    error,
    reload,
  };
}
