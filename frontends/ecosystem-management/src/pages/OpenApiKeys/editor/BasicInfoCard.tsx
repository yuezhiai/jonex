import React from 'react';
import { useTranslation } from 'react-i18next';
import { DatePicker, Form, Input, Select } from 'antd';
import type { FormInstance } from 'antd';
import dayjs, { type Dayjs } from 'dayjs';
import { SectionCard } from '@jonex/shared-lib';
import { EXPIRY_OPTIONS, calcExpiry } from '@/components/KeyEditorDrawer/expiry';

/** 与后端 ``MAX_KEY_NAME_LENGTH`` 对齐；同租户同空间重名由后端返回告警。 */
const MAX_KEY_NAME_LENGTH = 64;

/** 与后端一致：禁止控制字符（换行、制表、NUL 等）。 */
function hasControlChars(value?: string): boolean {
  if (!value) return false;
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code <= 0x1f || code === 0x7f) return true;
  }
  return false;
}

export interface EditorBasicValues {
  name?: string;
  note?: string;
  expiry_type?: string;
  expiry_custom?: Dayjs;
}

interface BasicInfoCardProps {
  form: FormInstance<EditorBasicValues>;
  disabled?: boolean;
}

/** 基础信息：名称与有效期并排，描述独占一行 */
export default function BasicInfoCard({ form, disabled }: BasicInfoCardProps) {
  const { t } = useTranslation();
  const expiryType = Form.useWatch('expiry_type', form) || '12m';
  const customDate = Form.useWatch('expiry_custom', form);
  const expiresAt = calcExpiry(expiryType, customDate);
  const expiryText = expiresAt ? dayjs(expiresAt).format('YYYY-MM-DD HH:mm:ss') : null;

  return (
    <SectionCard title={t('openApiKeys.basicSection')}>
      <div className="open-api-key-editor-basic-grid">
        <Form.Item
          name="name"
          label={t('openApiKeys.nameLabel')}
          required
          rules={[
            { required: true, message: t('openApiKeys.nameRequired') },
            {
              max: MAX_KEY_NAME_LENGTH,
              message: t('openApiKeys.nameMaxLength', { max: MAX_KEY_NAME_LENGTH }),
            },
            {
              validator: (_, value?: string) =>
                hasControlChars(value)
                  ? Promise.reject(new Error(t('openApiKeys.nameInvalid')))
                  : Promise.resolve(),
            },
          ]}
        >
          <Input
            placeholder={t('openApiKeys.namePlaceholder')}
            maxLength={MAX_KEY_NAME_LENGTH}
            disabled={disabled}
          />
        </Form.Item>

        <Form.Item label={t('openApiKeys.expiryLabel')} required>
          <div className="open-api-key-editor-expiry-row">
            <Form.Item name="expiry_type" noStyle>
              <Select
                style={{ width: 140 }}
                disabled={disabled}
                options={[
                  ...EXPIRY_OPTIONS.map((option) => ({
                    value: option.value,
                    label: t(`openApiKeys.expiry${option.value}`),
                  })),
                  { value: 'forever', label: t('openApiKeys.expiryForever') },
                  { value: 'custom', label: t('openApiKeys.expiryCustom') },
                ]}
              />
            </Form.Item>
            {expiryText && (
              <span className="open-api-key-editor-expiry-hint">
                {t('openApiKeys.expiryAt', { date: expiryText })}
              </span>
            )}
          </div>
          {expiryType === 'custom' && (
            <Form.Item name="expiry_custom" noStyle>
              <DatePicker
                style={{ width: '100%', marginTop: 8 }}
                disabled={disabled}
                placeholder={t('openApiKeys.expiryCustomPlaceholder')}
              />
            </Form.Item>
          )}
        </Form.Item>
      </div>

      <Form.Item name="note" label={t('openApiKeys.noteLabel')}>
        <Input.TextArea
          placeholder={t('openApiKeys.notePlaceholder')}
          rows={2}
          maxLength={512}
          disabled={disabled}
        />
      </Form.Item>
    </SectionCard>
  );
}
