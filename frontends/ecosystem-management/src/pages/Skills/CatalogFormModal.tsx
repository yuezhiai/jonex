// 工具目录新建 / 编辑弹窗（平台管理员）：基础信息 + 入参 / 出参 Schema + 运行时配置。
// 运行时表单段与知识库工具共用 @jonex/shared-lib 的 ApiRuntimeFields（echo / API）。
import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Checkbox, Form, Input, Modal, Select, Tabs, message } from 'antd';
import {
  ApiRuntimeFields,
  formValuesToRuntime,
  runtimeToFormValues,
  type ApiRuntimeFormValues,
} from '@jonex/shared-lib';
import type { CatalogItem, SaveCatalogPayload } from '../../api/skills';
import { CATEGORY_LABEL_KEYS, formatJsonSchema, kindOptions } from './shared';

const { TextArea } = Input;

const CATEGORY_OPTIONS = ['image', 'voice', 'document', 'video', 'fusion', 'custom'] as const;
const TOOL_NAME_RE = /^[a-z][a-z0-9_]{1,127}$/;
const DEFAULT_INPUT_SCHEMA = '{\n  "type": "object",\n  "properties": {},\n  "required": []\n}';

interface FormValues extends ApiRuntimeFormValues {
  tool_name: string;
  name: string;
  category: string;
  status: 'published' | 'disabled';
  description?: string;
  instruction?: string;
  tags?: string[];
  input_schema: string;
  output_schema?: string;
  read_only: boolean;
  kind?: string;
  vision_profile?: string;
  model_protocol?: string;
  model_base_url?: string;
  model_name?: string;
  model_auth_type?: string;
  model_supports_vision?: boolean;
  model_secret?: string;
  code_language?: string;
  code_source?: string;
}

interface CatalogFormModalProps {
  open: boolean;
  /** 为 null 时是新建 */
  item: CatalogItem | null;
  onClose: () => void;
  onSubmit: (data: SaveCatalogPayload) => Promise<void>;
}

function parseJsonObject(text: string | undefined): Record<string, unknown> | undefined {
  const raw = (text ?? '').trim();
  if (!raw) return undefined;
  const value: unknown = JSON.parse(raw);
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('not an object');
  return value as Record<string, unknown>;
}

