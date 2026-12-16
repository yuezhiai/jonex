// @vitest-environment jsdom
/**
 * 「编辑任务」页：编排的加载、增删与保存。
 *
 * 页面完全由后端接口驱动，所以测试把接口层整体替身掉，断言的是**出参的形状**：
 * 画布是单链、保存时 `depends_on` / `next_steps` 成对、开始入参改名后绑定跟着改。
 * 这些是后端校验器（N2 / N4 / N8b）真正会拒的地方，界面再好看，形状错了也存不进去。
 */
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import type { TaskCatalogStep, TaskDefinitionDetail, VersionDetail } from '../../api/taskCenterDefinitions';

const getDefinition = vi.fn();
const getDefinitionVersion = vi.fn();
const listCatalogSteps = vi.fn();
const saveOrchestration = vi.fn();

// 只给编译节点的文案真实值：回落逻辑靠「t 原样返回 key」判断缺词，
// 全部返回 key 的话会回落到清单里的中文名，测不出「文档编译」这层展示
const TRANSLATIONS: Record<string, string> = {
  'taskCenter.editor.node.compile': '文档编译',
  'taskCenter.editor.nodeDesc.compile': '将文本块编译为本体图谱与 Wiki 页面',
};

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => TRANSLATIONS[key] ?? key,
    i18n: { language: 'zh-CN' },
  }),
}));

vi.mock('@jonex/shared-lib', async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>();
  return {
    ...actual,
    PageHeader: ({ title, extra }: { title: ReactNode; extra?: ReactNode }) => (
      <div>
        <h1>{title}</h1>
        {extra}
      </div>
    ),
    PageContent: ({ children }: { children: ReactNode }) => <div>{children}</div>,
    usePermission: () => ({ hasPerm: () => true }),
  };
});

vi.mock('react-router-dom', () => ({
  useParams: () => ({ definitionId: 'def-1' }),
  useLocation: () => ({ state: null }),
  useNavigate: () => vi.fn(),
}));

vi.mock('../../api/taskCenterDefinitions', async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>();
  return {
    ...actual,
    getDefinition: (...args: unknown[]) => getDefinition(...args),
    getDefinitionVersion: (...args: unknown[]) => getDefinitionVersion(...args),
    listCatalogSteps: (...args: unknown[]) => listCatalogSteps(...args),
    saveOrchestration: (...args: unknown[]) => saveOrchestration(...args),
  };
});

import TaskEditor from './TaskEditor';

const CATALOG: TaskCatalogStep[] = [
  {
    id: 'step-parse',
    step_code: 'parse',
    name: '文件解析',
    runner_code: 'knowledge_base',
    timeout_seconds: 25200,
    input_schema: {
      document: { type: 'file', required: true },
      knowledge_id: { type: 'string', required: true },
    },
    output_schema: {
      chunks: { type: 'object', abstract: true },
      document_id: { type: 'string', required: true },
    },
  },
  {
    id: 'step-compile',
    step_code: 'compile',
    name: '知识编译',
    runner_code: 'knowledge_base',
    timeout_seconds: 25200,
    input_schema: {
      chunks: { type: 'object', abstract: true, required: true },
      knowledge_id: { type: 'string', required: true },
      document_id: { type: 'string', required: true },
    },
    output_schema: {
      ontology: { type: 'object', abstract: true },
      wiki: { type: 'object', abstract: true },
    },
  },
];

const DETAIL: TaskDefinitionDetail = {
  definition: {
    id: 'def-1',
    scope: 'space',
    space_id: 'space-1',
    name: '知识库文档解析与编译',
    status: 'published',
    current_version_no: 3,
    execution_count: 0,
    last_execution_result: null,
  },
  space_id: 'space-1',
  versions: [{ version_no: 3, status: 'published' }],
  draft_version_no: null,
};

