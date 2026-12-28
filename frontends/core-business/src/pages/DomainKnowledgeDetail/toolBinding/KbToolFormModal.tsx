// 本库工具新建 / 编辑弹窗：基础信息 + 入参 / 出参 Schema + 运行时（与平台工具共用 ApiRuntimeFields）。
import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Checkbox, Form, Input, Modal, Select, Switch, Tabs, message } from 'antd';
import { RobotOutlined } from '@ant-design/icons';
import {
  ApiRuntimeFields,
  formValuesToRuntime,
  runtimeToFormValues,
  type ApiRuntimeFormValues, getErrorMessage } from '@jonex/shared-lib';
import type { KbTool } from '@/types/domainKnowledge';
import { listKbTools } from '@/api/kbTool';
import type { KbToolAiDraft, SaveKbToolPayload } from '@/api/kbTool';
import KbToolAiDraftModal from './KbToolAiDraftModal';

const { TextArea } = Input;
const TOOL_NAME_RE = /^[a-z][a-z0-9_]{1,127}$/;
const DEFAULT_INPUT_SCHEMA = '{\n  "type": "object",\n  "properties": {},\n  "required": []\n}';

interface FormValues extends ApiRuntimeFormValues {
  tool_name: string;
  name: string;
  description?: string;
  input_schema: string;
  output_schema?: string;
  enabled: boolean;
  read_only: boolean;
  /** 统一工具注册表：类型与能力配置 */
  kind?: string;
  vision_profile?: string;
  vision_mode?: string;
  model_ref_provider?: string;
  model_ref_tool_id?: string;
  model_ref_reference_id?: string;
  code_language?: string;
  code_source?: string;
  model_protocol?: string;
  model_base_url?: string;
  model_name?: string;
  model_auth_type?: string;
  model_supports_vision?: boolean;
  model_secret?: string;
}

interface Props {
  open: boolean;
  kbId: string;
  /** 为 null 时是新建 */
  tool: KbTool | null;
  onClose: () => void;
  onSubmit: (payload: SaveKbToolPayload) => Promise<void>;
}

function pretty(schema: Record<string, unknown> | undefined): string {
  if (!schema || !Object.keys(schema).length) return '';
  return JSON.stringify(schema, null, 2);
}

function parseObject(text?: string): Record<string, unknown> | undefined {
  const raw = (text ?? '').trim();
  if (!raw) return undefined;
  const v: unknown = JSON.parse(raw);
  if (!v || typeof v !== 'object' || Array.isArray(v)) throw new Error('not an object');
  return v as Record<string, unknown>;
}

