import { Tag } from 'antd';
import { useTranslation } from 'react-i18next';
import type { DefinitionStatus } from '../../api/taskCenterDefinitions';

/**
 * 任务定义状态的配色与文案 key。
 *
 * ⚠️ **唯一出处**：定义列表的状态列与编辑器里版本下拉的版本状态共用这一份 ——
 * 两处各写一遍迟早会漂移（同一个「已发布」在两个地方长成两种颜色）。
 */
export const DEFINITION_STATUS_META: Record<DefinitionStatus, { color: string; labelKey: string }> = {
  draft: { color: 'gold', labelKey: 'taskCenter.definition.status.draft' },
  published: { color: 'success', labelKey: 'taskCenter.definition.status.published' },
  disabled: { color: 'default', labelKey: 'taskCenter.definition.status.disabled' },
};

/** 状态标签前的圆点：颜色跟 Tag 的 currentColor 走。 */
function StatusDot() {
  return (
    <span
      data-testid="definition-status-dot"
      style={{
        display: 'inline-block',
        width: 6,
        height: 6,
        borderRadius: '50%',
        background: 'currentColor',
        verticalAlign: 'middle',
      }}
    />
  );
}

/**
 * 定义状态标签（圆点 + 配色 + 本地化文案）。
 *
 * `status` 故意收成 `string`：接口回来的未知状态不该把页面炸掉，原样显示即可。
 * 版本状态只有 draft / published，传进来同样走这一套样式。
 */
export function DefinitionStatusTag({
  status,
  withDot = true,
}: {
  status: string;
  /** 版本下拉里只留背景色、不要圆点（2026-11-30）：圆点在小尺寸按钮里像多余的「·」。 */
  withDot?: boolean;
}) {
  const { t } = useTranslation();
  const meta = (DEFINITION_STATUS_META as Record<string, { color: string; labelKey: string } | undefined>)[
    status
  ];
  if (!meta) return <>{status}</>;
  return (
    <Tag color={meta.color} icon={withDot ? <StatusDot /> : undefined}>
      {t(meta.labelKey)}
    </Tag>
  );
}