const VERSION: VersionDetail = {
  id: 'version-3',
  definition_id: 'def-1',
  version_no: 3,
  status: 'published',
  config: {
    start: {
      node_id: 'start',
      inputs: {
        document: { type: 'file', required: true },
        knowledge_id: { type: 'string', required: true },
      },
    },
    steps: [
      {
        node_id: 'parse_1',
        step_code: 'parse',
        depends_on: [],
        next_steps: ['compile_1'],
        sort: 1,
        timeout_seconds: 25200,
        max_retries: 0,
        on_retry_exhausted: 'terminate',
        bind_inputs: {
          document: '@task.inputs.document',
          knowledge_id: '@task.inputs.knowledge_id',
        },
      },
      {
        node_id: 'compile_1',
        step_code: 'compile',
        depends_on: ['parse_1'],
        next_steps: [],
        sort: 2,
        timeout_seconds: 25200,
        max_retries: 0,
        on_retry_exhausted: 'terminate',
        bind_inputs: {
          chunks: '@parse_1.outputs.chunks',
          knowledge_id: '@task.inputs.knowledge_id',
          document_id: '@parse_1.outputs.document_id',
        },
      },
    ],
    end: { node_id: 'end', outputs: {} },
  },
};

beforeAll(() => {
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    value: (query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    }),
  });
  class ResizeObserverStub {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  vi.stubGlobal('ResizeObserver', ResizeObserverStub);
});

/** 等首屏的两次并发请求落地、画布出现 */
const renderEditor = async (): Promise<void> => {
  render(<TaskEditor />);
  await screen.findByTestId('workflow-canvas');
};

/** 当前展开的那个浮层（antd 关闭后只是加 hidden 类，旧内容仍留在 DOM 里） */
const visiblePopover = (): HTMLElement => {
  const node = document.querySelector('.ant-popover:not(.ant-popover-hidden)');
  expect(node).not.toBeNull();
  return node as HTMLElement;
};

beforeEach(() => {
  getDefinition.mockReset().mockResolvedValue(DETAIL);
  getDefinitionVersion.mockReset().mockResolvedValue(VERSION);
  listCatalogSteps.mockReset().mockResolvedValue(CATALOG);
  saveOrchestration.mockReset().mockResolvedValue(VERSION);
});

afterEach(() => cleanup());

