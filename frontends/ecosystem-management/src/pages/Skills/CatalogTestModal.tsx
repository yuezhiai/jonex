// 工具目录试运行：填入参 JSON → 真实调用（按 kind 分发，code 走沙箱）→ 展示状态与返回。
import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Descriptions, Input, Modal, Tag, Typography } from 'antd';
import type { CatalogItem, CatalogTestResult } from '../../api/skills';
import { testCatalogTool } from '../../api/skills';

interface Props {
  open: boolean;
  item: CatalogItem | null;
  onClose: () => void;
  /** 跑完回调（刷新列表的 last_test / 状态） */
  onDone?: () => void;
}

/** 按入参 schema 生成一份示例入参（字段名 + 按类型给的占位值） */
function sampleArgs(schema: Record<string, unknown> | undefined): string {
  const props = ((schema && (schema as any).properties) || {}) as Record<string, any>;
  const sample: Record<string, unknown> = {};
  Object.keys(props).forEach((k) => {
    const ty = props[k] && props[k].type;
    sample[k] = ty === 'number' || ty === 'integer' ? 1 : ty === 'boolean' ? true : '';
  });
  return JSON.stringify(sample, null, 2);
}

export default function CatalogTestModal({ open, item, onClose, onDone }: Props) {
  const { t } = useTranslation();
  const [argsText, setArgsText] = useState('{}');
  const [argsError, setArgsError] = useState<string | null>(null);
  const [running, setRunning] = useState(false);
  const [result, setResult] = useState<CatalogTestResult | null>(null);
  const [requestError, setRequestError] = useState<string | null>(null);

  useEffect(() => {
    if (!open || !item) return;
    setArgsText(sampleArgs(item.input_schema));
    setArgsError(null);
    setResult(null);
    setRequestError(null);
  }, [open, item]);

  const run = async () => {
    if (!item) return;
    let args: Record<string, unknown>;
    try {
      const parsed = JSON.parse(argsText || '{}');
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('not object');
      args = parsed;
    } catch {
      setArgsError('入参必须是 JSON 对象');
      return;
    }
    setArgsError(null);
    setRequestError(null);
    setRunning(true);
    try {
      const res = await testCatalogTool(item.id, args);
      setResult(res);
      onDone?.();
    } catch (e: any) {
      setResult(null);
      setRequestError(e?.message || '测试失败');
    } finally {
      setRunning(false);
    }
  };

  return (
    <Modal
      title={'试运行：' + (item?.name || '')}
      open={open}
      onCancel={onClose}
      width={720}
      destroyOnHidden
      footer={[
        <Button key="close" onClick={onClose}>{t('common.close')}</Button>,
        <Button key="run" type="primary" loading={running} onClick={run}>运行</Button>,
      ]}
    >
      <Alert type="warning" showIcon style={{ marginBottom: 12 }} message="会真实调用该工具（code 走沙箱），请确认入参。" />
      <Typography.Text strong>入参（JSON 对象）</Typography.Text>
      <Input.TextArea
        rows={6}
        value={argsText}
        onChange={(e) => setArgsText(e.target.value)}
        style={{ fontFamily: 'monospace', fontSize: 12, marginTop: 6 }}
        status={argsError ? 'error' : undefined}
      />
      {argsError && <Typography.Text type="danger">{argsError}</Typography.Text>}
      {requestError && <Alert type="error" showIcon style={{ marginTop: 12 }} message={requestError} />}
      {result && (
        <div style={{ marginTop: 16 }}>
          <Descriptions size="small" column={3} bordered>
            <Descriptions.Item label="状态">
              <Tag color={result.ok ? 'green' : 'red'}>{result.status}</Tag>
            </Descriptions.Item>
            <Descriptions.Item label="耗时">
              {result.duration_ms != null ? result.duration_ms + ' ms' : '-'}
            </Descriptions.Item>
            <Descriptions.Item label="language">
              {String((result.audit && (result.audit as any).language) || '-')}
            </Descriptions.Item>
          </Descriptions>
          {result.error && (
            <Alert
              type="error"
              showIcon
              style={{ marginTop: 8 }}
              message={result.message ? result.error + '：' + result.message : result.error}
            />
          )}
          {result.output !== undefined && (
            <>
              <Typography.Text strong style={{ display: 'block', marginTop: 12 }}>返回</Typography.Text>
              <pre style={{ margin: '6px 0 0', padding: 8, background: 'rgba(0,0,0,0.03)', borderRadius: 6, fontSize: 12, overflow: 'auto', maxHeight: 240 }}>
                {JSON.stringify(result.output, null, 2)}
              </pre>
            </>
          )}
        </div>
      )}
    </Modal>
  );
}
