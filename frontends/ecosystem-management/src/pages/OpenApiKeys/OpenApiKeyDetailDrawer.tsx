import React, { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Descriptions, Drawer, Space, Tag, Typography } from 'antd';
import { KeyOutlined } from '@ant-design/icons';
import type { ApiAccessInfo, McpServiceItem } from '@/api/mcpServices';
import { getMcpServiceDetail, listMcpServices } from '@/api/mcpServices';
import { listKnowledgeBases, listSpaces, type KnowledgeBaseBrief } from '@/api/spaces';
import type { OpenApiKeyItem, OpenApiKeyStatus, OpenApiReviewStatus } from '@/api/openApiKeys';
import './index.css';

interface OpenApiKeyDetailDrawerProps {
  open: boolean;
  record: OpenApiKeyItem | null;
  onClose: () => void;
}

const STATUS_META: Record<OpenApiKeyStatus, { color: string; label: string }> = {
  active: { color: 'success', label: 'statusActive' },
  disabled: { color: 'default', label: 'statusDisabled' },
  expired: { color: 'warning', label: 'statusExpired' },
  revoked: { color: 'error', label: 'statusRevoked' },
};

const REVIEW_META: Record<OpenApiReviewStatus, { color: string; label: string }> = {
  normal: { color: 'default', label: 'reviewNormal' },
  needs_review: { color: 'warning', label: 'reviewNeeds' },
};

/** 请求方式配色：不同方法一眼可辨，未登记的方法走默认灰 */
const METHOD_COLOR: Record<string, string> = {
  GET: 'green',
  POST: 'blue',
  PUT: 'orange',
  PATCH: 'gold',
  DELETE: 'red',
};

/**
 * 把后端下发的接口路径拼成可直接调用的完整地址。
 * 开放 API 与前端同源（同一 Nginx 域名下的 /open/v1），后端只给 path，
 * 这里用当前页面 origin 补全；后端若已下发绝对地址则原样返回。
 */
