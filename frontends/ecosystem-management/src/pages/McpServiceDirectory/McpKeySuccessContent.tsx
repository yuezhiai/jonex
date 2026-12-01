import React from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Input, Result, Space, Typography, message } from 'antd';
import { CopyOutlined } from '@ant-design/icons';
import copy from 'copy-to-clipboard';
import type { McpKeyCreateResult } from '@/api/mcpKeys';

interface McpKeySuccessContentProps {
  result: McpKeyCreateResult;
}

function configUrlOf(result: McpKeyCreateResult): string {
  const config = result.mcp_config;
  if (!config || typeof config !== 'object') return '';
  const servers = (config as Record<string, unknown>).mcpServers;
  if (!servers || typeof servers !== 'object') return '';
  const first = Object.values(servers as Record<string, unknown>)[0];
  if (!first || typeof first !== 'object') return '';
  const url = (first as Record<string, unknown>).url;
  return typeof url === 'string' ? url : '';
}

/** MCP Key 创建成功：一次性明文 + WorkBuddy 连接配置 */
export default function McpKeySuccessContent({ result }: McpKeySuccessContentProps) {
  const { t } = useTranslation();
  const workbuddyConfig = result.mcp_config ? JSON.stringify(result.mcp_config, null, 2) : '';
  const configUrl = configUrlOf(result);
  const writeCount = (result.write_grants || []).length;

  const copyText = async (text: string) => {
    const ok = await copy(text);
    if (ok) message.success(t('common.copySuccess'));
    else message.error(t('mcpKeyManagement.operationFailed'));
  };

  return (
    <div>
      <Result
        status={result.delivery_failed ? 'warning' : 'success'}
        title={
          result.delivery_failed
            ? t('mcpKeyManagement.idempotentHitTitle')
            : t('mcpKeyManagement.createStep3')
        }
      />
      {result.delivery_failed ? (
        <Alert
          type="warning"
          showIcon
          title={t('mcpKeyManagement.idempotentHitWarning')}
          style={{ marginBottom: 16 }}
        />
      ) : (
        <>
          {writeCount > 0 && (
            <Alert
              type="info"
              showIcon
              title={t('mcpKeyManagement.writeAuthIncluded', { count: writeCount })}
              style={{ marginBottom: 16 }}
            />
          )}
          <Alert
            type="warning"
            showIcon
            title={t('mcpKeyManagement.keyPlaintextWarning')}
            style={{ marginBottom: 16 }}
          />
          <div className="mcp-svc-auth-plaintext">
            <Typography.Title level={5} style={{ marginTop: 0 }}>
              {t('mcpKeyManagement.mcpKeyBlock')}
            </Typography.Title>
            <Space.Compact style={{ width: '100%' }}>
              <Input.Password readOnly value={result.plaintext ?? ''} />
              <Button icon={<CopyOutlined />} onClick={() => copyText(result.plaintext ?? '')}>
                {t('mcpKeyManagement.copyKey')}
              </Button>
            </Space.Compact>
          </div>
          <div className="mcp-svc-auth-plaintext">
            <Typography.Title level={5} style={{ marginTop: 0 }}>
              {t('mcpKeyManagement.workbuddyBlock')}
            </Typography.Title>
            {!configUrl ? (
              <Alert type="warning" showIcon title={t('mcpKeyManagement.mcpConfigMissing')} />
            ) : (
              <>
                <pre
                  style={{
                    background: 'var(--yx-bg-subtle)',
                    border: '1px solid var(--yx-border-light)',
                    borderRadius: 8,
                    padding: 12,
                    fontSize: 12,
                    maxHeight: 180,
                    overflow: 'auto',
                    marginBottom: 12,
                  }}
                >
                  {workbuddyConfig}
                </pre>
                <Button icon={<CopyOutlined />} onClick={() => copyText(workbuddyConfig)}>
                  {t('mcpKeyManagement.copyConfig')}
                </Button>
              </>
            )}
          </div>
        </>
      )}
    </div>
  );
}
