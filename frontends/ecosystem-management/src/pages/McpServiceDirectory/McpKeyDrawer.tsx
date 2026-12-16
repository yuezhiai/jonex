import {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { message } from 'antd';
import KeyEditorDrawer, { type KeyEditorSubmitValue } from '@/components/KeyEditorDrawer';
import { createMcpKey, updateMcpKey, type McpKeyCreateResult, type McpKeyItem } from '@/api/mcpKeys';
import { readPersistedSpaceId, onSpaceChanged } from '@jonex/shell-sdk';
import McpKeySuccessContent from './McpKeySuccessContent';
import useMcpKeyDrawerData from './useMcpKeyDrawerData';

/** 创建/编辑抽屉对外暴露的句柄 */
export type McpKeyDrawerHandle = {
  open: () => void;
  openEdit: (record: McpKeyItem) => void;
};

type McpKeyDrawerProps = { onSuccess?: () => void };

const genClientRequestId = () => {
  try {
    return crypto.randomUUID();
  } catch {
    return `kb-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
  }
};
/** MCP Key 抽屉：数据来自现有接口，表单主体复用 KeyEditorDrawer */
export const McpKeyDrawer = forwardRef<McpKeyDrawerHandle, McpKeyDrawerProps>(
  ({ onSuccess }, ref) => {
    const { t } = useTranslation();
    const [open, setOpen] = useState(false);
    const [saving, setSaving] = useState(false);
    const [clientRequestId, setClientRequestId] = useState<string | null>(null);
    const [result, setResult] = useState<McpKeyCreateResult | null>(null);
    const [editRecord, setEditRecord] = useState<McpKeyItem | null>(null);
    const [currentSpaceId, setCurrentSpaceId] = useState<string | null>(null);
    const { services, kbList, spaceNameMap } = useMcpKeyDrawerData(currentSpaceId);

    // 创建态跟随全局空间切换；编辑态不跟随
    useEffect(() => {
      return onSpaceChanged((spaceId) => {
        if (editRecord) return;
        setCurrentSpaceId(spaceId);
      });
    }, [editRecord]);

    const close = useCallback(
      (refresh = false) => {
        setOpen(false);
        setResult(null);
        setEditRecord(null);
        setClientRequestId(null);
        if (refresh) onSuccess?.();
      },
      [onSuccess],
    );

    useImperativeHandle(
      ref,
      () => ({
        open: () => {
          const spaceId = readPersistedSpaceId();
          if (!spaceId) {
            message.warning(t('mcpKeyManagement.noSpaceSelected'));
            return;
          }
          setEditRecord(null);
          setResult(null);
          setClientRequestId(genClientRequestId());
          setCurrentSpaceId(spaceId);
          setOpen(true);
        },
        openEdit: (record: McpKeyItem) => {
          setEditRecord(record);
          setResult(null);
          setClientRequestId(genClientRequestId());
          setCurrentSpaceId(record.space_id || null);
          if (!record.space_id) {
            message.warning(t('mcpKeyManagement.historicalKeyNoSpace'));
          }
          setOpen(true);
        },
      }),
      [t],
    );

    const spaces = useMemo(
      () =>
        currentSpaceId
          ? [{ id: currentSpaceId, name: spaceNameMap[currentSpaceId] ?? currentSpaceId }]
          : [],
      [currentSpaceId, spaceNameMap],
    );

    const serviceOptions = useMemo(
      () =>
        services
          .filter((service) => service.is_published && service.status !== 'stopped')
          .map((service) => ({
            id: service.id,
            name: service.name,
            space_id: service.space_id,
            tool: service.tool,
            kb_ids: service.kb_ids,
          })),
      [services],
    );

    const knowledgeBases = useMemo(
      () => kbList.map((kb) => ({ id: kb.id, name: kb.name, space_id: kb.space_id ?? '' })),
      [kbList],
    );

    const initialValue = useMemo(() => {
      if (!editRecord) return undefined;
      return {
        name: editRecord.name,
        note: editRecord.note || '',
        space_id: editRecord.space_id,
        expires_at: editRecord.expires_at,
        service_permissions: (editRecord.service_permissions || [])
          .filter((item) => item.permission_level === 'view' || item.permission_level === 'call')
          .map((item) => ({
            service_id: item.service_id,
            permission_level: item.permission_level as 'view' | 'call',
          })),
        allowed_kb_ids: editRecord.allowed_kb_ids || [],
        write_kb_ids: (editRecord.write_grants || []).map((grant) => grant.kb),
      };
    }, [editRecord]);

    const handleSubmit = async (value: KeyEditorSubmitValue) => {
      const common = {
        name: value.name || undefined,
        note: value.note || null,
        expires_at: value.expires_at,
        write_grants: value.write_kb_ids.length
          ? value.write_kb_ids.map((kb) => ({ kb, mode: 'all' as const, directories: [] }))
          : null,
        ...(value.space_id ? { allowed_kb_ids: value.allowed_kb_ids } : {}),
      };
      setSaving(true);
      try {
        if (editRecord) {
          await updateMcpKey(editRecord.id, {
            ...common,
            service_permissions: value.service_permissions,
          });
          message.success(t('mcpKeyManagement.editSuccess'));
          close(true);
        } else {
          if (!currentSpaceId) {
            message.warning(t('mcpKeyManagement.noSpaceSelected'));
            return;
          }
          const response = await createMcpKey({
            ...common,
            space_id: value.space_id || currentSpaceId,
            client_request_id: clientRequestId ?? genClientRequestId(),
            service_permissions: value.service_permissions,
          });
          setResult(response);
          onSuccess?.();
        }
      } catch (err: unknown) {
        message.error(
          err instanceof Error ? err.message : t('mcpKeyManagement.operationFailed'),
        );
      } finally {
        setSaving(false);
      }
    };

    return (
      <KeyEditorDrawer
        open={open}
        mode={editRecord ? 'edit' : 'create'}
        title={editRecord ? t('mcpKeyManagement.editTitle') : t('mcpKeyManagement.createTitle')}
        subtitle={
          editRecord
            ? t('mcpKeyManagement.drawerEditSubtitle')
            : t('mcpKeyManagement.drawerCreateSubtitle')
        }
        spaces={spaces}
        services={serviceOptions}
        knowledgeBases={knowledgeBases}
        initialValue={initialValue}
        resetToken={editRecord ? undefined : currentSpaceId ?? undefined}
        submitting={saving}
        successContent={result ? <McpKeySuccessContent result={result} /> : undefined}
        onClose={() => close(false)}
        onSubmit={handleSubmit}
      />
    );
  },
);
