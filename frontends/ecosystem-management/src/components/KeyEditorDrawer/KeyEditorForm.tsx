import React, { forwardRef, useEffect, useImperativeHandle, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Form, message } from 'antd';
import dayjs from 'dayjs';
import BasicInfoFields, { type KeyEditorFormValues } from './BasicInfoFields';
import AuthorizationFields from './AuthorizationFields';
import { calcExpiry } from './expiry';
import type {
  KeyEditorInitialValue,
  KeyEditorKnowledgeBase,
  KeyEditorService,
  KeyEditorSpace,
  KeyEditorSubmitValue,
  ServicePermissionLevel,
} from './types';

export interface KeyEditorFormHandle {
  submit: () => void;
}

interface KeyEditorFormProps {
  mode: 'create' | 'edit';
  spaces: KeyEditorSpace[];
  services: KeyEditorService[];
  knowledgeBases: KeyEditorKnowledgeBase[];
  initialValue?: KeyEditorInitialValue;
  /** 外部空间切换时递增/变化，用于清空依赖该空间的选择 */
  resetToken?: string;
  onSubmit: (value: KeyEditorSubmitValue) => void;
}

function buildInitialFormValues(
  mode: 'create' | 'edit',
  initial: KeyEditorInitialValue,
  spaceId: string,
): KeyEditorFormValues {
  const isEdit = mode === 'edit';
  return {
    name: initial.name ?? '',
    note: initial.note ?? '',
    space_id: spaceId || undefined,
    expiry_type: isEdit ? (initial.expires_at ? 'custom' : 'forever') : '12m',
    expiry_custom: initial.expires_at ? dayjs(initial.expires_at) : undefined,
  };
}

function buildInitialSelected(
  initial: KeyEditorInitialValue,
): Record<string, ServicePermissionLevel> {
  const selected: Record<string, ServicePermissionLevel> = {};
  (initial.service_permissions ?? []).forEach((item) => {
    if (item.permission_level === 'view' || item.permission_level === 'call') {
      selected[item.service_id] = item.permission_level;
    }
  });
  return selected;
}

/** 创建 / 编辑 Key 的共用表单主体：基础信息 + 服务授权 + 知识库范围 + 写入授权 */
const KeyEditorForm = forwardRef<KeyEditorFormHandle, KeyEditorFormProps>(
  ({ mode, spaces, services, knowledgeBases, initialValue, resetToken, onSubmit }, ref) => {
    const { t } = useTranslation();
    const initial = useMemo<KeyEditorInitialValue>(() => initialValue ?? {}, [initialValue]);
    const initialSpaceId = initial.space_id ?? spaces[0]?.id ?? '';
    const [form] = Form.useForm<KeyEditorFormValues>();
    const [selected, setSelected] = useState<Record<string, ServicePermissionLevel>>(() =>
      buildInitialSelected(initial),
    );
    const [kbScopeMode, setKbScopeMode] = useState<'specified' | 'all'>(() => {
      if (mode === 'create') return 'specified';
      return (initial.allowed_kb_ids ?? []).length > 0 ? 'specified' : 'all';
    });
    const [allowedKbIds, setAllowedKbIds] = useState<string[]>(initial.allowed_kb_ids ?? []);
    const [writeEnabled, setWriteEnabled] = useState((initial.write_kb_ids ?? []).length > 0);
    const [writeKbIds, setWriteKbIds] = useState<string[]>(initial.write_kb_ids ?? []);
    const lastResetToken = useRef(resetToken);

    useEffect(() => {
      if (lastResetToken.current === resetToken) return;
      lastResetToken.current = resetToken;
      // 外部空间切换时同步表单里的空间值，否则可见服务仍按旧空间过滤
      form.setFieldValue('space_id', spaces[0]?.id);
      setSelected({});
      setAllowedKbIds([]);
      setKbScopeMode('specified');
      setWriteEnabled(false);
      setWriteKbIds([]);
    }, [resetToken, form, spaces]);

    const watchedSpaceId = Form.useWatch('space_id', form);
    const effectiveSpaceId = watchedSpaceId || initialSpaceId;
    const visibleServices = useMemo(
      () => services.filter((service) => !effectiveSpaceId || service.space_id === effectiveSpaceId),
      [services, effectiveSpaceId],
    );
    const visibleKnowledgeBases = useMemo(
      () => knowledgeBases.filter((kb) => !effectiveSpaceId || kb.space_id === effectiveSpaceId),
      [knowledgeBases, effectiveSpaceId],
    );

    /** 切换空间后清空依赖该空间的选择，避免跨空间残留 */
    const resetDependentSelections = () => {
      setSelected({});
      setAllowedKbIds([]);
      setKbScopeMode('specified');
      setWriteEnabled(false);
      setWriteKbIds([]);
    };

    const handleSubmit = async () => {
      let values: KeyEditorFormValues;
      try {
        values = await form.validateFields();
      } catch {
        return;
      }
      const servicePermissions = Object.entries(selected).map(([service_id, permission_level]) => ({
        service_id,
        permission_level,
      }));
      if (servicePermissions.length === 0 && !writeEnabled) {
        message.error(t('keyEditor.atLeastOneAuth'));
        return;
      }
      if (kbScopeMode === 'specified' && allowedKbIds.length === 0) {
        message.error(t('keyEditor.kbRequired'));
        return;
      }
      if (writeEnabled && writeKbIds.length === 0) {
        message.error(t('keyEditor.writeRequired'));
        return;
      }
      onSubmit({
        name: (values.name ?? '').trim(),
        note: (values.note ?? '').trim(),
        space_id: effectiveSpaceId,
        expires_at: calcExpiry(values.expiry_type || '12m', values.expiry_custom),
        service_permissions: servicePermissions,
        allowed_kb_ids: kbScopeMode === 'all' ? [] : allowedKbIds,
        write_kb_ids: writeEnabled ? writeKbIds : [],
      });
    };

    useImperativeHandle(ref, () => ({
      submit: () => {
        void handleSubmit();
      },
    }));

    return (
      <Form
        form={form}
        layout="vertical"
        initialValues={buildInitialFormValues(mode, initial, initialSpaceId)}
        onValuesChange={(changed) => {
          if ('space_id' in changed) resetDependentSelections();
        }}
      >
        <BasicInfoFields form={form} spaces={spaces} />
        <AuthorizationFields
          services={visibleServices}
          knowledgeBases={visibleKnowledgeBases}
          selected={selected}
          onSelectedChange={setSelected}
          kbScopeMode={kbScopeMode}
          onKbScopeModeChange={(next) => {
            setKbScopeMode(next);
            if (next === 'all') setAllowedKbIds([]);
          }}
          allowedKbIds={allowedKbIds}
          onAllowedKbIdsChange={setAllowedKbIds}
          writeEnabled={writeEnabled}
          onWriteEnabledChange={(enabled) => {
            setWriteEnabled(enabled);
            if (!enabled) setWriteKbIds([]);
          }}
          writeKbIds={writeKbIds}
          onWriteKbIdsChange={setWriteKbIds}
        />
      </Form>
    );
  },
);

KeyEditorForm.displayName = 'KeyEditorForm';

export default KeyEditorForm;
