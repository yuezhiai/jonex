import React, { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Checkbox, Input, Spin, Tag, Typography } from 'antd';
import { CaretRightOutlined, ReloadOutlined, SearchOutlined } from '@ant-design/icons';
import { SectionCard } from '@jonex/shared-lib';
import type { OpenApiPermissionCategory } from '@/api/openApiPermissions';
import { isSpaceLevelPermissionScopes } from '../resourcePermissions';

interface PermissionPanelProps {
  categories: OpenApiPermissionCategory[];
  total: number;
  value: string[];
  onChange: (next: string[]) => void;
  disabled?: boolean;
  loading?: boolean;
  error?: string | null;
  onReload?: () => void;
  /** 覆盖默认说明文案（复核收窄时只能取消已有权限） */
  hint?: string;
  /** 只读展示：保留搜索、筛选与展开，不可勾选 */
  readOnly?: boolean;
}

const itemLabel = (name: string | undefined, code: string) => name || code;
const categoryLabel = (name: string | undefined, code: string) => name || code;
const isUnavailable = (item: { implemented?: boolean; grantable?: boolean }) =>
  item.implemented === false || item.grantable === false;

/** 接口权限：勾选项随 Key 一并提交，运行时按此校验 */
export default function PermissionPanel({
  categories,
  total,
  value,
  onChange,
  disabled,
  loading,
  error,
  onReload,
  hint,
  readOnly,
}: PermissionPanelProps) {
  const { t } = useTranslation();
  const [search, setSearch] = useState('');
  const [onlySelected, setOnlySelected] = useState(false);
  const [expanded, setExpanded] = useState<string[]>([]);

  const selected = useMemo(() => new Set(value), [value]);
  const query = search.trim().toLowerCase();

  const toggleItem = (code: string, checked: boolean) => {
    if (disabled || readOnly) return;
    onChange(checked ? Array.from(new Set([...value, code])) : value.filter((c) => c !== code));
  };

  const toggleGroup = (codes: string[], checked: boolean) => {
    if (disabled || readOnly) return;
    if (checked) onChange(Array.from(new Set([...value, ...codes])));
    else onChange(value.filter((code) => !codes.includes(code)));
  };

  const isExpanded = (key: string) => !!query || onlySelected || expanded.includes(key);

  const toggleExpanded = (key: string) => {
    setExpanded((prev) =>
      prev.includes(key) ? prev.filter((item) => item !== key) : [...prev, key],
    );
  };

  const rows = categories
    .map((category) => {
      const matched = category.items.filter((item) => {
        if (!query) return true;
        return (
          (item.name || '').toLowerCase().includes(query) ||
          item.code.toLowerCase().includes(query)
        );
      });
      const visible = onlySelected ? matched.filter((item) => selected.has(item.code)) : matched;
      const selectableCodes = category.items
        .filter((item) => !isUnavailable(item))
        .map((item) => item.code);
      const selectedCount = category.items.filter((item) => selected.has(item.code)).length;
      return { category, visible, selectableCodes, selectedCount };
    })
    .filter((row) => row.visible.length > 0);

  const showList = !loading && !error;

  return (
    <SectionCard
      title={t('openApiKeys.permissions.title')}
      className="open-api-key-editor-panel"
      extra={
        <span className="open-api-key-editor-actions">
          <span className="open-api-key-editor-count">
            {t('openApiKeys.permissions.selected', {
              selected: value.length,
              total: total || value.length,
            })}
          </span>
          {onReload && !loading && (
            <Button
              type="link"
              size="small"
              icon={<ReloadOutlined />}
              disabled={disabled}
              onClick={onReload}
            >
              {t('common.refresh')}
            </Button>
          )}
        </span>
      }
    >
      <Typography.Text type="secondary" className="open-api-key-editor-hint">
        {hint ?? t('openApiKeys.permissions.hint')}
      </Typography.Text>

      {loading ? (
        <div className="open-api-key-editor-loading">
          <Spin />
        </div>
      ) : error ? (
        <Alert
          type="error"
          showIcon
          title={t('openApiKeys.permissions.loadFailed')}
          description={error}
          action={
            onReload ? (
              <Button size="small" onClick={onReload}>
                {t('common.retry')}
              </Button>
            ) : undefined
          }
        />
      ) : (
        <>
          <div className="open-api-key-editor-toolbar">
            <Input
              allowClear
              prefix={<SearchOutlined />}
              placeholder={t('openApiKeys.permissions.search')}
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              disabled={disabled}
            />
            <Checkbox
              checked={onlySelected}
              onChange={(event) => setOnlySelected(event.target.checked)}
              disabled={disabled}
            >
              {t('openApiKeys.onlySelected')}
            </Checkbox>
          </div>

          <div className="open-api-key-editor-list">
            {!showList || rows.length === 0 ? (
              <div className="open-api-key-editor-empty">
                {t('openApiKeys.permissions.empty')}
              </div>
            ) : (
              rows.map(({ category, visible, selectableCodes, selectedCount }) => {
                const checked =
                  selectableCodes.length > 0 &&
                  selectableCodes.every((code) => selected.has(code));
                const indeterminate =
                  selectedCount > 0 &&
                  !checked &&
                  selectableCodes.some((code) => selected.has(code));
                const key = category.code;
                return (
                  <div key={key}>
                    <div className="open-api-key-editor-row">
                      <Button
                        type="text"
                        size="small"
                        className="open-api-key-editor-chevron"
                        icon={
                          <CaretRightOutlined
                            rotate={isExpanded(key) ? 90 : 0}
                            style={{ transition: 'transform 0.15s' }}
                          />
                        }
                        onClick={() => toggleExpanded(key)}
                        disabled={disabled}
                      />
                      <Checkbox
                        checked={checked}
                        indeterminate={indeterminate}
                        disabled={disabled || readOnly || selectableCodes.length === 0}
                        onChange={(event) => toggleGroup(selectableCodes, event.target.checked)}
                      />
                      <span className="open-api-key-editor-row-name">
                        {categoryLabel(category.name, category.code)}
                      </span>
                      <span className="open-api-key-editor-count">
                        {selectedCount}/{category.items.length}
                      </span>
                    </div>
                    {isExpanded(key) && (
                      <div className="open-api-key-editor-items">
                        {visible.map((item) => (
                          <div className="open-api-key-editor-item" key={item.code}>
                            <Checkbox
                              checked={selected.has(item.code)}
                              disabled={disabled || readOnly || isUnavailable(item)}
                              onChange={(event) => toggleItem(item.code, event.target.checked)}
                            >
                              {itemLabel(item.name, item.code)}
                              {isSpaceLevelPermissionScopes(item.resource_scopes) && (
                                <Tag color="blue" style={{ marginInlineStart: 8 }}>
                                  {t('openApiKeys.permissions.spaceLevel')}
                                </Tag>
                              )}
                              {isUnavailable(item) && (
                                <Tag style={{ marginInlineStart: 8 }}>
                                  {t('openApiKeys.permissions.unavailable')}
                                </Tag>
                              )}
                            </Checkbox>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                );
              })
            )}
          </div>
        </>
      )}
    </SectionCard>
  );
}
