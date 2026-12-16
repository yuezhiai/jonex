import React from 'react';
import { useTranslation } from 'react-i18next';
import { DatePicker, Form, Input, Radio } from 'antd';
import type { FormInstance } from 'antd';
import { ClockCircleOutlined } from '@ant-design/icons';
import type { Dayjs } from 'dayjs';
import { EXPIRY_OPTIONS, calcExpiryDate } from './expiry';

export interface KeyEditorFormValues {
  name?: string;
  note?: string;
  expiry_type?: string;
  expiry_custom?: Dayjs;
}

interface BasicInfoFieldsProps {
  form: FormInstance<KeyEditorFormValues>;
}

/**
 * 基础信息区：名称、备注、有效期。
 * 领域空间由租户 + 全局当前空间自动决定，不再在表单里展示或选择。
 */
export default function BasicInfoFields({ form }: BasicInfoFieldsProps) {
  const { t } = useTranslation();
  const expiryType = Form.useWatch('expiry_type', form);
  const customDate = Form.useWatch('expiry_custom', form);
  const expiryTo = calcExpiryDate(expiryType || 'forever', customDate);

  return (
    <section className="key-editor-card">
      <div className="key-editor-card-title">{t('keyEditor.basicSection')}</div>
      <Form.Item
        name="name"
        label={t('keyEditor.nameLabel')}
        rules={[{ required: true, whitespace: true, message: t('keyEditor.nameRequired') }]}
      >
        <Input placeholder={t('keyEditor.namePlaceholder')} maxLength={255} />
      </Form.Item>
      <Form.Item name="note" label={t('keyEditor.noteLabel')}>
        <Input.TextArea placeholder={t('keyEditor.notePlaceholder')} rows={2} maxLength={500} />
      </Form.Item>

      <Form.Item name="expiry_type" label={t('keyEditor.expiryLabel')} initialValue="12m">
        <Radio.Group>
          {EXPIRY_OPTIONS.map((option) => (
            <Radio.Button key={option.value} value={option.value}>
              {t(`keyEditor.expiry${option.value}`)}
            </Radio.Button>
          ))}
          <Radio.Button value="forever">{t('keyEditor.expiryForever')}</Radio.Button>
          <Radio.Button value="custom">{t('keyEditor.expiryCustom')}</Radio.Button>
        </Radio.Group>
      </Form.Item>
      {expiryType === 'custom' && (
        <Form.Item name="expiry_custom" label={t('keyEditor.expiryLabel')}>
          <DatePicker style={{ width: '100%' }} />
        </Form.Item>
      )}
      {expiryTo && (
        <div className="key-editor-expiry-hint">
          <ClockCircleOutlined />
          {t('keyEditor.expiryTo', { date: expiryTo })}
        </div>
      )}
    </section>
  );
}
