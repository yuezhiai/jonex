import React from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Input, Modal, Space, Typography, message } from 'antd';
import copy from 'copy-to-clipboard';

interface OpenApiKeySuccessModalProps {
  open: boolean;
  title: string;
  plaintext: string | null;
  idempotent: boolean;
  onClose: () => void;
}

/** 创建/重建成功：完整 Key 只展示一次 */
export default function OpenApiKeySuccessModal({
  open,
  title,
  plaintext,
  idempotent,
  onClose,
}: OpenApiKeySuccessModalProps) {
  const { t } = useTranslation();
  const hasPlaintext = !!plaintext && !idempotent;

  const copyText = async () => {
    if (!plaintext) return;
    const ok = await copy(plaintext);
    if (ok) message.success(t('common.copySuccess'));
    else message.error(t('openApiKeys.operationFailed'));
  };

  return (
    <Modal
      open={open}
      title={title}
      width={560}
      onCancel={onClose}
      footer={
        <Button type="primary" onClick={onClose}>
          {t('openApiKeys.done')}
        </Button>
      }
      destroyOnHidden
    >
      {hasPlaintext ? (
        <>
          <Alert
            type="warning"
            showIcon
            title={t('openApiKeys.plaintextWarning')}
            style={{ marginBottom: 16 }}
          />
          <Typography.Text type="secondary">{t('openApiKeys.plaintextLabel')}</Typography.Text>
          <Space.Compact style={{ width: '100%', marginTop: 8 }}>
            <Input.Password readOnly value={plaintext} />
            <Button onClick={copyText}>{t('openApiKeys.copyKey')}</Button>
          </Space.Compact>
        </>
      ) : (
        <Alert type="warning" showIcon title={t('openApiKeys.idempotentHint')} />
      )}
    </Modal>
  );
}