describe('TaskEditor 加载与画布', () => {
  it('按已发布版本的编排渲染开始 / 两个业务节点 / 结束', async () => {
    await renderEditor();
    const canvas = screen.getByTestId('workflow-canvas');
    // 步骤名走本地化：解析未命中替身文案，回落到清单里的中文名；编译命中「文档编译」
    expect(within(canvas).getByText('文件解析')).toBeTruthy();
    expect(within(canvas).getByText('文档编译')).toBeTruthy();
    expect(within(canvas).getAllByText('taskCenter.editor.node.start').length).toBeGreaterThan(0);
    expect(within(canvas).getAllByText('taskCenter.editor.node.end').length).toBeGreaterThan(0);
    // 两个业务节点各有一个删除入口，端点没有
    expect(within(canvas).getAllByLabelText('taskCenter.editor.action.deleteNode')).toHaveLength(2);
    expect(getDefinitionVersion).toHaveBeenCalledWith('def-1', 3);
  });

  it('有草稿时优先载入草稿版本', async () => {
    getDefinition.mockResolvedValue({ ...DETAIL, draft_version_no: 4 });
    getDefinitionVersion.mockResolvedValue({ ...VERSION, version_no: 4, status: 'draft' });
    await renderEditor();
    expect(getDefinitionVersion).toHaveBeenCalledWith('def-1', 4);
    // 载入的是草稿：不提示「还没有草稿，保存会新开一版」
    expect(screen.queryByText('taskCenter.editor.draftHint')).toBeNull();
  });

  it('点步骤卡切换右侧面板，输入段用绑定下拉而不是编辑框', async () => {
    await renderEditor();
    fireEvent.click(screen.getByText('文件解析'));

    for (const key of [
      'taskCenter.editor.section.input',
      'taskCenter.editor.section.output',
      'taskCenter.editor.section.advanced',
      'taskCenter.editor.output.readonly',
      'taskCenter.editor.field.timeout',
      'taskCenter.editor.field.maxRuns',
      'taskCenter.editor.field.retryInterval',
    ]) {
      expect(screen.getAllByText(key).length).toBeGreaterThan(0);
    }
    // 解析的 document / knowledge_id 已按同名自动绑定，下拉上显示的是来源而不是占位符
    expect(screen.queryByText('taskCenter.editor.field.upstreamPlaceholder')).toBeNull();
    // 下拉里显示的是已选来源（「流程入参 · document」），而不是占位符
    expect(screen.getByText(/· document$/)).toBeTruthy();
    // 必填入参的字段名后面带星号
    expect(screen.getByText(/^document \*$/)).toBeTruthy();
    expect(screen.getByText('chunks')).toBeTruthy();
    // 抽象对象按文档口径显示 Object，而不是裸的 object
    expect(screen.getAllByText('Object').length).toBeGreaterThan(0);
  });

  it('上游变量候选按变量类型过滤，表头带说明图标', async () => {
    await renderEditor();
    fireEvent.click(screen.getByText('文件解析'));

    // 「上游变量引用」表头后面有说明图标（提示文案挂在 Tooltip 上）
    expect(document.querySelector('.anticon-info-circle')).not.toBeNull();

    // 打开 knowledge_id（string）的绑定下拉：只列同类型的 knowledge_id，不列 file 的 document
    const combos = screen.getAllByRole('combobox');
    fireEvent.mouseDown(combos[1]);
    await waitFor(() => expect(document.querySelector('.ant-select-dropdown:not(.ant-select-dropdown-hidden)')).not.toBeNull());
    const dropdown = document.querySelector('.ant-select-dropdown:not(.ant-select-dropdown-hidden)') as HTMLElement;
    expect(within(dropdown).getByText('taskCenter.editor.section.input · knowledge_id')).toBeTruthy();
    expect(within(dropdown).queryByText('taskCenter.editor.section.input · document')).toBeNull();
  });

  it('开始节点的入参可增删，空变量名给红字提示', async () => {
    await renderEditor();
    expect(screen.getAllByPlaceholderText('taskCenter.editor.field.varNamePlaceholder')).toHaveLength(2);

    fireEvent.click(screen.getByLabelText('taskCenter.editor.action.addInput'));
    expect(screen.getAllByPlaceholderText('taskCenter.editor.field.varNamePlaceholder')).toHaveLength(3);
    expect(screen.getByText('taskCenter.editor.field.nameRequired')).toBeTruthy();

    fireEvent.click(screen.getAllByLabelText('taskCenter.editor.action.removeInput')[2]);
    await waitFor(() => expect(screen.queryByText('taskCenter.editor.field.nameRequired')).toBeNull());
  });

  it('删掉解析节点会连带清掉编译节点', async () => {
    await renderEditor();
    const canvas = screen.getByTestId('workflow-canvas');
    const parseCard = within(canvas).getByText('文件解析').closest('[data-node-id]') as HTMLElement;
    fireEvent.click(within(parseCard).getByLabelText('taskCenter.editor.action.deleteNode'));

    await waitFor(() => expect(within(canvas).queryByText('文件解析')).toBeNull());
    expect(within(canvas).queryByText('文档编译')).toBeNull();
    expect(within(canvas).queryAllByLabelText('taskCenter.editor.action.deleteNode')).toHaveLength(0);
  });

  it('添加菜单按清单出卡：已加的置灰，缺解析时文档编译不可加', async () => {
    await renderEditor();
    // 解析 + 文档编译都在编排里：两张卡都显示「已添加」
    fireEvent.click(screen.getByTestId('add-step-button'));
    await waitFor(() => visiblePopover());
    expect(within(visiblePopover()).getAllByText('taskCenter.editor.step.added')).toHaveLength(2);
    expect(within(visiblePopover()).getByText('文档编译')).toBeTruthy();
    fireEvent.click(screen.getByTestId('add-step-button'));
    await waitFor(() => expect(document.querySelector('.ant-popover:not(.ant-popover-hidden)')).toBeNull());

    // 删掉解析（连带编译）后，文档编译卡改为提示「先加解析」
    const canvas = screen.getByTestId('workflow-canvas');
    const parseCard = within(canvas).getByText('文件解析').closest('[data-node-id]') as HTMLElement;
    fireEvent.click(within(parseCard).getByLabelText('taskCenter.editor.action.deleteNode'));
    fireEvent.click(screen.getByTestId('add-step-button'));
    await waitFor(() => visiblePopover());
    expect(within(visiblePopover()).getByText('taskCenter.editor.step.needParse')).toBeTruthy();
    expect(within(visiblePopover()).queryByText('taskCenter.editor.step.added')).toBeNull();
  });

  it('新增文档编译节点：产出同时展示 ontology 与 wiki', async () => {
    await renderEditor();
    const canvas = screen.getByTestId('workflow-canvas');
    const nodeEl = (id: string): HTMLElement | null =>
      canvas.querySelector(`[data-node-id="${id}"]`) as HTMLElement | null;

    // 先删掉载入的旧编译节点，再从菜单重新加一个
    fireEvent.click(within(nodeEl('compile_1') as HTMLElement).getByLabelText('taskCenter.editor.action.deleteNode'));
    await waitFor(() => expect(nodeEl('compile_1')).toBeNull());

    fireEvent.click(screen.getByTestId('add-step-button'));
    await waitFor(() => visiblePopover());
    fireEvent.click(
      within(visiblePopover()).getByText('文档编译').closest('.yx-add-step-option') as HTMLElement,
    );

    // 节点 id 保持 compile_N（知识库「重新编译」按钮按 compile_1 寻址）
    await waitFor(() => expect(nodeEl('compile_1')).not.toBeNull());
    fireEvent.click(nodeEl('compile_1') as HTMLElement);
    expect(screen.getByText('ontology')).toBeTruthy();
    expect(screen.getByText('wiki')).toBeTruthy();

    // 重建出的编排与载入时一致，不脏；改一下超时制造未保存修改再存
    fireEvent.change(screen.getAllByRole('spinbutton')[0], { target: { value: '600' } });
    fireEvent.click(screen.getByText('common.save'));
    await waitFor(() => expect(saveOrchestration).toHaveBeenCalledTimes(1));
    const steps = saveOrchestration.mock.calls[0][1].steps;
    expect(steps).toHaveLength(2);
    expect(steps[1]).toMatchObject({ node_id: 'compile_1', step_code: 'compile' });
    expect(steps[1]).not.toHaveProperty('compile_kind');
  });
});