export default function KbToolFormModal({ open, kbId, tool, onClose, onSubmit }: Props) {
  const { t } = useTranslation();
  const [form] = Form.useForm<FormValues>();
  const pickedKind = (Form.useWatch('kind', form) as string) || 'http';
  const isHttpKind = pickedKind === 'http' || pickedKind === 'echo';
  const visionMode = (Form.useWatch('vision_mode', form) as string) || 'profile';
  const modelRefProvider = (Form.useWatch('model_ref_provider', form) as string) || 'knowledge_base';
  const [modelTools, setModelTools] = useState<KbTool[]>([]);
  const [saving, setSaving] = useState(false);
  const [aiOpen, setAiOpen] = useState(false);
  const [readOnlySuggestion, setReadOnlySuggestion] = useState<{ value: boolean; reason: string } | null>(null);
  const isEdit = !!tool;

  useEffect(() => {
    if (!open || !kbId) return;
    let alive = true;
    listKbTools(kbId)
      .then((res) => {
        if (!alive) return;
        setModelTools((res.items || []).filter((x) => (x.kind || 'http') === 'model'));
      })
      .catch(() => { if (alive) setModelTools([]); });
    return () => { alive = false; };
  }, [open, kbId]);

  useEffect(() => {
    if (!open) return;
    form.resetFields();
    setAiOpen(false);
    setReadOnlySuggestion(null);
    if (tool) {
      form.setFieldsValue({
        tool_name: tool.toolName,
        name: tool.name,
        description: tool.description,
        input_schema: pretty(tool.inputSchema) || DEFAULT_INPUT_SCHEMA,
        output_schema: pretty(tool.outputSchema),
        enabled: tool.enabled,
        read_only: tool.readOnly,
        kind: tool.kind || 'http',
        vision_profile: (tool.capability?.vision_profile as string) || 'review.label_reader',
        vision_mode: tool.capability?.model_ref ? 'model_ref' : 'profile',
        model_ref_provider: ((tool.capability?.model_ref as any)?.provider) || 'knowledge_base',
        model_ref_tool_id: ((tool.capability?.model_ref as any)?.tool_id) || '',
        model_ref_reference_id: ((tool.capability?.model_ref as any)?.reference_id) || '',
        code_language: ((tool.capability?.code as any)?.language) || 'python',
        code_source: ((tool.capability?.code as any)?.source) || '',
        model_protocol: ((tool.capability?.model as any)?.protocol) || 'openai',
        model_base_url: ((tool.capability?.model as any)?.base_url) || '',
        model_name: ((tool.capability?.model as any)?.model) || '',
        model_auth_type: ((tool.capability?.model as any)?.auth?.type) || 'none',
        model_supports_vision: ((tool.capability?.model as any)?.capabilities?.supports_vision) === true,
        ...runtimeToFormValues(tool.runtime),
      });
    } else {
      form.setFieldsValue({
        input_schema: DEFAULT_INPUT_SCHEMA,
        output_schema: '',
        enabled: true,
        read_only: false,
        kind: 'http',
        vision_profile: 'review.label_reader',
        vision_mode: 'profile',
        model_ref_provider: 'knowledge_base',
        model_ref_tool_id: '',
        model_ref_reference_id: '',
        code_language: 'python',
        code_source: '',
        model_protocol: 'openai',
        model_auth_type: 'none',
        model_supports_vision: false,
        ...runtimeToFormValues({ type: 'api', method: 'POST', auth: { type: 'none' } }),
      });
    }
  }, [form, open, tool]);

  const schemaRule = (required: boolean) => ({
    validator: (_: unknown, value?: string) => {
      if (!(value ?? '').trim()) {
        return required ? Promise.reject(new Error(t('kbTool.schemaRequired'))) : Promise.resolve();
      }
      try {
        parseObject(value);
        return Promise.resolve();
      } catch {
        return Promise.reject(new Error(t('kbTool.schemaInvalid')));
      }
    },
  });

  const handleOk = async () => {
    let values: FormValues;
    try {
      values = await form.validateFields();
    } catch (err) {
      const first = (err as { errorFields?: Array<{ name: string }> })?.errorFields?.[0]?.name;
      if (first) form.scrollToField(first, { block: 'center' });
      message.warning(t('kbTool.validationFailed'));
      return;
    }
    const kind = (values.kind || 'http').trim();
    const runtimePart = kind === 'http' || kind === 'echo'
      ? formValuesToRuntime(values)
      : ({ runtime: null, secret: undefined, clear_secret: false } as ReturnType<typeof formValuesToRuntime>);
    let capability: Record<string, unknown> | undefined;
    if (kind === 'code') {
      capability = {
        code: { language: values.code_language || 'python', source: values.code_source || '' },
      };
    } else if (kind === 'model') {
      capability = {
        model: {
          protocol: values.model_protocol || 'openai',
          base_url: (values.model_base_url || '').trim(),
          model: (values.model_name || '').trim(),
          auth: { type: values.model_auth_type || 'none' },
          capabilities: { supports_text: true, supports_vision: !!values.model_supports_vision },
        },
      };
    } else if (kind === 'vision' || kind === 'ocr') {
      if ((values.vision_mode || 'profile') === 'model_ref') {
        const provider = values.model_ref_provider || 'knowledge_base';
        const ref: Record<string, unknown> = {
          provider,
          tool_id: (values.model_ref_tool_id || '').trim(),
        };
        if (provider === 'business_domain') {
          ref.reference_id = (values.model_ref_reference_id || '').trim();
        }
        capability = { model_ref: ref };
      } else {
        capability = { vision_profile: values.vision_profile || 'review.label_reader' };
      }
    }
    const payload: SaveKbToolPayload = {
      name: values.name.trim(),
      description: (values.description ?? '').trim() || null,
      input_schema: parseObject(values.input_schema) ?? {},
      output_schema: parseObject(values.output_schema) ?? {},
      runtime: runtimePart.runtime,
      enabled: values.enabled,
      read_only: !!values.read_only,
      kind,
      ...(capability ? { capability } : {}),
    };
    if (values.model_secret) payload.secret = values.model_secret;
    if (runtimePart.secret) payload.secret = runtimePart.secret;
    if (runtimePart.clear_secret) payload.clear_secret = true;
    if (!isEdit) payload.tool_name = values.tool_name.trim();
    setSaving(true);
    try {
      await onSubmit(payload);
      onClose();
    } catch (err) {
      message.error(getErrorMessage(err, t('common.saveFailed')));
    } finally {
      setSaving(false);
    }
  };

  const applyAiDraft = (draft: KbToolAiDraft) => {
    setReadOnlySuggestion(draft.readOnlySuggestion);
    const runtime = draft.runtime && typeof draft.runtime.url === 'string'
      ? { ...draft.runtime, url: draft.runtime.url.trim() }
      : draft.runtime;
    form.setFieldsValue({
      tool_name: draft.toolName,
      name: draft.name,
      description: draft.description,
      input_schema: pretty(draft.inputSchema) || DEFAULT_INPUT_SCHEMA,
      output_schema: pretty(draft.outputSchema),
      ...(runtime ? runtimeToFormValues(runtime) : {}),
    });
    // read_only 只给建议，不自动勾选
  };

  return (
    <Modal
      title={isEdit ? t('kbTool.editTitle') : t('kbTool.createTitle')}
      open={open}
      onOk={handleOk}
      onCancel={onClose}
      okText={t('common.save')}
      cancelText={t('common.cancel')}
      confirmLoading={saving}
      width={760}
      destroyOnHidden
    >
      {!isEdit && (
        <div style={{ marginBottom: 12 }}>
          <Button icon={<RobotOutlined />} onClick={() => setAiOpen(true)}>
            {t('kbTool.ai.open')}
          </Button>
        </div>
      )}
      <Form form={form} layout="vertical">
        <Tabs
          defaultActiveKey="basic"
          items={[
            {
              key: 'basic',
              label: t('kbTool.tabBasic'),
              forceRender: true,
              children: (
                <>
                  <Form.Item name="kind" label={t('kbTool.kind')} extra={t('kbTool.kindHint')}>
                    <Select options={['http', 'model', 'vision', 'ocr', 'code'].map((k) => ({ value: k, label: t('kbTool.kindOptions.' + k) }))} />
                  </Form.Item>
                  <Form.Item
                    name="tool_name"
                    label={t('kbTool.toolName')}
                    extra={isEdit ? t('kbTool.toolNameImmutable') : t('kbTool.toolNameHint')}
                    rules={[
                      { required: true, message: t('kbTool.toolNameRequired') },
                      { pattern: TOOL_NAME_RE, message: t('kbTool.toolNameInvalid') },
                    ]}
                  >
                    <Input disabled={isEdit} placeholder="query_card_status" maxLength={128} />
                  </Form.Item>
                  <Form.Item
                    name="name"
                    label={t('kbTool.name')}
                    rules={[{ required: true, whitespace: true, message: t('kbTool.nameRequired') }, { max: 255 }]}
                  >
                    <Input maxLength={255} />
                  </Form.Item>
                  <Form.Item name="description" label={t('kbTool.description')} extra={t('kbTool.descriptionHint')}>
                    <TextArea rows={2} maxLength={1000} />
                  </Form.Item>
                  <Form.Item
                    name="read_only"
                    label={t('toolRuntime.readOnly')}
                    valuePropName="checked"
                    extra={t('toolRuntime.readOnlyHint')}
                  >
                    <Checkbox>{t('toolRuntime.readOnlyCheckbox')}</Checkbox>
                  </Form.Item>
                  {readOnlySuggestion && (
                    <Alert
                      type="info"
                      showIcon
                      style={{ marginBottom: 12 }}
                      title={t('kbTool.ai.readOnlySuggestion', {
                        value: readOnlySuggestion.value
                          ? t('kbTool.ai.readOnlyYes')
                          : t('kbTool.ai.readOnlyNo'),
                        reason: readOnlySuggestion.reason || '—',
                      })}
                    />
                  )}
                  <Form.Item name="enabled" label={t('kbTool.enabled')} valuePropName="checked" extra={t('kbTool.enabledHint')}>
                    <Switch />
                  </Form.Item>
                </>
              ),
            },
            {
              key: 'config',
              label: t('kbTool.tabConfig'),
              forceRender: true,
              children: (
                <>
                  {pickedKind === 'model' ? (
                    <Alert
                      type="info"
                      showIcon
                      style={{ marginBottom: 12 }}
                      title={t('kbTool.externalEndpointNotice')}
                    />
                  ) : null}
                  {pickedKind === 'code' ? (
                    <>
                      <Form.Item name="code_language" label={t('kbTool.codeLanguage')}>
                        <Select
                          options={[
                            { value: 'python', label: 'Python' },
                            { value: 'javascript', label: 'JavaScript' },
                          ]}
                        />
                      </Form.Item>
                      <Form.Item name="code_source" label={t('kbTool.codeSource')} extra={t('kbTool.codeHint')}>
                        <TextArea
                          rows={12}
                          style={{ fontFamily: 'monospace', fontSize: 12 }}
                          placeholder={'def run(args):\n    return {"result": args}'}
                        />
                      </Form.Item>
                    </>
                  ) : isHttpKind ? (
                    <ApiRuntimeFields allowNone={false} hasSecret={!!tool?.hasSecret} />
                  ) : pickedKind === 'model' ? (
                    <>
                      <Form.Item name="model_protocol" label={t('kbTool.model.protocol')}>
                        <Select options={['openai', 'anthropic', 'vllm-compat'].map((v) => ({ value: v, label: v }))} />
                      </Form.Item>
                      <Form.Item name="model_base_url" label={t('kbTool.model.baseUrl')} extra={t('kbTool.model.baseUrlHint')}>
                        <Input placeholder="https://api.example.com" />
                      </Form.Item>
                      <Form.Item name="model_name" label={t('kbTool.model.model')}>
                        <Input placeholder="model-id" />
                      </Form.Item>
                      <Form.Item name="model_auth_type" label={t('kbTool.model.authType')}>
                        <Select options={['none', 'bearer', 'api_key_header', 'api_key_query', 'basic'].map((v) => ({ value: v, label: v }))} />
                      </Form.Item>
                      <Form.Item name="model_secret" label={t('kbTool.model.secret')} extra={t('kbTool.model.secretHint')}>
                        <Input.Password autoComplete="new-password" />
                      </Form.Item>
                      <Form.Item name="model_supports_vision" valuePropName="checked" label={t('kbTool.model.supportsVision')}>
                        <Checkbox>{t('kbTool.model.supportsVisionCheckbox')}</Checkbox>
                      </Form.Item>
                    </>
                  ) : (
                    <>
                      <Form.Item name="vision_mode" label={t('kbTool.visionMode')} extra={t('kbTool.visionModeHint')}>
                        <Select
                          options={[
                            { value: 'profile', label: t('kbTool.visionModeProfile') },
                            { value: 'model_ref', label: t('kbTool.visionModeModelRef') },
                          ]}
                        />
                      </Form.Item>
                      {visionMode === 'model_ref' ? (
                        <>
                          <Form.Item name="model_ref_provider" label={t('kbTool.modelRef.provider')}>
                            <Select
                              options={[
                                { value: 'knowledge_base', label: 'knowledge_base（本库 model 工具）' },
                                { value: 'business_domain', label: 'business_domain（平台/租户 model 工具，需引用）' },
                              ]}
                            />
                          </Form.Item>
                          {modelRefProvider === 'knowledge_base' ? (
                            <Form.Item name="model_ref_tool_id" label={t('kbTool.modelRef.toolId')}
                              extra={t('kbTool.modelRef.kbToolHint')}>
                              <Select
                                allowClear
                                showSearch
                                optionFilterProp="label"
                                placeholder={t('kbTool.modelRef.toolIdPlaceholder')}
                                options={modelTools.map((m) => ({
                                  value: m.id,
                                  label: m.name + '（' + m.toolName + '）',
                                }))}
                              />
                            </Form.Item>
                          ) : (
                            <>
                              <Form.Item name="model_ref_tool_id" label={t('kbTool.modelRef.toolId')}
                                extra={t('kbTool.modelRef.bdToolHint')}>
                                <Input placeholder="tool_xxx" />
                              </Form.Item>
                              <Form.Item name="model_ref_reference_id" label={t('kbTool.modelRef.referenceId')}
                                extra={t('kbTool.modelRef.referenceIdHint')}>
                                <Input placeholder="kb_ref_xxx" />
                              </Form.Item>
                            </>
                          )}
                          <Alert type="info" showIcon style={{ marginBottom: 12 }}
                            title={t('kbTool.modelRef.notice')} />
                        </>
                      ) : (
                        <Form.Item name="vision_profile" label={t('kbTool.visionProfile')} extra={t('kbTool.visionProfileHint')}>
                          <Select
                            options={[
                              { value: 'review.label_reader', label: 'review.label_reader' },
                              { value: 'review.ocr', label: 'review.ocr' },
                            ]}
                          />
                        </Form.Item>
                      )}
                    </>
                  )}
                </>
              ),
            },
            {
              key: 'schema',
              label: t('kbTool.tabSchema'),
              forceRender: true,
              children: (
                <>
                  <Form.Item
                    name="input_schema"
                    label={t('kbTool.inputSchema')}
                    extra={t('kbTool.inputSchemaHint')}
                    rules={[schemaRule(true)]}
                  >
                    <TextArea rows={7} style={{ fontFamily: 'monospace', fontSize: 12 }} />
                  </Form.Item>
                  <Form.Item name="output_schema" label={t('kbTool.outputSchema')} rules={[schemaRule(false)]}>
                    <TextArea rows={3} style={{ fontFamily: 'monospace', fontSize: 12 }} placeholder="{}" />
                  </Form.Item>
                </>
              ),
            },
          ]}
        />
      </Form>
      <KbToolAiDraftModal
        open={aiOpen}
        kbId={kbId}
        onClose={() => setAiOpen(false)}
        onApply={applyAiDraft}
      />
    </Modal>
  );
}
