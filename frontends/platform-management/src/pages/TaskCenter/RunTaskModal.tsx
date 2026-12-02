import { useEffect, useMemo, useState } from 'react';
import {
  Alert,
  Button,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Spin,
  Switch,
  Typography,
  Upload,
  message,
} from 'antd';
import { DeleteOutlined, UploadOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { getDefinitionInputSchema, runDefinition } from '../../api/taskCenterDefinitions';
import type { FieldSpec } from '../../api/taskCenterDefinitions';
import { listKnowledgeBases } from '../../api/knowledgeBase';
import type { KnowledgeBaseOption } from '../../api/knowledgeBase';

interface RunTaskModalProps {
  open: boolean;
  definitionId: string | null;
  /** 定义所在空间：知识库下拉按它拉候选（执行会把文件落进所选库）。 */
  spaceId?: string | null;
  onCancel: () => void;
  /** 触发成功后回调（列表刷新 / 跳转由调用方决定） */
  onDone?: () => void;
}

interface RunField {
  name: string;
  spec: FieldSpec;
}

const asMessage = (e: unknown, fallback: string): string =>
  e instanceof Error && e.message ? e.message : fallback;

/**
 * 已发布版本的开始参数缓存（按定义 id）。
 *
 * 执行表单按 `GET /definitions/{id}/input-schema` 渲染；已发布版本不可变，按版本号缓存
 * 没有失效问题（重新发布会推进版本号，自然重取）。
 */
const schemaCache = new Map<
  string,
  { versionNo: number | null; status: string; schema: Record<string, FieldSpec> }
>();

/** 请求够快时干脆不画加载框：延迟一小段再显示，避免弹窗里闪一下 */
const SPINNER_DELAY_MS = 150;

/**
 * 知识库变量的识别口径（与文档 §12.9 一致）：编排作者可能用 `knowledge_id` 或
 * 旧契约的 `knowledge_base_id`；识别到就渲染知识库下拉，否则按普通字段处理。
 */
const KB_VAR_NAMES = ['knowledge_id', 'knowledge_base_id'];

/**
 * 「执行任务」弹窗：上传文件 + 其它开始参数，**一次请求**完成「落文件 + 建任务」。
 *
 * 与旧版的区别（2026-11-23 契约变更）：
 * - 表单按 `input-schema` 渲染（单次请求，不再取定义 + 版本两跳）；
 * - `type=file` 的字段是**文件选择**，不再让用户填 document_id；
 * - 提交走 multipart（`file` + `inputs` JSON），旧 JSON 形态会被后端拒绝；
 * - 执行接口只收一个文件：出现多个文件参数时直接提示去改编排。
 */
export default function RunTaskModal({ open, definitionId, spaceId, onCancel, onDone }: RunTaskModalProps) {
  const { t } = useTranslation();
  const [form] = Form.useForm<Record<string, unknown>>();
  const [fields, setFields] = useState<RunField[]>([]);
  const [versionNo, setVersionNo] = useState<number | null>(null);
  const [definitionStatus, setDefinitionStatus] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  /** 延迟显示的加载态：请求很快时整个弹窗里不会闪出 Spinner */
  const [showSpinner, setShowSpinner] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [file, setFile] = useState<File | null>(null);
  const [kbs, setKbs] = useState<KnowledgeBaseOption[]>([]);
  const [kbLoading, setKbLoading] = useState(false);
  const [kbError, setKbError] = useState<string | null>(null);

  const fileFields = useMemo(() => fields.filter(({ spec }) => spec.type === 'file'), [fields]);
  const plainFields = useMemo(() => fields.filter(({ spec }) => spec.type !== 'file'), [fields]);
  // 知识库变量：按契约口径回落识别；没识别到就按普通字段渲染（用户手填 ID）
  const kbVar = useMemo(() => fields.find(({ name }) => KB_VAR_NAMES.includes(name))?.name ?? null, [fields]);

  useEffect(() => {
    if (!open || !definitionId) return;
    let cancelled = false;
    setLoading(true);
    setShowSpinner(false);
    setLoadError(null);
    setFields([]);
    setFile(null);
    setVersionNo(null);
    setDefinitionStatus(null);
    form.resetFields();
    const spinnerTimer = setTimeout(() => {
      if (!cancelled) setShowSpinner(true);
    }, SPINNER_DELAY_MS);

    const apply = (schema: Record<string, FieldSpec>, nextVersion: number | null): void => {
      const next = Object.entries(schema).map(([name, spec]) => ({ name, spec }));
      setFields(next);
      setVersionNo(nextVersion);
      form.setFieldsValue(
        Object.fromEntries(
          next
            .filter(({ spec }) => spec.default !== undefined && spec.default !== null)
            .map(({ name, spec }) => [name, spec.default]),
        ),
      );
    };

    // 命中缓存先铺表单，再在后台确认版本号（已发布版本不可变）
    const cached = schemaCache.get(definitionId);
    if (cached) {
      apply(cached.schema, cached.versionNo);
      setDefinitionStatus(cached.status);
      setLoading(false);
    }

    (async () => {
      try {
        const res = await getDefinitionInputSchema(definitionId);
        if (cancelled) return;
        setDefinitionStatus(res.definition_status);
        if (!cached || cached.versionNo !== res.version_no) {
          schemaCache.set(definitionId, {
            versionNo: res.version_no,
            status: res.definition_status,
            schema: res.input_schema ?? {},
          });
          apply(res.input_schema ?? {}, res.version_no);
        }
      } catch (e: unknown) {
        // 缓存已经铺出表单时，后台刷新失败不打断用户
        if (!cancelled && !cached) setLoadError(asMessage(e, ''));
      } finally {
        if (!cancelled) {
          setLoading(false);
          setShowSpinner(false);
        }
      }
    })();
    return () => {
      cancelled = true;
      clearTimeout(spinnerTimer);
    };
    // t 不进依赖：换语言时不需要重新拉数据，而把它放进来会让 effect 随渲染重跑
  }, [open, definitionId, form]);

  // 知识库下拉的候选：只拉定义所在空间
  useEffect(() => {
    if (!open || !spaceId || !kbVar) {
      setKbs([]);
      setKbError(null);
      return;
    }
    let cancelled = false;
    setKbLoading(true);
    setKbError(null);
    listKnowledgeBases(spaceId)
      .then((rows) => {
        if (!cancelled) setKbs(rows);
      })
      .catch((e: unknown) => {
        if (!cancelled) setKbError(asMessage(e, ''));
      })
      .finally(() => {
        if (!cancelled) setKbLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, spaceId, kbVar]);

  /** 对象 / 数组入参在表单里按 JSON 文本收，提交前解析回真值 */
  const jsonFields = useMemo(
    () => new Set(fields.filter(({ spec }) => spec.type === 'object' || spec.type === 'array').map((f) => f.name)),
    [fields],
  );

  /** 弹窗整体不可提交的原因（按契约在同一次渲染里判定，按钮与提示同源） */
  const blockedReason = useMemo(() => {
    if (versionNo === null) return 'notPublished' as const;
    if (definitionStatus && definitionStatus !== 'published') return 'notPublished' as const;
    if (fileFields.length === 0) return 'noFile' as const;
    if (fileFields.length > 1) return 'multiFile' as const;
    return null;
  }, [versionNo, definitionStatus, fileFields]);

  const submit = async (): Promise<void> => {
    if (!definitionId || blockedReason) return;
    if (!file) {
      message.error(t('taskCenter.run.fileRequired'));
      return;
    }
    let raw: Record<string, unknown>;
    try {
      raw = await form.validateFields();
    } catch {
      // 表单自身的红字已经说明问题，不再弹一次
      return;
    }
    const payload: Record<string, unknown> = {};
    for (const { name, spec } of plainFields) {
      const value = raw[name];
      if (value === undefined || value === null || value === '') continue;
      if (jsonFields.has(name)) {
        try {
          payload[name] = JSON.parse(String(value));
        } catch {
          // validateFields 的 rule 已经拦过一次；这里兜直接调用 / 空串以外的情况
          message.error(t('taskCenter.run.invalidJson'));
          return;
        }
      } else {
        payload[name] = typeof value === 'string' ? value.trim() : value;
      }
    }
    setSubmitting(true);
    try {
      await runDefinition(definitionId, file, payload);
      message.success(t('taskCenter.run.success'));
      onDone?.();
    } catch (e: unknown) {
      message.error(asMessage(e, t('common.operationFailed')));
    } finally {
      setSubmitting(false);
    }
  };

  const blockedAlert = blockedReason
    ? {
        notPublished: t('taskCenter.run.notPublished'),
        noFile: t('taskCenter.run.noFileParam'),
        multiFile: t('taskCenter.run.multiFileParam'),
      }[blockedReason]
    : null;

  return (
    <Modal
      open={open}
      title={t('taskCenter.run.title')}
      width={560}
      onCancel={onCancel}
      onOk={submit}
      okText={t('taskCenter.run.title')}
      cancelText={t('common.cancel')}
      confirmLoading={submitting}
      okButtonProps={{ disabled: loading || Boolean(loadError) || Boolean(blockedReason) }}
      // 表单常驻挂载：载入期间就会 resetFields / setFieldsValue，控件没挂上会报「useForm 未连接」
      forceRender
    >
      {/* 载入态给一块有高度的居中区域：裸 Spin 贴在弹窗左上角，看起来像没渲染好 */}
      {loading && showSpinner ? (
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', minHeight: 120 }}>
          <Spin />
        </div>
      ) : null}
      {loadError ? <Alert type="error" showIcon title={loadError} /> : null}
      {!loading && blockedAlert ? <Alert type="warning" showIcon title={blockedAlert} /> : null}

      <Form
        form={form}
        layout="vertical"
        preserve={false}
        // 仅隐藏不卸载：卸载后表单实例断连，载入完成的回填写不进去
        style={{ display: loading || loadError || blockedReason ? 'none' : undefined }}
      >
        {plainFields.map(({ name, spec }) => {
          const isKb = name === kbVar;
          return (
            <Form.Item
              key={name}
              name={name}
              label={name}
              extra={
                isKb && kbError
                  ? t('taskCenter.run.kbLoadFailed')
                  : spec.description || undefined
              }
              validateStatus={isKb && kbError ? 'error' : undefined}
              valuePropName={spec.type === 'boolean' ? 'checked' : 'value'}
              rules={[
                { required: spec.required, message: t('taskCenter.run.required', { name }) },
                ...(jsonFields.has(name)
                  ? [
                      {
                        validator: (_: unknown, value: unknown) =>
                          value === undefined || value === '' || isJson(String(value))
                            ? Promise.resolve()
                            : Promise.reject(new Error(t('taskCenter.run.invalidJson'))),
                      },
                    ]
                  : []),
              ]}
            >
              {isKb && spaceId ? (
                <Select
                  loading={kbLoading}
                  showSearch
                  optionFilterProp="label"
                  placeholder={t('taskCenter.run.kbPlaceholder')}
                  notFoundContent={kbLoading ? undefined : t('taskCenter.run.kbEmpty')}
                  // 知识库的 status 是同步态（synced 等），不是「可用/禁用」；这里不按它过滤
                  options={kbs.map((kb) => ({ value: kb.id, label: kb.name }))}
                />
              ) : spec.type === 'boolean' ? (
                <Switch />
              ) : spec.type === 'number' ? (
                <InputNumber style={{ width: '100%' }} />
              ) : jsonFields.has(name) ? (
                <Input.TextArea rows={3} placeholder={t('taskCenter.run.json')} />
              ) : (
                <Input allowClear />
              )}
            </Form.Item>
          );
        })}
      </Form>

      {!loading && !loadError && !blockedReason ? (
        <Form.Item label={t('taskCenter.run.file')} required style={{ marginBottom: 0 }}>
          {!file ? (
            <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
              <Upload
                beforeUpload={(next) => {
                  setFile(next);
                  return false;
                }}
                showUploadList={false}
                maxCount={1}
                disabled={submitting}
              >
                <Button icon={<UploadOutlined />}>{t('taskCenter.run.selectFile')}</Button>
              </Upload>
              <Typography.Text type="secondary">{t('taskCenter.run.fileRequired')}</Typography.Text>
            </div>
          ) : (
            <div style={{ display: 'flex', alignItems: 'center', gap: 12, width: '100%' }}>
              <Typography.Text
                ellipsis
                style={{ flex: 1, minWidth: 0 }}
                title={file.name}
              >
                {file.name}
              </Typography.Text>
              <Button
                type="text"
                danger
                icon={<DeleteOutlined />}
                aria-label={t('taskCenter.run.removeFile')}
                title={t('taskCenter.run.removeFile')}
                disabled={submitting}
                onClick={() => setFile(null)}
              />
            </div>
          )}
        </Form.Item>
      ) : null}
    </Modal>
  );
}

function isJson(value: string): boolean {
  try {
    JSON.parse(value);
    return true;
  } catch {
    return false;
  }
}