describe('TaskEditor 保存', () => {
  const buttons = () => ({
    save: screen.getByText('common.save').closest('button') as HTMLButtonElement,
    publish: screen.getByText('taskCenter.editor.action.publish').closest('button') as HTMLButtonElement,
  });

  /** 制造一处未保存的修改：把超时时间改大（不影响其余断言） */
  const makeDirty = async (): Promise<void> => {
    fireEvent.click(screen.getByText('文档编译'));
    fireEvent.change(screen.getAllByRole('spinbutton')[0], { target: { value: '600' } });
  };

  it('没有未保存的修改时，保存与发布都点不动', async () => {
    await renderEditor();
    // 载入的是已发布版本且一字未改：两个动作都应该是灰的
    expect(buttons().save.disabled).toBe(true);
    expect(buttons().publish.disabled).toBe(true);
    expect(buttons().save.getAttribute('title')).toBe('taskCenter.editor.action.noChanges');
  });

  it('载入的就是草稿时，没改动也能发布（把已有草稿发出去是有意义的动作）', async () => {
    getDefinition.mockResolvedValue({ ...DETAIL, draft_version_no: 4 });
    getDefinitionVersion.mockResolvedValue({ ...VERSION, version_no: 4, status: 'draft' });
    await renderEditor();
    expect(buttons().save.disabled).toBe(true);
    expect(buttons().publish.disabled).toBe(false);
  });

  it('存草稿：改过配置才能存，把画布串成单链、绑定原样下发', async () => {
    await renderEditor();
    await makeDirty();
    expect(buttons().save.disabled).toBe(false);
    fireEvent.click(screen.getByText('common.save'));

    await waitFor(() => expect(saveOrchestration).toHaveBeenCalledTimes(1));
    const [definitionId, config, status] = saveOrchestration.mock.calls[0];
    expect(definitionId).toBe('def-1');
    expect(status).toBe('draft');
    expect(config.start.inputs).toEqual({
      document: { type: 'file', required: true },
      knowledge_id: { type: 'string', required: true },
    });
    expect(config.steps.map((step: { node_id: string }) => step.node_id)).toEqual(['parse_1', 'compile_1']);
    expect(config.steps[0].depends_on).toEqual([]);
    expect(config.steps[0].next_steps).toEqual(['compile_1']);
    expect(config.steps[1].depends_on).toEqual(['parse_1']);
    expect(config.steps[1].next_steps).toEqual([]);
    expect(config.steps[1].bind_inputs).toEqual({
      chunks: '@parse_1.outputs.chunks',
      knowledge_id: '@task.inputs.knowledge_id',
      document_id: '@parse_1.outputs.document_id',
    });
    expect(config.end).toEqual({ node_id: 'end', outputs: {} });
  });

  it('保存时原样保留非字符串/多来源绑定与下游联动开关', async () => {
    getDefinitionVersion.mockResolvedValue({
      ...VERSION,
      config: {
        ...VERSION.config,
        steps: [
          {
            ...VERSION.config.steps[0],
            downstream_on_retry: false,
            downstream_on_stop: false,
            bind_inputs: {
              document: { const: 'doc.pdf' },
              knowledge_id: '@task.inputs.knowledge_id',
              multi_source: ['@task.inputs.document', '@task.inputs.knowledge_id'],
            },
          },
          VERSION.config.steps[1],
        ],
      },
    });
    await renderEditor();
    await makeDirty();
    fireEvent.click(screen.getByText('common.save'));

    await waitFor(() => expect(saveOrchestration).toHaveBeenCalledTimes(1));
    const config = saveOrchestration.mock.calls[0][1];
    const parseStep = config.steps[0];
    expect(parseStep.bind_inputs.document).toEqual({ const: 'doc.pdf' });
    expect(parseStep.bind_inputs.multi_source).toEqual([
      '@task.inputs.document',
      '@task.inputs.knowledge_id',
    ]);
    expect(parseStep.downstream_on_retry).toBe(false);
    expect(parseStep.downstream_on_stop).toBe(false);
  });

  it('发布：改过配置后同一个接口换 status，成功后重取定义', async () => {
    await renderEditor();
    await makeDirty();
    expect(buttons().publish.disabled).toBe(false);
    getDefinition.mockClear();
    fireEvent.click(screen.getByText('taskCenter.editor.action.publish'));

    await waitFor(() => expect(saveOrchestration).toHaveBeenCalledTimes(1));
    expect(saveOrchestration.mock.calls[0][2]).toBe('published');
    await waitFor(() => expect(getDefinition).toHaveBeenCalled());
  });

  it('改流程入参名，步骤里引用它的绑定跟着改', async () => {
    await renderEditor();
    // 第一个入参是 document（file）；改成 doc
    const nameInput = screen.getAllByPlaceholderText('taskCenter.editor.field.varNamePlaceholder')[0];
    fireEvent.change(nameInput, { target: { value: 'doc' } });

    fireEvent.click(screen.getByText('common.save'));
    await waitFor(() => expect(saveOrchestration).toHaveBeenCalledTimes(1));
    const config = saveOrchestration.mock.calls[0][1];
    expect(Object.keys(config.start.inputs)).toEqual(['doc', 'knowledge_id']);
    expect(config.steps[0].bind_inputs.document).toBe('@task.inputs.doc');
  });

  it('改流程入参名时同步更新数组/对象内的嵌套引用', async () => {
    getDefinitionVersion.mockResolvedValue({
      ...VERSION,
      config: {
        ...VERSION.config,
        steps: [
          {
            ...VERSION.config.steps[0],
            bind_inputs: {
              document: '@task.inputs.document',
              knowledge_id: '@task.inputs.knowledge_id.meta',
              multi_source: [
                { nested: '@task.inputs.knowledge_id.owner' },
                '@task.inputs.document',
              ],
            },
          },
          VERSION.config.steps[1],
        ],
      },
    });
    await renderEditor();
    // 第二个开始入参是 knowledge_id；改名为 kid
    fireEvent.change(screen.getAllByPlaceholderText('taskCenter.editor.field.varNamePlaceholder')[1], {
      target: { value: 'kid' },
    });

    fireEvent.click(screen.getByText('common.save'));
    await waitFor(() => expect(saveOrchestration).toHaveBeenCalledTimes(1));
    const config = saveOrchestration.mock.calls[0][1];
    expect(config.steps[0].bind_inputs.knowledge_id).toBe('@task.inputs.kid.meta');
    expect(config.steps[0].bind_inputs.multi_source).toEqual([
      { nested: '@task.inputs.kid.owner' },
      '@task.inputs.document',
    ]);
    expect(config.steps[1].bind_inputs.knowledge_id).toBe('@task.inputs.kid.meta');
  });

  it('删除流程入参时递归清理数组/对象内引用，并移除被删空的容器', async () => {
    listCatalogSteps.mockResolvedValue(
      CATALOG.map((item) => ({
        ...item,
        input_schema: {
          ...item.input_schema,
          knowledge_id: { ...item.input_schema.knowledge_id, required: false },
        },
      })),
    );
    getDefinitionVersion.mockResolvedValue({
      ...VERSION,
      config: {
        ...VERSION.config,
        steps: [
          {
            ...VERSION.config.steps[0],
            bind_inputs: {
              document: '@task.inputs.document',
              knowledge_id: ['@task.inputs.knowledge_id.a', '@task.inputs.knowledge_id.b'],
              multi_source: ['@task.inputs.knowledge_id.x', '@task.inputs.document'],
            },
          },
          VERSION.config.steps[1],
        ],
      },
    });
    await renderEditor();
    fireEvent.click(screen.getAllByLabelText('taskCenter.editor.action.removeInput')[1]);
    fireEvent.click(screen.getByText('common.save'));
    await waitFor(() => expect(saveOrchestration).toHaveBeenCalledTimes(1));
    const config = saveOrchestration.mock.calls[0][1];
    expect(config.steps[0].bind_inputs.knowledge_id).toBeUndefined();
    expect(config.steps[0].bind_inputs.multi_source).toEqual(['@task.inputs.document']);
    expect(config.steps[0].bind_inputs.document).toBe('@task.inputs.document');
  });

  it('非字符串绑定可以清除，保存时不再下发', async () => {
    listCatalogSteps.mockResolvedValue([
      {
        ...CATALOG[0],
        input_schema: {
          ...CATALOG[0].input_schema,
          extra: { type: 'object', abstract: true, required: false },
        },
      },
      CATALOG[1],
    ]);
    getDefinitionVersion.mockResolvedValue({
      ...VERSION,
      config: {
        ...VERSION.config,
        steps: [
          {
            ...VERSION.config.steps[0],
            bind_inputs: {
              document: '@task.inputs.document',
              knowledge_id: '@task.inputs.knowledge_id',
              extra: { const: 'x' },
            },
          },
          VERSION.config.steps[1],
        ],
      },
    });
    await renderEditor();
    fireEvent.click(screen.getByText('文件解析'));
    fireEvent.click(screen.getByText('taskCenter.editor.action.clearBinding'));
    fireEvent.click(screen.getByText('common.save'));
    await waitFor(() => expect(saveOrchestration).toHaveBeenCalledTimes(1));
    const config = saveOrchestration.mock.calls[0][1];
    expect(config.steps[0].bind_inputs.extra).toBeUndefined();
    expect(config.steps[0].bind_inputs.document).toBe('@task.inputs.document');
  });

  it('必填入参没绑来源时拦在保存前，不发请求', async () => {
    await renderEditor();
    // 删掉第一个流程入参（document）：解析的 document 绑定随之清空，必填项失去来源
    fireEvent.click(screen.getAllByLabelText('taskCenter.editor.action.removeInput')[0]);

    fireEvent.click(screen.getByText('common.save'));
    await waitFor(() => expect(screen.getByText(/taskCenter\.editor\.field\.bindRequired/)).toBeTruthy());
    expect(saveOrchestration).not.toHaveBeenCalled();
  });

  it('文档编译的输入跟随文档解析：只展示来源，不给编辑', async () => {
    await renderEditor();
    fireEvent.click(screen.getByText('文档编译'));

    // 三个入参全部展示为推导出来的来源
    expect(screen.getByText('文件解析 · parse_1.chunks')).toBeTruthy();
    expect(screen.getByText('文件解析 · parse_1.document_id')).toBeTruthy();
    expect(screen.getByText('taskCenter.editor.section.input · knowledge_id')).toBeTruthy();
    // 面板里只剩高级设置的两个下拉（最大重试次数 / 重试耗尽时）；输入绑定不再是下拉
    expect(screen.getAllByRole('combobox')).toHaveLength(2);
    expect(screen.getByText('taskCenter.editor.field.derived')).toBeTruthy();
  });

  it('结束节点只展示上一个节点的产出，不可增删', async () => {
    await renderEditor();
    const canvas = screen.getByTestId('workflow-canvas');
    fireEvent.click(canvas.querySelector('[data-node-id="end"]') as HTMLElement);

    // 没有任何「添加/删除输出变量」入口，也没有可编辑的变量名输入框
    expect(screen.queryByLabelText('taskCenter.editor.action.addOutput')).toBeNull();
    expect(screen.queryByLabelText('taskCenter.editor.action.removeOutput')).toBeNull();
    expect(screen.queryAllByPlaceholderText('taskCenter.editor.field.varNamePlaceholder')).toHaveLength(0);
    // 展示的是最后一个业务节点（编译）的产出
    expect(screen.getByText('ontology')).toBeTruthy();
    expect(screen.getByText('wiki')).toBeTruthy();
  });

  it('开始节点只开放 string/number/file，且 file 选项只能被一个变量占用', async () => {
    await renderEditor();
    const activeDropdown = (): HTMLElement => {
      const dropdowns = [...document.querySelectorAll('.ant-select-dropdown:not(.ant-select-dropdown-hidden)')];
      return dropdowns[dropdowns.length - 1] as HTMLElement;
    };
    const option = (title: string): HTMLElement | null =>
      activeDropdown().querySelector(`.ant-select-item-option[title="${title}"]`) as HTMLElement | null;

    // 第一个入参（document，已是 file）的类型下拉：不再提供 boolean / object / array
    fireEvent.mouseDown(screen.getAllByRole('combobox')[0]);
    await waitFor(() => expect(option('file')).not.toBeNull());
    const titles = [...activeDropdown().querySelectorAll('.ant-select-item-option')].map((el) =>
      el.getAttribute('title'),
    );
    expect(titles).toEqual(['string', 'number', 'file']);

    // 第二个入参的类型下拉：file 已被 document 占用 → file 选项置灰
    fireEvent.mouseDown(screen.getAllByRole('combobox')[1]);
    await waitFor(() => expect(option('file')?.className).toContain('ant-select-item-option-disabled'));
  });

  it('输入变量名时自动去掉空格', async () => {
    await renderEditor();
    const nameInput = screen.getAllByPlaceholderText('taskCenter.editor.field.varNamePlaceholder')[0] as HTMLInputElement;
    fireEvent.change(nameInput, { target: { value: 'bad name' } });

    expect(nameInput.value).toBe('badname');
  });

  it('变量名格式不合法时拦在保存前（与后端引用解析同口径）', async () => {
    await renderEditor();
    // 以数字开头：后端 `_SEGMENT_RE` 解析 `@task.inputs.<name>` 时会拒，提前拦
    const nameInput = screen.getAllByPlaceholderText('taskCenter.editor.field.varNamePlaceholder')[0];
    fireEvent.change(nameInput, { target: { value: '1bad' } });

    fireEvent.click(screen.getByText('common.save'));
    await waitFor(() => expect(screen.getAllByText('taskCenter.editor.field.nameInvalid').length).toBeGreaterThan(0));
    expect(saveOrchestration).not.toHaveBeenCalled();
  });

  it('旧配置里存在多个 file 变量时拦在保存前', async () => {
    // 复制/历史版本可能带多个 file 入参：执行接口只收一个文件，保存前统一拦下
    getDefinitionVersion.mockResolvedValue({
      ...VERSION,
      config: {
        ...VERSION.config,
        start: {
          node_id: 'start',
          inputs: {
            document: { type: 'file', required: true },
            attachment: { type: 'file' },
          },
        },
      },
    });
    await renderEditor();
    fireEvent.change(screen.getAllByPlaceholderText('taskCenter.editor.field.varNamePlaceholder')[0], {
      target: { value: 'doc' },
    });
    fireEvent.click(screen.getByText('common.save'));

    await waitFor(() => expect(screen.getAllByText('taskCenter.editor.field.singleFile').length).toBeGreaterThan(0));
    expect(saveOrchestration).not.toHaveBeenCalled();
  });

  it('没有业务节点时不允许保存', async () => {
    await renderEditor();
    const canvas = screen.getByTestId('workflow-canvas');
    const parseCard = within(canvas).getByText('文件解析').closest('[data-node-id]') as HTMLElement;
    fireEvent.click(within(parseCard).getByLabelText('taskCenter.editor.action.deleteNode'));

    fireEvent.click(screen.getByText('common.save'));
    await waitFor(() => expect(screen.getByText('taskCenter.editor.step.required')).toBeTruthy());
    expect(saveOrchestration).not.toHaveBeenCalled();
  });
});

