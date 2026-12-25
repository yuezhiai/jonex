import React, { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Collapse, Divider, Result, Spin, Table, Tag, Typography } from 'antd';
import type { CollapseProps, TableColumnsType } from 'antd';
import { PageContent, PageHeader } from '@jonex/shared-lib';
import { onSpaceChanged, readPersistedSpaceId } from '@jonex/shell-sdk';
import {
  getOpenApiDocs,
  type OpenApiDocEndpoint,
  type OpenApiDocSchema,
  type OpenApiDocsResponse,
} from '@/api/openApiDocs';
import useOpenApiCatalog from '../useOpenApiCatalog';
import useOpenApiPermissionCatalog from '../useOpenApiPermissionCatalog';
import { buildPermissionNameMap } from '../permissionUtils';
import { joinEndpoint } from '../endpointUtils';
import './apiDocs.css';

const LIST_PATH = '/open-api-keys';

interface SchemaRow {
  key: string;
  name: string;
  type: string;
  required: boolean;
  desc: string;
}

interface ParamRow {
  key: string;
  in: string;
  name: string;
  type: string;
  required: boolean;
  desc: string;
  example: string;
}

function plainText(text?: string | null): string {
  return (text ?? '').replace(/`+/g, '');
}

function schemaType(schema?: OpenApiDocSchema | null): string {
  if (!schema) return 'any';
  let base: string;
  if (Array.isArray(schema.type)) base = schema.type.join(' | ');
  else if (schema.type === 'array') base = `array<${schemaType(schema.items)}>`;
  else base = schema.type ?? (schema.properties ? 'object' : 'any');
  if (schema.nullable) base += ' | null';
  return base;
}

function flattenSchema(
  schema: OpenApiDocSchema | null | undefined,
  prefix = '',
  parentRequired: string[] = [],
  depth = 0,
  rows: SchemaRow[] = [],
): SchemaRow[] {
  if (!schema || depth > 8) return rows;
  if (schema.type === 'array' && schema.items) {
    return flattenSchema(schema.items, `${prefix}[]`, schema.items.required ?? [], depth + 1, rows);
  }
  const properties = schema.properties;
  if (!properties) return rows;
  Object.entries(properties).forEach(([name, child]) => {
    const path = prefix ? `${prefix}.${name}` : name;
    rows.push({
      key: path,
      name: path,
      type: schemaType(child),
      required: parentRequired.includes(name),
      desc: plainText(child.description),
    });
    if (child.type === 'array' && child.items) {
      flattenSchema(child.items, `${path}[]`, child.items.required ?? [], depth + 1, rows);
    } else if (child.properties) {
      flattenSchema(child, path, child.required ?? [], depth + 1, rows);
    }
  });
  return rows;
}

function formatExample(value: unknown): string {
  if (value === undefined || value === null) return '';
  if (typeof value === 'string') return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

/** 开放 API 接入文档：端点、参数、响应、错误码均由文档接口实时下发 */
export default function OpenApiApiDocs() {
  const { t, i18n } = useTranslation();
  const locale = i18n.resolvedLanguage || i18n.language;
  const permissionCatalog = useOpenApiPermissionCatalog(true, locale);
  const permissionNameMap = useMemo(
    () => buildPermissionNameMap(permissionCatalog.categories),
    [permissionCatalog.categories],
  );
  const [spaceId, setSpaceId] = useState<string | null>(() => readPersistedSpaceId());
  useEffect(() => onSpaceChanged((next) => setSpaceId(next ?? null)), []);
  const catalog = useOpenApiCatalog(spaceId, locale);
  const serviceEndpoints = catalog.services.filter(
    (service) => (service.access?.endpoints?.length ?? 0) > 0,
  );

  const [docs, setDocs] = useState<OpenApiDocsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [errorStatus, setErrorStatus] = useState<number | null>(null);
  const [reloadToken, setReloadToken] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    setErrorStatus(null);
    getOpenApiDocs()
      .then((data) => {
        if (cancelled) return;
        setDocs(data);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setDocs(null);
        setError(err instanceof Error ? err.message : t('openApiKeys.loadFailed'));
        setErrorStatus((err as { status?: number } | null)?.status ?? null);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [reloadToken, locale]);

  const groups = useMemo(() => {
    const map = new Map<string, { group: string; name: string; endpoints: OpenApiDocEndpoint[] }>();
    (docs?.endpoints ?? []).forEach((endpoint) => {
      if (!map.has(endpoint.group)) {
        map.set(endpoint.group, {
          group: endpoint.group,
          name: endpoint.group_name || endpoint.group,
          endpoints: [],
        });
      }
      map.get(endpoint.group)?.endpoints.push(endpoint);
    });
    return Array.from(map.values());
  }, [docs]);

  const schemaColumns: TableColumnsType<SchemaRow> = [
    {
      title: t('openApiKeys.apiDocs.columns.field'),
      dataIndex: 'name',
      width: 220,
      render: (value: string) => <code>{value}</code>,
    },
    {
      title: t('openApiKeys.apiDocs.columns.type'),
      dataIndex: 'type',
      width: 160,
      render: (value: string) => <code>{value}</code>,
    },
    {
      title: t('openApiKeys.apiDocs.columns.required'),
      dataIndex: 'required',
      width: 80,
      render: (value: boolean) =>
        value ? t('openApiKeys.apiDocs.columns.yes') : t('openApiKeys.apiDocs.columns.no'),
    },
    {
      title: t('openApiKeys.apiDocs.columns.desc'),
      dataIndex: 'desc',
    },
  ];

  const paramColumns: TableColumnsType<ParamRow> = [
    {
      title: t('openApiKeys.apiDocs.columns.in'),
      dataIndex: 'in',
      width: 84,
      render: (value: string) => t(`openApiKeys.apiDocs.positions.${value}`),
    },
    {
      title: t('openApiKeys.apiDocs.columns.name'),
      dataIndex: 'name',
      width: 170,
      render: (value: string) => <code>{value}</code>,
    },
    {
      title: t('openApiKeys.apiDocs.columns.type'),
      dataIndex: 'type',
      width: 110,
      render: (value: string) => <code>{value}</code>,
    },
    {
      title: t('openApiKeys.apiDocs.columns.required'),
      dataIndex: 'required',
      width: 70,
      render: (value: boolean) =>
        value ? t('openApiKeys.apiDocs.columns.yes') : t('openApiKeys.apiDocs.columns.no'),
    },
    {
      title: t('openApiKeys.apiDocs.columns.desc'),
      dataIndex: 'desc',
    },
    {
      title: t('openApiKeys.apiDocs.columns.example'),
      dataIndex: 'example',
      width: 160,
      render: (value: string) => (value ? <code>{value}</code> : '-'),
    },
  ];

  const errorColumns: TableColumnsType<OpenApiDocErrorCodeRow> = [
    {
      title: t('openApiKeys.apiDocs.columns.status'),
      dataIndex: 'status',
      width: 90,
      render: (value: number) => <Tag>{value}</Tag>,
    },
    {
      title: t('openApiKeys.apiDocs.columns.code'),
      dataIndex: 'code',
      width: 200,
      render: (value: string) => <code>{value}</code>,
    },
    {
      title: t('openApiKeys.apiDocs.columns.category'),
      dataIndex: 'category',
      width: 160,
    },
    {
      title: t('openApiKeys.apiDocs.columns.retryable'),
      dataIndex: 'retryable',
      width: 90,
      render: (value: boolean) =>
        value ? t('openApiKeys.apiDocs.columns.yes') : t('openApiKeys.apiDocs.columns.no'),
    },
    {
      title: t('openApiKeys.apiDocs.columns.desc'),
      dataIndex: 'desc',
    },
  ];

  const renderSchema = (schema?: OpenApiDocSchema | null) => {
    if (!schema) return null;
    const rows = flattenSchema(schema, '', schema.required ?? []);
    if (rows.length === 0) {
      return <pre className="open-api-docs-code">{formatExample(schema)}</pre>;
    }
    return (
      <Table
        size="small"
        pagination={false}
        columns={schemaColumns}
        dataSource={rows}
        rowKey="key"
      />
    );
  };

  const renderEndpoint = (endpoint: OpenApiDocEndpoint) => {
    const auth = endpoint.resource_authorization;
    const checks = auth?.checks ?? [];
    const paramRows: ParamRow[] = (endpoint.parameters ?? []).map((param) => ({
      key: `${param.in}-${param.name}`,
      in: param.in,
      name: param.name,
      type: param.type,
      required: param.required,
      desc: plainText(param.description),
      example: formatExample(param.example),
    }));
    const requestExample = formatExample(endpoint.examples?.request);
    const responseExample = formatExample(endpoint.examples?.response);

    return (
      <div className="open-api-docs-endpoint">
        <div className="open-api-docs-requirement">
          <span className="open-api-docs-requirement-label">
            {t('openApiKeys.apiDocs.permissionLabel')}
          </span>
          <Tag color="processing">
            {endpoint.permission_code
              ? permissionNameMap.get(endpoint.permission_code) ?? endpoint.permission_code
              : '-'}
          </Tag>
          {Object.entries(endpoint.operation_permission_codes ?? {}).map(([operation, code]) => (
            <Tag key={`${operation}:${code}`} color="blue">
              {t('openApiKeys.apiDocs.operationPermissionTag', {
                operation,
                permission: permissionNameMap.get(code) ?? code,
              })}
            </Tag>
          ))}
          {auth?.summary && (
            <span className="open-api-docs-requirement-text">
              {t('openApiKeys.apiDocs.requirementLabel')}：{plainText(auth.summary)}
            </span>
          )}
        </div>
        {checks.length > 0 && (
          <ul className="open-api-docs-checks">
            {checks.map((check) => (
              <li key={check}>{plainText(check)}</li>
            ))}
          </ul>
        )}

        {endpoint.description && (
          <Typography.Paragraph type="secondary" className="open-api-docs-description">
            {plainText(endpoint.description)}
          </Typography.Paragraph>
        )}

        {paramRows.length > 0 && (
          <>
            <Typography.Title level={5} className="open-api-docs-subtitle">
              {t('openApiKeys.apiDocs.paramsTitle')}
            </Typography.Title>
            <Table
              size="small"
              pagination={false}
              columns={paramColumns}
              dataSource={paramRows}
              rowKey="key"
            />
          </>
        )}

        {endpoint.request_body && (
          <>
            <Typography.Title level={5} className="open-api-docs-subtitle">
              {t('openApiKeys.apiDocs.requestBodyTitle')}
              {(endpoint.request_body.content_types ?? []).map((type) => (
                <Tag key={type} className="open-api-docs-type-tag">
                  {type}
                </Tag>
              ))}
            </Typography.Title>
            {endpoint.request_body.modes &&
            Object.keys(endpoint.request_body.modes).length > 0 ? (
              Object.entries(endpoint.request_body.modes).map(([mode, modeDef]) => (
                <div className="open-api-docs-request-mode" key={mode}>
                  <div className="open-api-docs-request-mode-head">
                    <Tag className="open-api-docs-type-tag">{mode}</Tag>
                  </div>
                  {renderSchema(modeDef.schema)}
                  {modeDef.example !== undefined && modeDef.example !== null && (
                    <>
                      <Typography.Text type="secondary">
                        {t('openApiKeys.apiDocs.modeExampleLabel')}
                      </Typography.Text>
                      <pre className="open-api-docs-code">{formatExample(modeDef.example)}</pre>
                    </>
                  )}
                </div>
              ))
            ) : (
              <>
                {renderSchema(endpoint.request_body.schema)}
                {endpoint.request_body.example !== undefined &&
                  endpoint.request_body.example !== null && (
                    <pre className="open-api-docs-code">
                      {formatExample(endpoint.request_body.example)}
                    </pre>
                  )}
              </>
            )}
          </>
        )}

        {(endpoint.responses ?? []).length > 0 && (
          <>
            <Typography.Title level={5} className="open-api-docs-subtitle">
              {t('openApiKeys.apiDocs.responseFieldsTitle')}
            </Typography.Title>
            {(endpoint.responses ?? []).map((response) => {
              const isSuccess = /^2/.test(String(response.status));
              const isClientOrServerError = /^[45]/.test(String(response.status));
              return (
                <div className="open-api-docs-response" key={response.status}>
                  <div className="open-api-docs-response-head">
                    <Tag color={isSuccess ? 'success' : isClientOrServerError ? 'error' : 'warning'}>
                      {t('openApiKeys.apiDocs.statusCode', { status: response.status })}
                    </Tag>
                    {response.description && (
                      <span className="open-api-docs-response-desc">
                        {plainText(response.description)}
                      </span>
                    )}
                  </div>
                  {renderSchema(response.schema)}
                </div>
              );
            })}
          </>
        )}

        {requestExample && (
          <>
            <Typography.Title level={5} className="open-api-docs-subtitle">
              {t('openApiKeys.apiDocs.requestExampleTitle')}
            </Typography.Title>
            <pre className="open-api-docs-code">{requestExample}</pre>
          </>
        )}

        {responseExample && (
          <>
            <Typography.Title level={5} className="open-api-docs-subtitle">
              {t('openApiKeys.apiDocs.responseExampleTitle')}
            </Typography.Title>
            <pre className="open-api-docs-code">{responseExample}</pre>
          </>
        )}

        {(endpoint.notes ?? []).length > 0 && (
          <div className="open-api-docs-notes">
            <strong>{t('openApiKeys.apiDocs.noteLabel')}：</strong>
            <ul className="open-api-docs-checks">
              {(endpoint.notes ?? []).map((note) => (
                <li key={note}>{plainText(note)}</li>
              ))}
            </ul>
          </div>
        )}
      </div>
    );
  };

  const collapseItems = (group: { name: string; endpoints: OpenApiDocEndpoint[] }): CollapseProps['items'] =>
    group.endpoints.map((endpoint) => ({
      key: endpoint.action,
      label: (
        <div className="open-api-docs-item-head">
          <Tag className="open-api-docs-method">{endpoint.method}</Tag>
          <span className="open-api-docs-item-name">{endpoint.title || endpoint.action}</span>
          <code className="open-api-docs-path">{endpoint.full_path || endpoint.path}</code>
        </div>
      ),
      children: renderEndpoint(endpoint),
    }));

  const errorRows: OpenApiDocErrorCodeRow[] = (docs?.error_codes ?? []).map((item) => ({
    key: item.code,
    code: item.code,
    status: item.http_status,
    category: item.category,
    retryable: item.retryable,
    desc: plainText(item.description || item.message),
  }));

  const auth = docs?.auth;
  const responseFormat = docs?.response_format;
  const errorExample = responseFormat?.error_envelope?.example;

  const showDocsMeta = !loading && !error && !!docs;

  return (
    <>
      <div className="open-api-docs-sticky">
        <PageHeader
          title={t('openApiKeys.apiDocs.title')}
          backTo={LIST_PATH}
          style={{ marginBottom: 0 }}
        />
        {showDocsMeta && (
          <Alert
            type="info"
            showIcon
            title={t('openApiKeys.apiDocs.notice')}
            description={t('openApiKeys.apiDocs.meta', {
              version: docs.version,
              updated_at: docs.updated_at,
              base_url: docs.base_url || t('openApiKeys.apiDocs.noBaseUrl'),
            })}
          />
        )}
      </div>
      <PageContent height="content">
        <div className="open-api-docs">
          {loading ? (
            <div style={{ padding: 48, textAlign: 'center' }}>
              <Spin />
            </div>
          ) : error || !docs ? (
            errorStatus === 403 ? (
              <Result
                status="403"
                title={t('openApiKeys.apiDocs.forbidden')}
                extra={
                  <Button onClick={() => setReloadToken((token) => token + 1)}>
                    {t('common.retry')}
                  </Button>
                }
              />
            ) : (
              <Alert
                type="error"
                showIcon
                title={t('openApiKeys.loadFailed')}
                description={error}
                action={
                  <Button size="small" onClick={() => setReloadToken((token) => token + 1)}>
                    {t('common.retry')}
                  </Button>
                }
              />
            )
          ) : (
            <>
              <section className="open-api-docs-section">
                <Typography.Title level={5} className="open-api-docs-section-title">
                  {t('openApiKeys.apiDocs.authTitle')}
                </Typography.Title>
                <pre className="open-api-docs-code">
                  {auth?.header_template || auth?.header_name || '-'}
                </pre>
                {auth?.description && (
                  <Typography.Paragraph type="secondary" className="open-api-docs-description">
                    {plainText(auth.description)}
                  </Typography.Paragraph>
                )}
                <ul className="open-api-docs-checks">
                  {auth?.key_format && <li>{t('openApiKeys.apiDocs.keyFormatLabel')}：{plainText(auth.key_format)}</li>}
                  {auth?.key_source && <li>{t('openApiKeys.apiDocs.keySourceLabel')}：{plainText(auth.key_source)}</li>}
                  {(auth?.required_headers ?? []).length > 0 && (
                    <li>
                      {t('openApiKeys.apiDocs.requiredHeadersLabel')}：
                      {(auth?.required_headers ?? []).map((name) => (
                        <code key={name}>{name}</code>
                      ))}
                    </li>
                  )}
                  {(auth?.optional_headers ?? []).length > 0 && (
                    <li>
                      {t('openApiKeys.apiDocs.optionalHeadersLabel')}：
                      {(auth?.optional_headers ?? []).map((name) => (
                        <code key={name}>{name}</code>
                      ))}
                    </li>
                  )}
                  {auth?.tenant_resolution && <li>{t('openApiKeys.apiDocs.tenantResolutionLabel')}：{plainText(auth.tenant_resolution)}</li>}
                  {auth?.on_invalid && <li>{t('openApiKeys.apiDocs.onInvalidLabel')}：{plainText(auth.on_invalid)}</li>}
                  {auth?.scope && <li>{t('openApiKeys.apiDocs.scopeLabel')}：{plainText(auth.scope)}</li>}
                </ul>
                {(auth?.notes ?? []).length > 0 && (
                  <ul className="open-api-docs-checks">
                    {(auth?.notes ?? []).map((note) => (
                      <li key={note}>{plainText(note)}</li>
                    ))}
                  </ul>
                )}
              </section>

              {spaceId && (
                <section className="open-api-docs-section">
                  <Typography.Title level={5} className="open-api-docs-section-title">
                    {t('openApiKeys.apiDocs.serviceEndpointsTitle')}
                  </Typography.Title>
                  <Typography.Paragraph type="secondary" className="open-api-docs-description">
                    {t('openApiKeys.apiDocs.serviceEndpointsDesc')}
                  </Typography.Paragraph>
                  {catalog.loading ? (
                    <div style={{ padding: 24, textAlign: 'center' }}>
                      <Spin />
                    </div>
                  ) : catalog.error ? (
                    <Alert
                      type="error"
                      showIcon
                      title={catalog.error}
                      action={
                        <Button size="small" onClick={catalog.reload}>
                          {t('common.retry')}
                        </Button>
                      }
                    />
                  ) : serviceEndpoints.length === 0 ? (
                    <Typography.Paragraph type="secondary">
                      {t('openApiKeys.apiDocs.serviceEndpointsEmpty')}
                    </Typography.Paragraph>
                  ) : (
                    <Collapse
                      size="small"
                      items={serviceEndpoints.map((service) => ({
                        key: service.id,
                        label: (
                          <div className="open-api-docs-item-head">
                            <span className="open-api-docs-item-name">{service.name}</span>
                            <code className="open-api-docs-path">
                              {joinEndpoint(service.base_url, service.access?.endpoint ?? '')}
                            </code>
                          </div>
                        ),
                        children: (
                          <div className="open-api-docs-service-endpoints">
                            {(service.access?.endpoints ?? []).map((endpoint) => (
                              <div
                                className="open-api-docs-service-endpoint-row"
                                key={`${endpoint.method}-${endpoint.path}-${endpoint.key}`}
                              >
                                <Tag className="open-api-docs-service-endpoint-method">
                                  {endpoint.method}
                                </Tag>
                                <code className="open-api-docs-service-endpoint-path">
                                  {joinEndpoint(service.base_url, endpoint.path)}
                                </code>
                                {(endpoint.title || endpoint.summary) && (
                                  <span className="open-api-docs-service-endpoint-desc">
                                    {endpoint.title || endpoint.summary}
                                  </span>
                                )}
                              </div>
                            ))}
                            {service.access?.auth_header && (
                              <pre className="open-api-docs-code">{service.access.auth_header}</pre>
                            )}
                          </div>
                        ),
                      }))}
                    />
                  )}
                </section>
              )}

              <section className="open-api-docs-section">
                <Typography.Title level={5} className="open-api-docs-section-title">
                  {t('openApiKeys.apiDocs.responseTitle')}
                </Typography.Title>
                {responseFormat?.success && (
                  <Typography.Paragraph type="secondary" className="open-api-docs-description">
                    {plainText(responseFormat.success)}
                  </Typography.Paragraph>
                )}
                {responseFormat?.error && (
                  <Typography.Paragraph type="secondary" className="open-api-docs-description">
                    {plainText(responseFormat.error)}
                  </Typography.Paragraph>
                )}
                {errorExample !== undefined && errorExample !== null && (
                  <pre className="open-api-docs-code">{formatExample(errorExample)}</pre>
                )}
                {responseFormat?.request_id?.description && (
                  <Typography.Paragraph type="secondary" className="open-api-docs-description">
                    {plainText(responseFormat.request_id.description)}
                  </Typography.Paragraph>
                )}
                {responseFormat?.headers && Object.keys(responseFormat.headers).length > 0 && (
                  <ul className="open-api-docs-checks">
                    {Object.entries(responseFormat.headers).map(([name, info]) => (
                      <li key={name}>
                        <code>{name}</code>
                        {info.description ? `：${plainText(info.description)}` : ''}
                      </li>
                    ))}
                  </ul>
                )}
                {(responseFormat?.notes ?? []).length > 0 && (
                  <ul className="open-api-docs-checks">
                    {(responseFormat?.notes ?? []).map((note) => (
                      <li key={note}>{plainText(note)}</li>
                    ))}
                  </ul>
                )}
              </section>

              <section className="open-api-docs-section">
                <Typography.Title level={5} className="open-api-docs-section-title">
                  {t('openApiKeys.apiDocs.errorTitle')}
                </Typography.Title>
                <Table
                  size="small"
                  pagination={false}
                  columns={errorColumns}
                  dataSource={errorRows}
                  rowKey="key"
                />
              </section>

              <Divider className="open-api-docs-divider" />

              {groups.length === 0 ? (
                <Typography.Paragraph type="secondary">
                  {t('openApiKeys.apiDocs.empty')}
                </Typography.Paragraph>
              ) : (
                groups.map((group) => (
                  <section className="open-api-docs-section" key={group.group}>
                    <Typography.Title level={5} className="open-api-docs-section-title">
                      {group.name}
                    </Typography.Title>
                    <Collapse size="small" items={collapseItems(group)} />
                  </section>
                ))
              )}
            </>
          )}
        </div>
      </PageContent>
    </>
  );
}

interface OpenApiDocErrorCodeRow {
  key: string;
  code: string;
  status: number;
  category: string;
  retryable: boolean;
  desc: string;
}