function toAbsoluteEndpoint(endpoint: string): string {
  if (/^https?:\/\//i.test(endpoint)) return endpoint;
  if (typeof window === 'undefined' || !window.location?.origin) return endpoint;
  return `${window.location.origin}${endpoint.startsWith('/') ? '' : '/'}${endpoint}`;
}

/** API Key 详情：基本信息 + 服务/知识库授权 + 接口地址（只读） */
export default function OpenApiKeyDetailDrawer({
  open,
  record,
  onClose,
}: OpenApiKeyDetailDrawerProps) {
  const { t } = useTranslation();
  const [services, setServices] = useState<McpServiceItem[]>([]);
  const [knowledgeBases, setKnowledgeBases] = useState<KnowledgeBaseBrief[]>([]);
  const [spaceName, setSpaceName] = useState<string>('');
  /** 每个已授权服务各自的 API 接入信息；undefined=加载中，null=该服务无 API 接入 */
  const [serviceApiMap, setServiceApiMap] = useState<
    Record<string, ApiAccessInfo | null>
  >({});

  useEffect(() => {
    if (!open || !record) return;
    let cancelled = false;
    const spaceId = record.space_id ?? undefined;
    Promise.all([
      listMcpServices({ space_id: spaceId }),
      listKnowledgeBases(spaceId),
      listSpaces().catch(() => []),
    ])
      .then(([serviceResponse, kbs, spaces]) => {
        if (cancelled) return;
        setServices(serviceResponse.items || []);
        setKnowledgeBases(kbs);
        setSpaceName(spaces.find((space) => space.id === record.space_id)?.name ?? record.space_id ?? '');
      })
      .catch(() => {
        if (cancelled) return;
        setServices([]);
        setKnowledgeBases([]);
      });
    // 每个服务有各自的接口地址（路径里的 service_id 不同），逐个取详情补全，
    // 不再只取第一个 —— 否则多服务 Key 会显示成只对一个服务生效。
    const serviceIds = record.service_permissions.map((item) => item.service_id);
    setServiceApiMap({});
    if (serviceIds.length > 0) {
      Promise.all(
        serviceIds.map((serviceId) =>
          getMcpServiceDetail(serviceId)
            .then((detail) => [serviceId, detail.access?.api ?? null] as const)
            .catch(() => [serviceId, null] as const),
        ),
      ).then((entries) => {
        if (!cancelled) setServiceApiMap(Object.fromEntries(entries));
      });
    }
    return () => {
      cancelled = true;
    };
  }, [open, record]);

  const serviceNameMap = useMemo(
    () => new Map(services.map((service) => [service.id, service.name])),
    [services],
  );
  const kbNameMap = useMemo(
    () => new Map(knowledgeBases.map((kb) => [kb.id, kb.name])),
    [knowledgeBases],
  );

  if (!record) return null;
  const statusMeta = STATUS_META[record.status];
  const reviewMeta = REVIEW_META[record.review_status] ?? REVIEW_META.normal;

  return (
    <Drawer
      className="open-api-key-detail"
      title={
        <div className="open-api-key-drawer-title">
          <KeyOutlined />
          <span>{t('openApiKeys.detailTitle')}</span>
        </div>
      }
      placement="right"
      size={600}
      open={open}
      onClose={onClose}
      footer={
        <div className="open-api-key-drawer-footer">
          <Typography.Link onClick={onClose}>{t('common.close')}</Typography.Link>
        </div>
      }
    >
      <div className="open-api-key-detail-head">
        <div className="open-api-key-detail-name">{record.name || t('openApiKeys.unnamed')}</div>
        <Space size={8} wrap>
          <Tag color={statusMeta.color}>{t(`openApiKeys.${statusMeta.label}`)}</Tag>
          <Tag color={reviewMeta.color}>{t(`openApiKeys.${reviewMeta.label}`)}</Tag>
          <Typography.Text code copyable={{ text: record.key_prefix }}>
            {record.key_prefix}••••••••
          </Typography.Text>
        </Space>
      </div>

      <section className="open-api-key-detail-section">
        <div className="open-api-key-detail-section-title">{t('openApiKeys.basicSection')}</div>
        <Descriptions column={2} size="small" colon={false} layout="vertical">
          <Descriptions.Item label={t('openApiKeys.spaceLabel')}>{spaceName || '-'}</Descriptions.Item>
          <Descriptions.Item label={t('openApiKeys.expiryLabel')}>
            {record.expires_at ? record.expires_at.slice(0, 10) : t('openApiKeys.expiryForever')}
          </Descriptions.Item>
          <Descriptions.Item label={t('openApiKeys.colCreatedAt')}>
            {record.created_at ? record.created_at.slice(0, 10) : '-'}
          </Descriptions.Item>
          <Descriptions.Item label={t('openApiKeys.createdBy')}>
            {record.created_by || '-'}
          </Descriptions.Item>
          <Descriptions.Item label={t('openApiKeys.noteLabel')} span={2}>
            {record.note || '-'}
          </Descriptions.Item>
        </Descriptions>
      </section>

      <section className="open-api-key-detail-section">
        <div className="open-api-key-detail-section-title">{t('openApiKeys.detailServices')}</div>
        {record.service_permissions.length === 0 ? (
          <Typography.Text type="secondary">-</Typography.Text>
        ) : (
          <div className="open-api-key-detail-service-list">
            {record.service_permissions.map((item) => {
              const api = serviceApiMap[item.service_id];
              const loading = api === undefined;
              return (
                <div className="open-api-key-detail-service-card" key={item.service_id}>
                  <div className="open-api-key-detail-service-head">
                    <span className="open-api-key-detail-service-name">
                      {serviceNameMap.get(item.service_id) ?? item.service_id}
                    </span>
                    <Tag color={item.permission_level === 'call' ? 'blue' : 'default'}>
                      {item.permission_level === 'call'
                        ? t('openApiKeys.grant.permissionCall')
                        : t('openApiKeys.grant.permissionView')}
                    </Tag>
                  </div>
                  {api ? (
                    <>
                      <div className="open-api-key-detail-service-endpoint">
                        <Tag color={METHOD_COLOR[api.method.toUpperCase()] ?? 'default'}>
                          {api.method}
                        </Tag>
                        <Typography.Text
                          code
                          copyable={{ text: toAbsoluteEndpoint(api.endpoint) }}
                        >
                          {toAbsoluteEndpoint(api.endpoint)}
                        </Typography.Text>
                      </div>
                      {api.auth_header ? (
                        <div className="open-api-key-detail-service-auth">
                          <Typography.Text type="secondary">
                            {t('openApiKeys.apiAuthHeader')}
                          </Typography.Text>
                          <Typography.Text code copyable={{ text: api.auth_header }}>
                            {api.auth_header}
                          </Typography.Text>
                        </div>
                      ) : null}
                    </>
                  ) : (
                    <Typography.Text type="secondary" className="open-api-key-detail-service-empty">
                      {loading ? t('common.loading') : t('openApiKeys.apiNoInfo')}
                    </Typography.Text>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </section>

      <section className="open-api-key-detail-section">
        <div className="open-api-key-detail-section-title">{t('openApiKeys.detailKbs')}</div>
        <div className="open-api-key-detail-list">
          {record.kb_grants.length === 0 ? (
            <Typography.Text type="secondary">-</Typography.Text>
          ) : (
            record.kb_grants.map((item) => (
              <div
                className="open-api-key-detail-row"
                key={`${item.service_id}-${item.knowledge_base_id}`}
              >
                <span>
                  {kbNameMap.get(item.knowledge_base_id) ?? item.knowledge_base_id}
                  <Typography.Text type="secondary" style={{ marginInlineStart: 8, fontSize: 12 }}>
                    {serviceNameMap.get(item.service_id) ?? item.service_id}
                  </Typography.Text>
                </span>
                <Tag color={item.can_write === 1 ? 'geekblue' : 'default'}>
                  {item.can_write === 1 ? t('openApiKeys.grant.writable') : t('openApiKeys.grant.readonly')}
                </Tag>
              </div>
            ))
          )}
        </div>
      </section>
    </Drawer>
  );
}
