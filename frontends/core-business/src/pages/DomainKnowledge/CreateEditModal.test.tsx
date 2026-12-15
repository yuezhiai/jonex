/**
 * 知识库创建/编辑弹窗的「结构化数据支持」开关（jsdom + RTL）。
 *
 * 钉死三件事：
 * - **创建默认关**：新建时不碰开关，`onOk` 载荷里的 `structured_enabled` 必须是布尔 `false`
 *   （不是 `undefined` —— 后端按布尔落库，缺省会被当成未传）。
 * - **可开启**：手动打开后载荷为 `true`。
 * - **编辑回填**：`editingKb.structuredEnabled` 为 true 时开关呈选中态。
 *
 * 断言一律按 i18n key（`react-i18next` 被 mock 成直出键名），不锁中文文案。
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';

import CreateEditModal from './CreateEditModal';

const { tMock } = vi.hoisted(() => ({
  tMock: (key: string) => key,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: tMock }),
}));

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

const baseProps = {
  open: true,
  submitting: false,
  onCancel: () => {},
};

/**
 * 开关在 antd 里是 `<button role="switch">`，选中态看 aria-checked
 * （未装 jest-dom，手读属性）。弹窗有两个开关：结构化（第 1 个）与
 * 自动发布（第 2 个，仅结构化开启后展示）。
 */
function switchEl(): HTMLElement {
  return screen.getAllByRole('switch')[0];
}

function autoSwitchEl(): HTMLElement {
  return screen.getAllByRole('switch')[1];
}

function isSwitchChecked(): boolean {
  return switchEl().getAttribute('aria-checked') === 'true';
}

describe('CreateEditModal structured toggle', () => {
  it('defaults to off and submits false on create', async () => {
    const onOk = vi.fn();
    render(<CreateEditModal {...baseProps} editingKb={null} onOk={onOk} />);

    expect(isSwitchChecked()).toBe(false);

    fireEvent.change(screen.getByPlaceholderText('domainKnowledge.namePlaceholder'), {
      target: { value: '文档库' },
    });
    fireEvent.click(screen.getByText('common.create'));

    await waitFor(() => expect(onOk).toHaveBeenCalledTimes(1));
    expect(onOk.mock.calls[0][0].structured_enabled).toBe(false);
    // 自动发布默认开（与后端列默认一致），但结构化关闭时不展示开关
    expect(onOk.mock.calls[0][0].auto_publish_verified_tables).toBe(true);
    expect(screen.queryAllByRole('switch')).toHaveLength(1);
  });

  it('submits true when the switch is turned on', async () => {
    const onOk = vi.fn();
    render(<CreateEditModal {...baseProps} editingKb={null} onOk={onOk} />);

    fireEvent.change(screen.getByPlaceholderText('domainKnowledge.namePlaceholder'), {
      target: { value: '数据库' },
    });
    fireEvent.click(switchEl());
    expect(isSwitchChecked()).toBe(true);
    await waitFor(() => expect(screen.getAllByRole('switch')).toHaveLength(2));

    fireEvent.click(screen.getByText('common.create'));

    await waitFor(() => expect(onOk).toHaveBeenCalledTimes(1));
    expect(onOk.mock.calls[0][0].structured_enabled).toBe(true);
    expect(onOk.mock.calls[0][0].auto_publish_verified_tables).toBe(true);
  });

  it('backfills true for an enabled kb', async () => {
    render(
      <CreateEditModal
        {...baseProps}
        editingKb={{ id: 'kb1', name: '数据库', structuredEnabled: true } as never}
        onOk={() => {}}
      />,
    );

    expect(isSwitchChecked()).toBe(true);
    await waitFor(() => expect(screen.getAllByRole('switch')).toHaveLength(2));
    expect(autoSwitchEl().getAttribute('aria-checked')).toBe('true');
  });
});
