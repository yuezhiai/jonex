// 抽取期调用工具开关：本库文档写入本体图前，是否执行 TBox 里的 catalog: 技能（调用登记的只读工具）。
// 只挂在本体型（lightrag）库的编译页；Wiki 编译型库不走本体抽取，后端也会拒绝开启。
import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Switch, Tag, Tooltip, message } from 'antd';
import { InfoCircleOutlined, ToolOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { getDomainKnowledgeDetail, updateKnowledgeInfo } from '@/api/domainKnowledge';

interface Props {
  kbId: string;
  canWrite: boolean;
  /** 开关状态（加载完成与切换后）：编辑对象弹窗据此决定是否显示抽取期工具声明 */
  onEnabledChange?: (enabled: boolean) => void;
}

export default function ExtractToolSwitch({ kbId, canWrite, onEnabledChange }: Props) {
  const { t } = useTranslation();
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState(false);
  const [reloadToken, setReloadToken] = useState(0);
  const [enabled, setEnabled] = useState(false);
  const [available, setAvailable] = useState(false);
  const [saving, setSaving] = useState(false);
  // 异步返回时丢弃过期结果：切库或卸载后不再改状态、不再弹提示
  const kbIdRef = useRef(kbId);
  const mountedRef = useRef(true);
  // 加载与切换共享同一 KB 版本：切库瞬间旧响应就可能回来，必须按 kbId + 序号双重丢弃
  const loadSeqRef = useRef(0);
  const toggleSeqRef = useRef(0);
  kbIdRef.current = kbId;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    const requestedKbId = kbId;
    const seq = ++loadSeqRef.current;
    // 新的加载（切库/重试）让旧 KB 的在途切换结果失效，并复位 saving，
    // 避免旧请求永远不回写导致新 KB 开关卡死在 loading。
    toggleSeqRef.current += 1;
    setLoading(true);
    setLoadError(false);
    setEnabled(false);
    setAvailable(false);
    setSaving(false);
    const isCurrent = () =>
      mountedRef.current && kbIdRef.current === requestedKbId && seq === loadSeqRef.current;
    getDomainKnowledgeDetail(requestedKbId)
      .then((detail) => {
        if (!isCurrent()) return;
        setEnabled(detail.extractToolCalls === true);
        setAvailable(detail.extractToolCallsAvailable === true);
      })
      .catch(() => {
        if (isCurrent()) setLoadError(true);
      })
      .finally(() => {
        if (isCurrent()) setLoading(false);
      });
  }, [kbId, reloadToken]);

  useEffect(() => {
    if (!loading && !loadError) onEnabledChange?.(enabled);
  }, [enabled, loading, loadError, onEnabledChange]);

  const handleToggle = async (checked: boolean) => {
    const requestKbId = kbId;
    const seq = ++toggleSeqRef.current;
    const previous = enabled;
    const isCurrent = () =>
      mountedRef.current && kbIdRef.current === requestKbId && seq === toggleSeqRef.current;
    setEnabled(checked);
    setSaving(true);
    try {
      await updateKnowledgeInfo(requestKbId, { extract_tool_calls: checked });
      if (!isCurrent()) return;
      message.success(checked ? t('compile.extractTool.enabledMsg') : t('compile.extractTool.disabledMsg'));
    } catch (err) {
      if (!isCurrent()) return;
      setEnabled(previous);
      message.error((err as { message?: string })?.message || t('common.saveFailed'));
    } finally {
      if (isCurrent()) setSaving(false);
    }
  };

  if (loading) return null;

  if (loadError) {
    return (
      <div className="compile-setting-item">
        <span className="compile-setting-icon is-tool is-error"><ToolOutlined /></span>
        <div className="compile-setting-main">
          <Alert
            type="error"
            showIcon
            title={t('compile.extractTool.loadFailed')}
            action={
              <Button size="small" onClick={() => setReloadToken((v) => v + 1)}>
                {t('common.retry')}
              </Button>
            }
          />
        </div>
      </div>
    );
  }

  const hint = t('compile.extractTool.hint');

  return (
    <div className="compile-setting-item">
      <span className="compile-setting-icon is-tool"><ToolOutlined /></span>
      <div className="compile-setting-main">
        <div className="compile-setting-head">
          <div className="compile-setting-title-wrap">
            <span className="compile-setting-title">{t('compile.extractTool.title')}</span>
            <Tooltip
              title={<div className="compile-setting-tooltip">{hint}</div>}
              placement="topLeft"
            >
              <InfoCircleOutlined className="compile-setting-info" aria-label={hint} />
            </Tooltip>
            {enabled && !available && <Tag color="orange">{t('compile.extractTool.notEffective')}</Tag>}
          </div>
          <Switch
            aria-label={t('compile.extractTool.title')}
            checked={enabled}
            loading={saving}
            disabled={!canWrite || saving}
            onChange={(checked) => {
              void handleToggle(checked);
            }}
          />
        </div>
        {(!available || !canWrite) && (
          <div className="compile-setting-alerts">
            {!available && (
              <Alert type="warning" showIcon title={t('compile.extractTool.masterOff')} />
            )}
            {!canWrite && <Alert type="info" showIcon title={t('compile.extractTool.readonly')} />}
          </div>
        )}
      </div>
    </div>
  );
}
