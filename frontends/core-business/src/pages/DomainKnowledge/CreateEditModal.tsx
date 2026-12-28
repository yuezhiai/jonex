import React, { useEffect, useState } from 'react';
import { Form, Modal, Input, Radio, Select, Tag, Space, Alert, Switch } from 'antd';
import { PlusOutlined, EditOutlined, LockOutlined, ExclamationCircleOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import {
  listLogicDomainPackageVersions,
  listLogicDomainPackages,
  type LogicDomainPackage,
} from '@/api/logicEngine';
import type { DomainKnowledgeItem, KnowledgeBaseType } from '@/types/domainKnowledge';

interface CreateEditModalProps {
  open: boolean;
  editingKb: DomainKnowledgeItem | null;
  submitting: boolean;
  /** kb_type 仅在「创建」模式下回传；编辑模式不回传（类型创建后不可变） */
  onOk: (data: {
    name: string;
    description?: string;
    kb_type?: KnowledgeBaseType;
    /** 结构化开关：创建默认 false；编辑回填当前值。始终为布尔（后端按布尔落库） */
    structured_enabled: boolean;
    /**
     * 审查领域（仅 jonex_logic 创建时）：一个审核库只属于一个领域，创建时选定，
     * 之后不能改（换领域等于换库）。空 = 平台还没装领域包，创建后再去「规则审查」绑定。
     */
    domain_scope?: string;
    /** 方案版本 id：创建时一并绑定，空 = 绑该领域启用中的最新版本 */
    domain_package_id?: string;
    /** 解析完成后自动发布 verified 简单单表；默认 true，可关 */
    auto_publish_verified_tables?: boolean;
  }) => void;
  onCancel: () => void;
  /**
   * [jonex] 本部署**可创建**的类型（后端 env `KB_ENABLED_TYPES`，见
   * `GET /knowledge-base/kb-types`）。
   *
   * 只过滤**创建**时的选项；被禁类型的**存量库**照常可读可检索，不受影响。
   * 未就绪或拉取失败传 `undefined` = 不过滤（fail-open）：真正的闸门在后端
   * `create`（被禁类型会被拒并给出 `err.kb.kb_type_disabled`），所以这里
   * 拿不到配置时**不该**把用户挡在「一个类型都建不了」的死路上。
   */
  kbTypes?: KnowledgeBaseType[];
  /** 弹窗初始选中类型（后端给的首个可用类型）；缺省/不在可用集合内时回退到第一个选项 */
  defaultKbType?: KnowledgeBaseType;
}

/** 知识库类型选项（值与后端 VALID_KB_TYPES 一致） */
const KB_TYPE_OPTIONS: { value: KnowledgeBaseType; labelKey: string; descKey: string }[] = [
  {
    value: 'lightrag',
    labelKey: 'domainKnowledge.kbTypeLightrag',
    descKey: 'domainKnowledge.kbTypeLightragDesc',
  },
  {
    value: 'openkb',
    labelKey: 'domainKnowledge.kbTypeOpenkb',
    descKey: 'domainKnowledge.kbTypeOpenkbDesc',
  },
  {
    value: 'jonex_wiki',
    labelKey: 'domainKnowledge.kbTypeJonexWiki',
    descKey: 'domainKnowledge.kbTypeJonexWikiDesc',
  },
  {
    value: 'jonex_logic',
    labelKey: 'domainKnowledge.kbTypeJonexLogic',
    descKey: 'domainKnowledge.kbTypeJonexLogicDesc',
  },
];

const KB_TYPE_TAG_COLOR: Record<KnowledgeBaseType, string> = {
  lightrag: 'blue',
  openkb: 'purple',
  jonex_wiki: 'magenta',
  jonex_logic: 'cyan',
};

/**
 * 字段长度上限（2026-10-16）。
 *
 * 描述框的卡顿不是这段代码的问题：Chromium 在 macOS 系统字体（`-apple-system`，
 * 即平台主题字体栈）下给 `<textarea>` 排「数千字符且**不含换行**」的单行文本时，
 * 每次按键都要对整段重做软换行布局，成本随字数超线性增长 —— 实测 8k 字符
 * 94ms/键、20k 字符 570ms/键，同一段文本每 80 字换行则 20k 也只要 13ms/键，
 * 换成 monospace / Arial 同样回到 13ms。限长是唯一既治本又不改主题的手段：
 * 上限之内这个输入框根本到不了那个量级。
 */
const KB_NAME_MAX_LENGTH = 50;
const KB_DESCRIPTION_MAX_LENGTH = 200;

export default function CreateEditModal({ open, editingKb, submitting, onOk, onCancel, kbTypes, defaultKbType }: CreateEditModalProps) {
  const { t } = useTranslation();
  const [form] = Form.useForm();
  const structuredEnabled = Form.useWatch('structured_enabled', form);
  const isEdit = !!editingKb;
  // 审查领域候选：平台已安装的领域包（同一领域只列一次，取最新启用版本）
  const [domains, setDomains] = useState<{ scope: string; name: string }[]>([]);
  const [versions, setVersions] = useState<LogicDomainPackage[]>([]);
  const pickedType = Form.useWatch('kb_type', form) as KnowledgeBaseType | undefined;
  const pickedScope = Form.useWatch('domain_scope', form) as string | undefined;
  // [jonex] 新建 Jonex Wiki 库时不开放「结构化数据支持」开关（固定关闭）
  const isJonexWikiCreate = !isEdit && pickedType === 'jonex_wiki';
  // 规则审查知识库（jonex_logic）没有「结构化数据支持」这个概念：开关整体隐藏、固定关闭
  const hideStructured = isJonexWikiCreate || pickedType === 'jonex_logic';

  // [jonex] KB_ENABLED_TYPES 过滤：**只作用于创建时的单选组**。
  // 编辑态那个只读 Tag 仍从**未过滤**的 KB_TYPE_OPTIONS 查（见下面 editingOption）——
  // 否则被禁类型的老库会连自己的类型都显示不出来。
  const filteredOptions = kbTypes?.length
    ? KB_TYPE_OPTIONS.filter((o) => kbTypes.includes(o.value))
    : KB_TYPE_OPTIONS;
  // 后端只会回 VALID_KB_TYPES 里的值，理论上过滤结果不为空；真为空（前后端版本错配）
  // 就退回不过滤 —— 渲染一个**没有任何选项**的弹窗比多显示一个选项糟得多。
  const availableOptions = filteredOptions.length ? filteredOptions : KB_TYPE_OPTIONS;
  // 默认值必须跟着可用集合走：写死 'lightrag' 会在它被禁时给出一个「一提交就被拒」的初值
  const defaultType: KnowledgeBaseType =
    defaultKbType && availableOptions.some((o) => o.value === defaultKbType)
      ? defaultKbType
      : availableOptions[0].value;

  useEffect(() => {
    if (open) {
      form.setFieldsValue({
        name: editingKb?.name ?? '',
        description: editingKb?.description ?? '',
        // 编辑模式回填以便只读展示；创建模式用后端给的默认可用类型
        kb_type: editingKb?.kbType ?? defaultType,
        // 结构化开关：创建默认关；编辑回填当前值（缺省按关处理）
        structured_enabled: editingKb?.structuredEnabled ?? false,
        // 自动发布：缺省开（与后端列默认一致）
        auto_publish_verified_tables:
          editingKb?.autoPublishVerifiedTables ?? true,
      });
    }
  }, [open, editingKb, form, defaultType]);

  // 领域候选只在创建审核库时才需要：拉平台已安装的领域包，同一领域只留一条
  // 方案版本候选：领域选定后拉该领域的全部版本（含已被新版取代的，便于复算口径）
  useEffect(() => {
    if (!open || isEdit || !pickedScope) {
      setVersions([]);
      return;
    }
    let alive = true;
    void listLogicDomainPackageVersions(pickedScope)
      .then((list: LogicDomainPackage[]) => {
        if (!alive) return;
        setVersions(list);
        // 默认选启用中的那一版（平台已发布的当前版本）
        const preferred = list.find((item) => (item as { enabled?: boolean }).enabled !== false) ?? list[0];
        if (preferred) form.setFieldValue('domain_package_id', preferred.id);
      })
      .catch(() => {
        if (alive) setVersions([]);
      });
    return () => {
      alive = false;
    };
  }, [open, isEdit, pickedScope, form]);

  useEffect(() => {
    if (!open || isEdit) return;
    let alive = true;
    void listLogicDomainPackages()
      .then((list: LogicDomainPackage[]) => {
        if (!alive) return;
        const byScope = new Map<string, string>();
        for (const item of list) {
          if (!byScope.has(item.scope)) byScope.set(item.scope, item.name || item.scope);
        }
        setDomains(
          Array.from(byScope.entries())
            .map(([scope, name]) => ({ scope, name }))
            .sort((a, b) => a.scope.localeCompare(b.scope)),
        );
      })
      .catch(() => {
        if (alive) setDomains([]);
      });
    return () => {
      alive = false;
    };
  }, [open, isEdit]);

  // 开关不可见的类型（Jonex Wiki 新建 / 规则审查）：若从其他类型切过来残留了 true 也强制落回 false
  useEffect(() => {
    if (open && hideStructured) {
      form.setFieldsValue({ structured_enabled: false });
    }
  }, [open, hideStructured, form]);

  const handleOk = async () => {
    try {
      const values = await form.validateFields();
      // [jonex] 编辑模式不回传 kb_type：类型创建后不可变，后端 update() 收到该字段会直接报错
      const structuredEnabledSubmit = hideStructured
        ? false
        : values.structured_enabled === true;
      onOk({
        name: values.name,
        description: values.description,
        structured_enabled: structuredEnabledSubmit,
        auto_publish_verified_tables:
          values.auto_publish_verified_tables !== false,
        ...(isEdit ? {} : { kb_type: values.kb_type as KnowledgeBaseType }),
        ...(isEdit || values.kb_type !== 'jonex_logic'
          ? {}
          : {
            domain_scope: (values.domain_scope as string) || undefined,
            domain_package_id: (values.domain_package_id as string) || undefined,
          }),
      });
    } catch {
      /* 校验失败，由 Form 提示 */
    }
  };

  const editingKbType: KnowledgeBaseType = editingKb?.kbType ?? 'lightrag';
  // ⚠ 故意查**未过滤**的 KB_TYPE_OPTIONS：老库的类型可能已在本部署被禁，
  // 但它自己得显示得出来（本弹窗在编辑态不提供改类型的入口，只做只读展示）。
  const editingOption = KB_TYPE_OPTIONS.find((o) => o.value === editingKbType) ?? KB_TYPE_OPTIONS[0];

  return (
    <Modal
      open={open}
      onCancel={onCancel}
      onOk={handleOk}
      confirmLoading={submitting}
      okText={isEdit ? t('common.save') : t('common.create')}
      cancelText={t('common.cancel')}
      width={560}
      destroyOnClose
      title={
        <span>
          {isEdit ? (
            <EditOutlined style={{ color: 'var(--yx-accent)', marginRight: 8 }} />
          ) : (
            <PlusOutlined style={{ color: 'var(--yx-accent)', marginRight: 8 }} />
          )}
          {isEdit ? t('domainKnowledge.editKnowledgeBase') : t('domainKnowledge.createKnowledgeBase')}
        </span>
      }
    >
      <Form form={form} layout="vertical" style={{ marginTop: 8 }}>
        <Form.Item
          name="name"
          label={t('domainKnowledge.knowledgeBaseName')}
          rules={[{ required: true, message: t('domainKnowledge.knowledgeBaseNameRequired') }]}
        >
          <Input
            placeholder={t('domainKnowledge.namePlaceholder')}
            maxLength={KB_NAME_MAX_LENGTH}
            showCount
          />
        </Form.Item>

        {/* [jonex] 知识库类型：创建时可选，创建后不可变 → 编辑模式只读展示 */}
        <Form.Item
          name="kb_type"
          label={t('domainKnowledge.kbType')}
          extra={
            isEdit
              ? undefined
              : (
                  <span
                    style={{
                      color: '#ff4d4f',
                      fontSize: 12,
                      display: 'inline-flex',
                      alignItems: 'center',
                      gap: 4,
                    }}
                  >
                    <ExclamationCircleOutlined />
                    {t('domainKnowledge.kbTypeCreateOnlyHint')}
                  </span>
                )
          }
        >
          {isEdit ? (
            <Space size={8} style={{ paddingTop: 2 }}>
              <Tag color={KB_TYPE_TAG_COLOR[editingKbType]} style={{ marginInlineEnd: 0 }}>
                {t(editingOption.labelKey)}
              </Tag>
              <span style={{ color: 'var(--yx-text-muted)', fontSize: 12 }}>
                <LockOutlined style={{ marginRight: 4 }} />
                {t('domainKnowledge.kbTypeImmutable')}
              </span>
            </Space>
          ) : (
            <Radio.Group style={{ width: '100%' }}>
              <Space direction="vertical" size={8} style={{ width: '100%' }}>
                {availableOptions.map((opt) => (
                  <Radio
                    key={opt.value}
                    value={opt.value}
                    style={{
                      display: 'flex',
                      alignItems: 'flex-start',
                      width: '100%',
                      padding: '10px 12px',
                      border: '1px solid var(--yx-border)',
                      borderRadius: 8,
                      marginInlineEnd: 0,
                    }}
                  >
                    <div style={{ marginLeft: 2 }}>
                      <div style={{ fontWeight: 500, color: 'var(--yx-brand-dark)' }}>{t(opt.labelKey)}</div>
                      <div style={{ color: 'var(--yx-text-secondary)', fontSize: 12, marginTop: 2, whiteSpace: 'normal' }}>
                        {t(opt.descKey)}
                      </div>
                    </div>
                  </Radio>
                ))}
              </Space>
            </Radio.Group>
          )}
        </Form.Item>

        <Form.Item name="description" label={t('domainKnowledge.description')}>
          <Input.TextArea
            rows={3}
            placeholder={t('domainKnowledge.descPlaceholder')}
            maxLength={KB_DESCRIPTION_MAX_LENGTH}
            showCount
          />
        </Form.Item>

        {/* 审核库：领域在**创建时**选定。一个审核库只属于一个领域，之后不能改
            （改领域等于换库），所以不放到创建完再去设置页点。 */}
        {!isEdit && pickedType === 'jonex_logic' ? (
          <Form.Item
            name="domain_scope"
            label={t('domainKnowledge.reviewDomain')}
            rules={[
              {
                required: domains.length > 0,
                message: t('domainKnowledge.reviewDomainRequired'),
              },
            ]}
            extra={
              domains.length
                ? t('domainKnowledge.reviewDomainHint')
                : t('domainKnowledge.reviewDomainEmpty')
            }
          >
            <Select
              placeholder={t('domainKnowledge.reviewDomainPlaceholder')}
              options={domains.map((item) => ({
                value: item.scope,
                label: item.name && item.name !== item.scope ? `${item.name}（${item.scope}）` : item.scope,
              }))}
              showSearch
              optionFilterProp="label"
              notFoundContent={t('domainKnowledge.reviewDomainEmpty')}
            />
          </Form.Item>
        ) : null}

        {/* 方案版本：领域选定后必须跟着定版本，否则建库时绑哪个版本全靠猜。
            默认选启用中的那一版；历史版本也列出来，便于按旧口径复算。 */}
        {!isEdit && pickedType === 'jonex_logic' && pickedScope ? (
          <Form.Item
            name="domain_package_id"
            label={t('domainKnowledge.reviewProfileVersion')}
            extra={t('domainKnowledge.reviewProfileVersionHint')}
          >
            <Select
              placeholder={t('domainKnowledge.reviewProfileVersionPlaceholder')}
              options={versions.map((item) => ({
                value: item.id,
                label: `v${item.packageVersion}${(item as { enabled?: boolean }).enabled === false ? '（已停用）' : ''}`,
              }))}
              notFoundContent={t('domainKnowledge.reviewDomainEmpty')}
            />
          </Form.Item>
        ) : null}

        {/* [jonex] 结构化开关：关闭时详情页隐藏 Schema/血缘/ETL/治理等页签；
            「数据源」页签不受它控制（接数据是基础能力），恒定展示。
            新建 Jonex Wiki 库时不显示该开关（固定关闭）。 */}
        {!hideStructured && (
          <Form.Item
            name="structured_enabled"
            label={t('domainKnowledge.structuredSupport')}
            valuePropName="checked"
            extra={t('domainKnowledge.structuredSupportDesc')}
          >
            <Switch />
          </Form.Item>
        )}

        {!hideStructured && structuredEnabled === true && (
          <Form.Item
            name="auto_publish_verified_tables"
            label={t('domainKnowledge.autoPublishVerifiedTables')}
            valuePropName="checked"
            extra={t('domainKnowledge.autoPublishVerifiedTablesDesc')}
          >
            <Switch />
          </Form.Item>
        )}

        {/* [jonex] 新建 KB 默认配置说明（仅创建模式） */}
        {!isEdit && (
          <Alert
            type="info"
            showIcon
            message={t('domainKnowledge.kbDefaultConfigHint')}
            style={{ marginBottom: 8 }}
          />
        )}
      </Form>
    </Modal>
  );
}
