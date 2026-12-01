import React from 'react';
import { useTranslation } from 'react-i18next';
import { DatePicker, Form, Input, Radio, Typography } from 'antd';
import type { FormInstance } from 'antd';
import type { Dayjs } from 'dayjs';
import { SectionCard } from '@jonex/shared-lib';
import { EXPIRY_OPTIONS, calcExpiryDate } from '@/components/KeyEditorDrawer/expiry';

export interface OpenApiBasicFormValues {
  name?: string;
  note?: string;
  expiry_type?: string;
  expiry_custom?: Dayjs;
}

interface OpenApiBasicFieldsProps {
  form: FormInstance<OpenApiBasicFormValues>;
}

/** 创建/编辑第一步：名称、备注、有效期（领域空间随列表筛选自动归属，不再由用户选择） */
export default function OpenApiBasicFields({ form }: OpenApiBasicFieldsProps) {
  const { t } = useTranslation();
  const expiryType = Form.useWatch('expiry_type', form);
  const customDate = Form.useWatch('expiry_custom', form);
  const expiryTo = calcExpiryDate(expiryType || 'forever', customDate);

  return (
    <SectionCard title={t('openApiKeys.basicSection')}>
      <Form.Item name="name" label={t('openApiKeys.nameLabel')}>
        <Input placeholder={t('openApiKeys.namePlaceholder')} maxLength={255} />
      </Form.Item>
      <Form.Item name="note" label={t('openApiKeys.noteLabel')}>
        <Input.TextArea placeholder={t('openApiKeys.notePlaceholder')} rows={2} maxLength={512} />
      </Form.Item>
      <Form.Item name="expiry_type" label={t('openApiKeys.expiryLabel')} initialValue="12m">
        <Radio.Group>
          {EXPIRY_OPTIONS.map((option) => (
            <Radio.Button key={option.value} value={option.value}>
              {t(`openApiKeys.expiry${option.value}`)}
            </Radio.Button>
          ))}
          <Radio.Button value="forever">{t('openApiKeys.expiryForever')}</Radio.Button>
          <Radio.Button value="custom">{t('openApiKeys.expiryCustom')}</Radio.Button>
        </Radio.Group>
      </Form.Item>
      {expiryType === 'custom' && (
        <Form.Item name="expiry_custom" label={t('openApiKeys.expiryLabel')}>
          <DatePicker style={{ width: '100%' }} />
        </Form.Item>
      )}
      {expiryTo && (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {t('openApiKeys.expiryTo', { date: expiryTo })}
        </Typography.Text>
      )}
    </SectionCard>
  );
}
