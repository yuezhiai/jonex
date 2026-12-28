import React, { useEffect } from 'react';
import { Form, Input, Modal, Select, Switch } from 'antd';
import type {
  AttributeDataType,
  OntologyAttributeDefinition,
  OntologyAttributeSavePayload,
} from '@/api/ontologyDefinitions';

// ─── 属性新增 / 编辑弹窗 ───────────────────────────────────────

interface AttributeFormValues {
  name: string;
  code: string;
  description?: string;
  data_type: AttributeDataType;
  required?: boolean;
  parent_attributes?: string[];
  enum_values?: string[];
}

interface AttributeFormModalProps {
  open: boolean;
  editing: OntologyAttributeDefinition | null;
  parentOptions: { value: string; label: string }[];
  submitting: boolean;
  onCancel: () => void;
  onSubmit: (payload: OntologyAttributeSavePayload) => void;
}

const AttributeFormModal: React.FC<AttributeFormModalProps> = ({
  open,
  editing,
  parentOptions,
  submitting,
  onCancel,
  onSubmit,
}) => {
  const [form] = Form.useForm<AttributeFormValues>();
  const dataType = Form.useWatch('data_type', form) as AttributeDataType | undefined;

  useEffect(() => {
    if (!open) return;
    if (editing) {
      form.setFieldsValue({
        name: editing.name,
        code: editing.code,
        description: editing.description || '',
        data_type: editing.data_type,
        required: !!editing.required,
        parent_attributes: editing.parent_attributes || [],
        enum_values: editing.enum_values || [],
      });
    } else {
      form.setFieldsValue({
        name: '',
        code: '',
        description: '',
        data_type: 'string',
        required: false,
        parent_attributes: [],
        enum_values: [],
      });
    }
  }, [editing, form, open]);

  const handleOk = async () => {
    const values = await form.validateFields().catch(() => null);
    if (!values) return;
    const isEnum = values.data_type === 'enum';
    const payload: OntologyAttributeSavePayload = {
      name: values.name.trim(),
      description: (values.description || '').trim(),
      data_type: values.data_type,
      required: !!values.required,
      parent_attributes: values.parent_attributes || [],
      enum_values: isEnum ? values.enum_values || [] : [],
    };
    if (!editing) payload.code = values.code.trim();
    onSubmit(payload);
  };

  return (
    <Modal
      open={open}
      title={editing ? '编辑属性' : '新增属性'}
      onCancel={onCancel}
      onOk={handleOk}
      okText={editing ? '保存' : '创建'}
      cancelText="取消"
      confirmLoading={submitting}
      destroyOnHidden
      width={540}
    >
      <Form form={form} layout="vertical">
        <Form.Item
          label="属性名称"
          name="name"
          rules={[{ required: true, whitespace: true, message: '请输入属性名称' }]}
        >
          <Input maxLength={128} placeholder="如 额定功率" />
        </Form.Item>
        <Form.Item
          label="属性编码"
          name="code"
          extra={editing ? '编码创建后不可修改' : '创建后不可修改，对象内唯一'}
          rules={[
            { required: true, whitespace: true, message: '请输入属性编码' },
            {
              validator: (_, value: string) => {
                if (value && value.includes('.')) {
                  return Promise.reject(new Error('编码不能包含 "."'));
                }
                return Promise.resolve();
              },
            },
          ]}
        >
          <Input maxLength={128} disabled={!!editing} placeholder="如 rated_power" />
        </Form.Item>
        <Form.Item label="描述" name="description">
          <Input.TextArea rows={2} maxLength={500} placeholder="属性含义 / 取值说明" />
        </Form.Item>
        <Form.Item
          label="数据类型"
          name="data_type"
          rules={[{ required: true, message: '请选择数据类型' }]}
        >
          <Select
            options={[
              { value: 'string', label: '字符串' },
              { value: 'text', label: '文本' },
              { value: 'number', label: '数值' },
              { value: 'date', label: '日期' },
              { value: 'enum', label: '枚举' },
              { value: 'boolean', label: '布尔' },
            ]}
          />
        </Form.Item>
        {dataType === 'enum' ? (
          <Form.Item
            label="枚举值"
            name="enum_values"
            extra="输入后回车添加多个枚举值"
            rules={[{ required: true, message: '请至少添加一个枚举值' }]}
          >
            <Select mode="tags" tokenSeparators={[',', '，']} placeholder="如 operation / decision" />
          </Form.Item>
        ) : null}
        <Form.Item label="父属性（多选）" name="parent_attributes" extra="可跨对象选择；同类型或字符串/文本之间可继承">
          <Select
            mode="multiple"
            allowClear
            showSearch
            optionFilterProp="label"
            placeholder="选择父属性（选填）"
            options={parentOptions}
          />
        </Form.Item>
        <Form.Item label="是否必填" name="required" valuePropName="checked">
          <Switch />
        </Form.Item>
      </Form>
    </Modal>
  );
};

// ─── 主页面 ────────────────────────────────────────────────────


export default AttributeFormModal;
