import { useEffect, useMemo, useState } from 'react';
import { Alert, Drawer, Empty, Select, Space, Spin, Table, Tag, Typography } from 'antd';
import { useTranslation } from 'react-i18next';

import {
  getLogicDomainPackage,
  listLogicDomainPackageVersions,
  type LogicDomainPackage,
  type LogicDomainPackageDetail,
} from '@/api/logicDomainPackages';

interface Props {
  open: boolean;
  onClose: () => void;
  scopes: string[];
  defaultScope?: string;
}

interface DiffRow {
  key: string;
  section: string;
  oldValue: string;
  newValue: string;
  changed: boolean;
}

const preview = (value: unknown): string => {
  if (value === undefined || value === null || value === '') return '-';
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
};

/** 摊平 constants 配置，逐叶子比较 */
const flatten = (prefix: string, value: unknown, out: Record<string, unknown>): void => {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    const entries = Object.entries(value as Record<string, unknown>);
    if (!entries.length) {
      out[prefix] = {};
      return;
    }
    entries.forEach(([key, item]) => flatten(prefix ? `${prefix}.${key}` : key, item, out));
    return;
  }
  out[prefix] = value;
};

const buildRows = (
  left: LogicDomainPackageDetail | null,
  right: LogicDomainPackageDetail | null,
): DiffRow[] => {
  if (!left || !right) return [];
  const rows: DiffRow[] = [];
  // 基线规则包按名称对齐：名称是稳定标识，rules_hash 变化即内容变更
  const baselineOf = (detail: LogicDomainPackageDetail | null): Record<string, unknown> => {
    const out: Record<string, unknown> = {};
    for (const entry of detail?.baseline ?? []) {
      out[entry.name] = entry.rulesHash;
    }
    return out;
  };
  const sections: [string, Record<string, unknown>, Record<string, unknown>][] = [
    ['constants', left.constants ?? {}, right.constants ?? {}],
    ['baseline', baselineOf(left), baselineOf(right)],
  ];
  sections.forEach(([section, leftRaw, rightRaw]) => {
    const leftFlat: Record<string, unknown> = {};
    const rightFlat: Record<string, unknown> = {};
    flatten('', leftRaw, leftFlat);
    flatten('', rightRaw, rightFlat);
    const keys = Array.from(new Set([...Object.keys(leftFlat), ...Object.keys(rightFlat)])).sort();
    keys.forEach((key) => {
      const oldValue = preview(leftFlat[key]);
      const newValue = preview(rightFlat[key]);
      rows.push({ key, section, oldValue, newValue, changed: oldValue !== newValue });
    });
  });
  return rows;
};

/**
 * 领域包版本对照（schema-free 口径）。
 *
 * 事实词表来自绑定知识库的 ontology，不再由领域包定义，所以两版之间真正会变的
 * 只有 constants；事实词表来自 KB ontology，抽取档位由执行侧决定 —— 两者都不在包里。
 */
export default function PackageCompareDrawer({ open, onClose, scopes, defaultScope }: Props) {
  const { t } = useTranslation();
  const [scope, setScope] = useState('');
  const [versions, setVersions] = useState<LogicDomainPackage[]>([]);
  const [details, setDetails] = useState<Record<string, LogicDomainPackageDetail>>({});
  const [oldId, setOldId] = useState('');
  const [newId, setNewId] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (open) setScope(defaultScope || scopes[0] || '');
  }, [open, defaultScope, scopes]);

  useEffect(() => {
    if (!open || !scope) return;
    let cancelled = false;
    setLoading(true);
    setError('');
    setOldId('');
    setNewId('');
    void (async () => {
      try {
        const list = await listLogicDomainPackageVersions(scope);
        if (cancelled) return;
        setVersions(list);
        // 版本列表只带摘要：constants 要逐版取详情才有
        const loaded = await Promise.all(list.map((item) => getLogicDomainPackage(item.id)));
        if (cancelled) return;
        setDetails(Object.fromEntries(loaded.map((item) => [item.id, item])));
        setOldId(list.length ? list[list.length - 1].id : '');
        setNewId(list.length ? list[0].id : '');
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : String(err));
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [open, scope]);

  const left = details[oldId] ?? null;
  const right = details[newId] ?? null;
  const rows = useMemo(() => buildRows(left, right), [left, right]);
  const changedCount = rows.filter((row) => row.changed).length;

  const options = versions.map((item) => ({
    value: item.id,
    label: `v${item.packageVersion} · ${(item.contentHash || '').slice(0, 8)}`,
  }));

  return (
    <Drawer open={open} onClose={onClose} width={860} destroyOnClose title={t('reviewProfile.compareTitle')}>
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 12 }}
        message={t('reviewProfile.compareInfo')}
      />
      <Space style={{ marginBottom: 12 }} wrap>
        <Select
          style={{ width: 180 }}
          value={scope || undefined}
          placeholder={t('reviewProfile.colScope')}
          onChange={setScope}
          options={scopes.map((item) => ({ value: item, label: item }))}
        />
        <Select style={{ width: 190 }} value={oldId || undefined} onChange={setOldId} options={options} placeholder={t('reviewProfile.oldVersion')} />
        <Typography.Text type="secondary">→</Typography.Text>
        <Select style={{ width: 190 }} value={newId || undefined} onChange={setNewId} options={options} placeholder={t('reviewProfile.newVersion')} />
        {rows.length ? (
          <Tag color={changedCount ? 'warning' : 'success'}>
            {changedCount ? t('reviewProfile.diffCount', { count: changedCount }) : t('reviewProfile.identical')}
          </Tag>
        ) : null}
      </Space>

      {error ? <Alert type="error" showIcon message={t('reviewProfile.compareFailed')} description={error} /> : null}
      {loading ? <Spin /> : null}

      {!loading && rows.length ? (
        <Table<DiffRow>
          size="small"
          rowKey={(row) => `${row.section}:${row.key}`}
          pagination={false}
          dataSource={rows}
          rowClassName={(row) => (row.changed ? 'logic-pkg-diff-changed' : '')}
          columns={[
            { title: t('reviewProfile.compareColSection'), dataIndex: 'section', key: 'section', width: 100, render: (value: string) => (value === 'constants' ? 'constants' : t('reviewProfile.compareSectionBaseline')) },
            { title: t('reviewProfile.compareColKey'), dataIndex: 'key', key: 'key', width: 220 },
            {
              title: t('reviewProfile.compareColOld'),
              dataIndex: 'oldValue',
              key: 'oldValue',
              render: (value: string, row: DiffRow) => (
                <Typography.Text type={row.changed ? 'danger' : undefined} style={{ fontSize: 12 }}>
                  {value}
                </Typography.Text>
              ),
            },
            {
              title: t('reviewProfile.compareColNew'),
              dataIndex: 'newValue',
              key: 'newValue',
              render: (value: string, row: DiffRow) => (
                <Typography.Text type={row.changed ? 'success' : undefined} style={{ fontSize: 12 }}>
                  {value}
                </Typography.Text>
              ),
            },
          ]}
        />
      ) : null}

      {!loading && !rows.length ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('reviewProfile.compareEmpty')} />
      ) : null}
    </Drawer>
  );
}
