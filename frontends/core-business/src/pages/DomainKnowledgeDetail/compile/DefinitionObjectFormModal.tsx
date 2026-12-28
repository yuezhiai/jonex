import React, { useEffect } from 'react';
import { Form, Input, Modal, Select } from 'antd';
import type { OntologyObjectDefinition, OntologyObjectSavePayload } from '@/api/ontologyDefinitions';

// ─── 对象新增 / 编辑弹窗 ───────────────────────────────────────

interface ObjectFormValues {
  name: string;
  code: string;
  description?: string;
  aliases?: string[];
  requirement?: string;
}

interface ObjectFormModalProps {
  open: boolean;
  editing: OntologyObjectDefinition | null;
  submitting: boolean;
  onCancel: () => void;
  onSubmit: (payload: OntologyObjectSavePayload) => void;
}

const ObjectFormModal: React.FC<ObjectFormModalProps> = ({
  open,
  editing,
  submitting,
  onCancel,
  onSubmit,
}) => {
  const [form] = Form.useForm<ObjectFormValues>();

  useEffect(() => {
    if (!open) return;
    if (editing) {
      form.setFieldsValue({
        name: editing.name,
        code: editing.code,
        description: editing.description || '',
        aliases: editing.aliases || [],
        requirement: editing.requirement || '',
      });
    } else {
      form.setFieldsValue({
        name: '',
        code: '',
        description: '',
        aliases: [],
        requirement: '',
      });
    }
  }, [editing, form, open]);

  const handleOk = async () => {
    const values = await form.validateFields().catch(() => null);
    if (!values) return;
    const payload: OntologyObjectSavePayload = {
      name: values.name.trim(),
      description: (values.description || '').trim(),
      aliases: (values.aliases || []).map((item) => item.trim()).filter(Boolean),
      requirement: (values.requirement || '').trim(),
    };
    if (!editing) {
      payload.code = values.code.trim();
    }
    onSubmit(payload);
  };

  return (
    <Modal
      open={open}
      title={editing ? '编辑对象' : '新增对象'}
      onCancel={onCancel}
      onOk={handleOk}
      okText={editing ? '保存' : '创建'}
      cancelText="取消"
      confirmLoading={submitting}
      destroyOnHidden
      width={560}
    >
      <Form form={form} layout="vertical">
        <Form.Item
          label="对象名称"
          name="name"
          rules={[{ required: true, whitespace: true, message: '请输入对象名称' }]}
        >
          <Input maxLength={128} placeholder="如 设备" />
        </Form.Item>
        <Form.Item
          label="英文标识（编码）"
          name="code"
          extra={editing ? '编码创建后不可修改' : '创建后不可修改，建议使用英文驼峰或下划线'}
          rules={[
            { required: true, whitespace: true, message: '请输入对象编码' },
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
          <Input maxLength={128} disabled={!!editing} placeholder="如 Equipment" />
        </Form.Item>
        <Form.Item label="描述" name="description">
          <Input.TextArea rows={2} maxLength={500} showCount placeholder="简要说明对象的业务含义" />
        </Form.Item>
        <Form.Item
          label="别名（选填）"
          name="aliases"
          extra="用于检索、规则与类型判断识别该对象的其他叫法；输入后回车添加多个"
        >
          <Select
            mode="tags"
            tokenSeparators={[',', '，']}
            placeholder="如 设备 / 装置 / Equipment"
          />
        </Form.Item>
        <Form.Item label="更多要求" name="requirement">
          <Input.TextArea rows={3} maxLength={1000} showCount placeholder="补充抽取要求或校验规则" />
        </Form.Item>
      </Form>
    </Modal>
  );
};


export default ObjectFormModal;