describe('TaskEditor 版本查看', () => {
  const openVersionSelect = () => {
    fireEvent.click(screen.getByRole('button', { name: 'taskCenter.editor.version.label' }));
  };

  it('下拉列出所有版本，每项带与列表同款的状态标签', async () => {
    getDefinition.mockResolvedValue({
      ...DETAIL,
      versions: [
        { version_no: 4, status: 'draft' },
        { version_no: 3, status: 'published' },
        { version_no: 2, status: 'published' },
      ],
      draft_version_no: 4,
    });
    getDefinitionVersion.mockResolvedValue({ ...VERSION, version_no: 4, status: 'draft' });
    await renderEditor();

    // 固定宽度：不同状态的标签字数不同，按钮不能跟着变窄
    expect(
      (screen.getByRole('button', { name: 'taskCenter.editor.version.label' }) as HTMLButtonElement)
        .style.width,
    ).toBe('176px');

    // 下拉左侧不再有任何状态文案（状态都在下拉项里）
    expect(screen.queryByText('taskCenter.editor.version.currentTag')).toBeNull();
    expect(screen.queryByText('taskCenter.editor.version.draftTag')).toBeNull();

    openVersionSelect();
    await waitFor(() => expect(screen.getByText('v2')).toBeTruthy());
    // 状态用定义列表同款「带背景色的 Tag」：草稿 gold、已发布 success，两种颜色都在
    expect(screen.getAllByText('taskCenter.definition.status.published').length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText('taskCenter.definition.status.draft').length).toBeGreaterThanOrEqual(1);
    expect(document.querySelectorAll('.ant-tag-gold').length).toBeGreaterThan(0);
    expect(document.querySelectorAll('.ant-tag-success').length).toBeGreaterThan(0);
    // 版本下拉的状态只留背景色，不带圆点「·」（定义列表仍带）
    expect(screen.queryAllByTestId('definition-status-dot')).toHaveLength(0);
  });

  it('历史版本可以编辑，保存生成新版本（草稿）而不是改原版本', async () => {
    getDefinition.mockResolvedValue({
      ...DETAIL,
      versions: [
        { version_no: 3, status: 'published' },
        { version_no: 2, status: 'published' },
      ],
    });
    getDefinitionVersion.mockImplementation(((_id: string, versionNo: number) =>
      Promise.resolve({ ...VERSION, version_no: versionNo })) as never);
    saveOrchestration.mockResolvedValue({ ...VERSION, version_no: 4, status: 'draft' });
    await renderEditor();

    openVersionSelect();
    fireEvent.click(await waitFor(() => screen.getByText('v2')));
    await waitFor(() => expect(getDefinitionVersion).toHaveBeenCalledWith('def-1', 2));

    // 历史版本可编辑：画布的节点操作入口都在
    expect(screen.getAllByLabelText('taskCenter.editor.action.deleteNode').length).toBeGreaterThan(0);

    // 改一处后保存：走「存草稿」——后端据此新建/更新草稿版本，原 v2 不会被改写
    fireEvent.click(screen.getByText('文档编译'));
    fireEvent.change(screen.getAllByRole('spinbutton')[0], { target: { value: '600' } });
    fireEvent.click(screen.getByText('common.save'));
    await waitFor(() => expect(saveOrchestration).toHaveBeenCalledTimes(1));
    const [definitionId, config, status] = saveOrchestration.mock.calls[0];
    expect(definitionId).toBe('def-1');
    expect(status).toBe('draft');
    const compile = config.steps.find((step: { node_id: string }) => step.node_id === 'compile_1');
    expect(compile.timeout_seconds).toBe(600);
  });

  it('有未保存修改时切换版本先确认，确认后才切换', async () => {
    getDefinition.mockResolvedValue({
      ...DETAIL,
      versions: [
        { version_no: 3, status: 'published' },
        { version_no: 2, status: 'published' },
      ],
    });
    getDefinitionVersion.mockImplementation(((_id: string, versionNo: number) =>
      Promise.resolve({ ...VERSION, version_no: versionNo })) as never);
    await renderEditor();

    // 制造一处未保存修改
    fireEvent.click(screen.getByText('文档编译'));
    fireEvent.change(screen.getAllByRole('spinbutton')[0], { target: { value: '600' } });

    openVersionSelect();
    fireEvent.click(
      await waitFor(() =>
        screen.getByText('v2'),
      ),
    );

    // antd 的 confirm 在 jsdom 里可能同时留下可见节点与动效占位节点，取第一个即可
    await waitFor(() =>
      expect(screen.getAllByText('taskCenter.editor.version.switchDirtyTitle').length).toBeGreaterThan(0),
    );
    // 确认后才真正切换
    fireEvent.click(screen.getAllByText('taskCenter.editor.version.switchConfirm')[0]);
    await waitFor(() => expect(getDefinitionVersion).toHaveBeenCalledWith('def-1', 2));
  });
});
