import React, { useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Drawer } from 'antd';
import { KeyOutlined } from '@ant-design/icons';
import KeyEditorForm, { type KeyEditorFormHandle } from './KeyEditorForm';
import type {
  KeyEditorInitialValue,
  KeyEditorKnowledgeBase,
  KeyEditorService,
  KeyEditorSpace,
  KeyEditorSubmitValue,
} from './types';
import './index.css';

export type {
  KeyEditorInitialValue,
  KeyEditorKnowledgeBase,
  KeyEditorService,
  KeyEditorSpace,
  KeyEditorSubmitValue,
};

export interface KeyEditorDrawerProps {
  open: boolean;
  mode: 'create' | 'edit';
  title: string;
  subtitle?: string;
  spaces: KeyEditorSpace[];
  services: KeyEditorService[];
  knowledgeBases: KeyEditorKnowledgeBase[];
  initialValue?: KeyEditorInitialValue;
  /** 外部空间切换时变化，用于清空依赖该空间的选择 */
  resetToken?: string;
  submitting?: boolean;
  /** 有值时用成功内容替换表单（如 MCP 的一次性明文与连接配置） */
  successContent?: React.ReactNode;
  onClose: () => void;
  onSubmit: (value: KeyEditorSubmitValue) => void;
}

/** 创建 / 编辑 Key 的共用抽屉：两个页面只负责数据来源与提交动作 */
export default function KeyEditorDrawer({
  open,
  mode,
  title,
  subtitle,
  spaces,
  services,
  knowledgeBases,
  initialValue,
  resetToken,
  submitting,
  successContent,
  onClose,
  onSubmit,
}: KeyEditorDrawerProps) {
  const { t } = useTranslation();
  const formRef = useRef<KeyEditorFormHandle>(null);
  const isSuccess = !!successContent;

  return (
    <Drawer
      className="key-editor-drawer"
      title={
        <div className="key-editor-drawer-title">
          <span className="key-editor-drawer-title-icon">
            <KeyOutlined />
          </span>
          <div>
            <div className="key-editor-drawer-title-main">{title}</div>
            {subtitle && <div className="key-editor-drawer-title-sub">{subtitle}</div>}
          </div>
        </div>
      }
      placement="right"
      size={700}
      open={open}
      onClose={onClose}
      destroyOnHidden
      footer={
        <div className="key-editor-drawer-footer">
          {isSuccess ? (
            <Button type="primary" onClick={onClose}>
              {t('keyEditor.done')}
            </Button>
          ) : (
            <>
              <Button onClick={onClose}>{t('common.cancel')}</Button>
              <Button
                type="primary"
                loading={submitting}
                onClick={() => formRef.current?.submit()}
              >
                {mode === 'edit' ? t('keyEditor.submitSave') : t('keyEditor.submitCreate')}
              </Button>
            </>
          )}
        </div>
      }
    >
      {isSuccess ? (
        successContent
      ) : (
        <KeyEditorForm
          ref={formRef}
          mode={mode}
          spaces={spaces}
          services={services}
          knowledgeBases={knowledgeBases}
          initialValue={initialValue}
          resetToken={resetToken}
          onSubmit={onSubmit}
        />
      )}
    </Drawer>
  );
}