const CatalogFormModal: React.FC<CatalogFormModalProps> = ({ open, item, onClose, onSubmit }) => {
  const { t } = useTranslation();
  const [form] = Form.useForm<FormValues>();
  const pickedKind = (Form.useWatch('kind', form) as string) || 'skill';
  const isHttpKind = ['skill', 'http', 'echo'].includes(pickedKind);
  const [saving, setSaving] = useState(false);
  const isEdit = !!item;

  useEffect(() => {
    if (!open) return;
    form.resetFields();
    if (item) {
      form.setFieldsValue({
        tool_name: item.tool_name,
        name: item.name,
        category: item.category,
        status: item.status,
        description: item.description ?? '',
        instruction: item.instruction ?? '',
        tags: item.tags ?? [],
        input_schema: formatJsonSchema(item.input_schema ?? {}),
        output_schema: Object.keys(item.output_schema ?? {}).length ? formatJsonSchema(item.output_schema) : '',
        read_only: item.read_only === true,
        kind: item.kind || 'skill',
        vision_profile: (item.capability?.vision_profile as string) || 'review.label_reader',
        model_protocol: ((item.capability?.model as any)?.protocol) || 'openai',
        model_base_url: ((item.capability?.model as any)?.base_url) || '',
        model_name: ((item.capability?.model as any)?.model) || '',
        model_auth_type: ((item.capability?.model as any)?.auth?.type) || 'none',
        model_supports_vision: ((item.capability?.model as any)?.capabilities?.supports_vision) === true,
        code_language: ((item.capability?.code as any)?.language) || 'python',
        code_source: ((item.capability?.code as any)?.source) || '',
        ...runtimeToFormValues(item.runtime as Record<string, any> | null),
      });
    } else {
      form.setFieldsValue({
        category: 'custom',
        status: 'published',
        tags: [],
        input_schema: DEFAULT_INPUT_SCHEMA,
        output_schema: '',
        read_only: false,
        kind: 'skill',
        vision_profile: 'review.label_reader',
        model_protocol: 'openai',
        model_auth_type: 'none',
        model_supports_vision: false,
        code_language: 'python',
        code_source: '',
        ...runtimeToFormValues({ type: 'echo' }),
      });
    }
  }, [open, item, form]);

  const jsonValidator = (required: boolean) => (_rule: unknown, value: string | undefined) => {
    if (!(value ?? '').trim()) {
      return required ? Promise.reject(t('skills.catalog.schemaRequired')) : Promise.resolve();
    }
    try {
      parseJsonObject(value);
      return Promise.resolve();
    } catch {
      return Promise.reject(t('skills.catalog.schemaInvalidJson'));
    }
  };

  const handleOk = async () => {
    let values: FormValues;
    try {
      values = await form.validateFields();
    } catch {
      return; // 表单校验失败，错误已在字段下展示
    }
    const kind = (values.kind || 'skill').trim();
    const isHttp = kind === 'http' || kind === 'echo' || kind === 'skill';
    const runtimePart = isHttp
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
      capability = { vision_profile: values.vision_profile || 'review.label_reader' };
    }
    const kindChanged = isEdit && (item?.kind || 'skill') !== kind;
    const payload: SaveCatalogPayload = {
      name: values.name.trim(),
      category: values.category,
      status: values.status,
      description: (values.description ?? '').trim() || null,
      tags: values.tags ?? [],
      input_schema: parseJsonObject(values.input_schema) ?? {},
      output_schema: parseJsonObject(values.output_schema) ?? {},
      runtime: isHttp ? runtimePart.runtime : null,
      read_only: !!values.read_only,
      kind,
    };
    if (capability) payload.capability = capability;
    else if (kindChanged) payload.capability = {};
    if (values.model_secret) payload.secret = values.model_secret;
    if (runtimePart.secret) payload.secret = runtimePart.secret;
    if (runtimePart.clear_secret) payload.clear_secret = true;
    const instruction = (values.instruction ?? '').trim();
    if (instruction || isEdit) payload.instruction = instruction;
    if (!isEdit) payload.tool_name = values.tool_name.trim();
    setSaving(true);
    try {
      await onSubmit(payload);
      onClose();
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : t('common.saveFailed'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Modal
      title={isEdit ? t('skills.catalog.editTitle') : t('skills.catalog.createTitle')}
      open={open}
      onOk={handleOk}
      onCancel={onClose}
      okText={t('common.save')}
      cancelText={t('common.cancel')}
      confirmLoading={saving}
      width={760}
      destroyOnHidden
    >
      <Alert type="info" showIcon style={{ marginBottom: 16 }} message={t('skills.catalog.sharedHint')} />
      {item && ['model', 'vision', 'ocr'].includes(item.kind || '') ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message={t('skills.catalog.externalEndpointNotice')}
        />
      ) : null}
      <Form form={form} layout="vertical">
        <Tabs
          defaultActiveKey="basic"
          items={[
            {
              key: 'basic',
              label: t('skills.catalog.tabBasic'),
              forceRender: true,
              children: (
                <>
                  <Form.Item
                    name="tool_name"
                    label={t('skills.toolName')}
                    extra={isEdit ? t('skills.catalog.toolNameImmutable') : t('skills.catalog.toolNameHint')}
                    rules={[
                      { required: true, message: t('skills.catalog.toolNameRequired') },
                      { pattern: TOOL_NAME_RE, message: t('skills.catalog.toolNameInvalid') },
                    ]}
                  >
                    <Input disabled={isEdit} placeholder="query_card_status" maxLength={128} />
                  </Form.Item>

                  <Form.Item
                    name="name"
                    label={t('common.name')}
                    rules={[
                      { required: true, whitespace: true, message: t('common.nameRequired') },
                      { max: 255, message: t('skills.catalog.nameTooLong') },
                    ]}
                  >
                    <Input maxLength={255} />
                  </Form.Item>

                  <Form.Item name="kind" label={t('skills.kindTitle')} extra={t('skills.kindHint')}>
                    <Select options={kindOptions(t)} />
                  </Form.Item>
                  <div style={{ display: 'flex', gap: 16 }}>
                    <Form.Item name="category" label={t('skills.categoryLabel')} style={{ flex: 1 }} rules={[{ required: true }]}>
                      <Select options={CATEGORY_OPTIONS.map((c) => ({ label: t(CATEGORY_LABEL_KEYS[c]), value: c }))} />
                    </Form.Item>
                    <Form.Item
                      name="status"
                      label={t('common.status')}
                      style={{ flex: 1 }}
                      extra={t('skills.catalog.statusHint')}
                      rules={[{ required: true }]}
                    >
                      <Select
                        options={[
                          { label: t('skills.catalog.statusPublished'), value: 'published' },
                          { label: t('skills.catalog.statusDisabled'), value: 'disabled' },
                        ]}
                      />
                    </Form.Item>
                  </div>

                  <Form.Item name="description" label={t('common.description')}>
                    <TextArea rows={2} maxLength={1000} />
                  </Form.Item>

                  <Form.Item
                    name="instruction"
                    label={t('skills.instruction')}
                    extra={t('skills.catalog.instructionHint')}
                    rules={isEdit ? [{ required: true, whitespace: true, message: t('skills.catalog.instructionRequired') }] : []}
                  >
                    <TextArea rows={3} maxLength={4000} />
                  </Form.Item>

                  <Form.Item name="tags" label={t('skills.catalog.tags')} extra={t('skills.catalog.tagsHint')}>
                    <Select mode="tags" tokenSeparators={[',', '，']} open={false} />
                  </Form.Item>

                  <Form.Item
                    name="read_only"
                    label={t('toolRuntime.readOnly')}
                    valuePropName="checked"
                    extra={t('toolRuntime.readOnlyHint')}
                  >
                    <Checkbox>{t('toolRuntime.readOnlyCheckbox')}</Checkbox>
                  </Form.Item>
                </>
              ),
            },
            {
              key: 'config',
              label: t('skills.catalog.tabConfig'),
              forceRender: true,
              children: (
                <>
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
                  ) : pickedKind === 'model' ? (
                    <>
                      <Alert type="info" showIcon style={{ marginBottom: 12 }}
                        message={t('skills.catalog.externalEndpointNotice')} />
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
                  ) : isHttpKind ? (
                    <ApiRuntimeFields allowNone hasSecret={!!item?.has_secret} />
                  ) : (
                    <Form.Item name="vision_profile" label={t('kbTool.visionProfile')} extra={t('kbTool.visionProfileHint')}>
                      <Select options={[
                        { value: 'review.label_reader', label: 'review.label_reader' },
                        { value: 'review.ocr', label: 'review.ocr' },
                      ]} />
                    </Form.Item>
                  )}
                </>
              ),
            },
            {
              key: 'schema',
              label: t('skills.catalog.tabSchema'),
              forceRender: true,
              children: (
                <>
                  <Form.Item
                    name="input_schema"
                    label={t('skills.inputSchema')}
                    extra={t('skills.catalog.inputSchemaHint')}
                    rules={[{ validator: jsonValidator(true) }]}
                  >
                    <TextArea rows={8} style={{ fontFamily: 'monospace', fontSize: 12 }} />
                  </Form.Item>

                  <Form.Item
                    name="output_schema"
                    label={t('skills.outputSchema')}
                    rules={[{ validator: jsonValidator(false) }]}
                  >
                    <TextArea rows={4} style={{ fontFamily: 'monospace', fontSize: 12 }} placeholder="{}" />
                  </Form.Item>
                </>
              ),
            },
          ]}
        />
      </Form>
    </Modal>
  );
};

export default CatalogFormModal;
