import { Form, Input, Select } from 'antd';
import { useTranslation } from 'react-i18next';
import type { DgStandardAssetKind } from '../types';
import { DATA_ELEMENT_DATA_TYPES } from '../standardAssetUtils';

/** 必填字段 → i18n 键（`data_type:enum` 是校验器的枚举标记，按 data_type 展示）。 */
const FIELD_LABEL_KEYS: Record<string, string> = {
  definition: 'dataGovernance.standardAssets.fields.definition',
  formula: 'dataGovernance.standardAssets.fields.formula',
  unit: 'dataGovernance.standardAssets.fields.unit',
  data_type: 'dataGovernance.standardAssets.fields.dataType',
  'data_type:enum': 'dataGovernance.standardAssets.fields.dataType',
};

/** 把校验器返回的缺失字段名翻成界面文案（保持后端字段口径）。 */
export function missingFieldLabels(
  translate: (key: string) => string,
  keys: string[],
): string[] {
  return keys.map((key) => translate(FIELD_LABEL_KEYS[key] ?? key));
}

// ── 按 kind 渲染 payload 字段 ────────────────────────────────────────

interface KindFieldsProps {
  kind: DgStandardAssetKind;
  payload: Record<string, unknown>;
  disabled?: boolean;
  onChange?: (next: Record<string, unknown>) => void;
}

/**
 * 三类标准资产的 payload 表单。只做取值/回写，不做校验
 * （校验统一走 `validateDraftFields`，与后端同口径）。
 */
export function KindFields({ kind, payload, disabled = false, onChange }: KindFieldsProps) {
  const { t } = useTranslation();
  const set = (key: string, value: unknown) => onChange?.({ ...payload, [key]: value });
  const text = (key: string): string =>
    typeof payload[key] === 'string' ? (payload[key] as string) : '';
  const tags = (key: string): string[] =>
    Array.isArray(payload[key])
      ? (payload[key] as unknown[]).filter((item): item is string => typeof item === 'string')
      : [];

  return (
    <Form layout="vertical" size="small" disabled={disabled}>
      <Form.Item label={t('dataGovernance.standardAssets.fields.definition')} required={!disabled}>
        <Input.TextArea
          rows={3}
          value={text('definition')}
          onChange={(event) => set('definition', event.target.value)}
        />
      </Form.Item>

      {kind === 'term' && (
        <>
          <Form.Item label={t('dataGovernance.standardAssets.fields.aliases')}>
            <Select
              mode="tags"
              value={tags('aliases')}
              onChange={(value: string[]) => set('aliases', value)}
              placeholder={t('dataGovernance.standardAssets.fields.aliases')}
            />
          </Form.Item>
          <Form.Item label={t('dataGovernance.standardAssets.fields.examples')}>
            <Select
              mode="tags"
              value={tags('examples')}
              onChange={(value: string[]) => set('examples', value)}
              placeholder={t('dataGovernance.standardAssets.fields.examples')}
            />
          </Form.Item>
          <Form.Item label={t('dataGovernance.standardAssets.fields.domain')}>
            <Input value={text('domain')} onChange={(event) => set('domain', event.target.value)} />
          </Form.Item>
        </>
      )}

      {kind === 'data_element' && (
        <>
          <Form.Item label={t('dataGovernance.standardAssets.fields.dataType')} required={!disabled}>
            <Select
              allowClear
              value={text('data_type') || undefined}
              onChange={(value: string | undefined) => set('data_type', value ?? '')}
              options={DATA_ELEMENT_DATA_TYPES.map((value) => ({ value, label: value }))}
              placeholder={t('dataGovernance.standardAssets.fields.dataType')}
            />
          </Form.Item>
          <Form.Item label={t('dataGovernance.standardAssets.fields.unit')}>
            <Input value={text('unit')} onChange={(event) => set('unit', event.target.value)} />
          </Form.Item>
          <Form.Item label={t('dataGovernance.standardAssets.fields.valueDomain')}>
            <Select
              mode="tags"
              value={tags('value_domain')}
              onChange={(value: string[]) => set('value_domain', value)}
              placeholder={t('dataGovernance.standardAssets.fields.valueDomain')}
            />
          </Form.Item>
          <Form.Item label={t('dataGovernance.standardAssets.fields.aliases')}>
            <Select
              mode="tags"
              value={tags('aliases')}
              onChange={(value: string[]) => set('aliases', value)}
              placeholder={t('dataGovernance.standardAssets.fields.aliases')}
            />
          </Form.Item>
        </>
      )}

      {kind === 'metric_card' && (
        <>
          <Form.Item label={t('dataGovernance.standardAssets.fields.formula')} required={!disabled}>
            <Input
              value={text('formula')}
              onChange={(event) => set('formula', event.target.value)}
            />
          </Form.Item>
          <Form.Item label={t('dataGovernance.standardAssets.fields.unit')} required={!disabled}>
            <Input value={text('unit')} onChange={(event) => set('unit', event.target.value)} />
          </Form.Item>
          <Form.Item label={t('dataGovernance.standardAssets.fields.dimensions')}>
            <Select
              mode="tags"
              value={tags('dimensions')}
              onChange={(value: string[]) => set('dimensions', value)}
              placeholder={t('dataGovernance.standardAssets.fields.dimensions')}
            />
          </Form.Item>
          <Form.Item label={t('dataGovernance.standardAssets.fields.source')}>
            <Input value={text('source')} onChange={(event) => set('source', event.target.value)} />
          </Form.Item>
        </>
      )}
    </Form>
  );
}
