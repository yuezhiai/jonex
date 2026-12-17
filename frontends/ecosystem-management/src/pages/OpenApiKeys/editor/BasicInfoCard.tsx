import React from 'react';
import { useTranslation } from 'react-i18next';
import { DatePicker, Form, Input, Select } from 'antd';
import type { FormInstance } from 'antd';
import dayjs, { type Dayjs } from 'dayjs';
import { SectionCard } from '@jonex/shared-lib';
import { EXPIRY_OPTIONS, calcExpiry } from '@/components/KeyEditorDrawer/expiry';
import {
  MAX_KEY_NAME_LENGTH,
  MAX_KEY_NOTE_LENGTH,
  hasControlChars,
  isDuplicateKeyName,
  type ExistingKeyRef,
} from './keyNameValidation';

export interface EditorBasicValues {
  name?: string;
  note?: string;
  expiry_type?: string;
  expiry_custom?: Dayjs;
}

interface BasicInfoCardProps {
  form: FormInstance<EditorBasicValues>;
  disabled?: boolean;
  /** 当前空间已有 Key，用于前端预校验重名 */
  existingKeys?: ExistingKeyRef[];
  /** 编辑场景排除自身，避免原名称被判重名 */
  excludeKeyId?: string;
}

/** 基础信息：名称与有效期并排，描述独占一行 */
export default function BasicInfoCard({
  form,
  disabled,
  existingKeys = [],
  excludeKeyId,
}: BasicInfoCardProps) {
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
            {
              required: true,
              whitespace: true,
              message: t('openApiKeys.nameRequired'),
            },
            {
              max: MAX_KEY_NAME_LENGTH,
              message: t('openApiKeys.nameMaxLength', { max: MAX_KEY_NAME_LENGTH }),
            },
            {
              validator: (_, value?: string) => {
                if (hasControlChars(value)) {
                  return Promise.reject(new Error(t('openApiKeys.nameInvalid')));
                }
                if (isDuplicateKeyName(value, existingKeys, excludeKeyId)) {
                  return Promise.reject(new Error(t('openApiKeys.nameDuplicate')));
                }
                return Promise.resolve();
              },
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

      <Form.Item
        name="note"
        label={t('openApiKeys.noteLabel')}
        rules={[
          {
            max: MAX_KEY_NOTE_LENGTH,
            message: t('openApiKeys.noteMaxLength', { max: MAX_KEY_NOTE_LENGTH }),
          },
        ]}
      >
        <Input.TextArea
          placeholder={t('openApiKeys.notePlaceholder')}
          rows={2}
          maxLength={MAX_KEY_NOTE_LENGTH}
          disabled={disabled}
        />
      </Form.Item>
    </SectionCard>
  );
}
