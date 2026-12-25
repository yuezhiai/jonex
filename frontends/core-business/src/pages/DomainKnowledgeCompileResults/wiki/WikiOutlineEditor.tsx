import { useLayoutEffect, useMemo, useRef, useState } from 'react';
import { Button, Dropdown, Input, Modal, Select, Tree } from 'antd';
import { EllipsisOutlined, FileTextOutlined, FolderOpenOutlined, PlusOutlined, RedoOutlined, SearchOutlined, UndoOutlined } from '@ant-design/icons';
import type { WikiOutline, WikiOutlineEntry, WikiOutlineNode, WikiReaderPage } from '@/types/domainKnowledge';
import { newLocalId } from '@/utils/uid';

type Dragged = { nodeId: string; path?: string };

function mapFolder(nodes: WikiOutlineNode[], target: string, edit: (node: WikiOutlineNode) => WikiOutlineNode): WikiOutlineNode[] {
  return nodes.map((node) => node.id === target ? edit(node) : { ...node, children: mapFolder(node.children, target, edit) });
}

function flatten(nodes: WikiOutlineNode[]): WikiOutlineNode[] {
  return nodes.flatMap((node) => [node, ...flatten(node.children)]);
}

function takeFolder(nodes: WikiOutlineNode[], id: string): WikiOutlineNode[] {
  return nodes.filter((node) => node.id !== id)
    .map((node, order) => ({ ...node, order, children: takeFolder(node.children, id) }));
}

export function moveOutlineItem(outline: WikiOutline, item: Dragged, targetId: string, before?: string): WikiOutline {
  const nodes = flatten(outline.topics);
  const source = nodes.find((node) => node.id === item.nodeId);
  const target = nodes.find((node) => node.id === targetId);
  if (!source || !target) return outline;
  if (item.path) {
    const entry = source.entries.find((candidate) => candidate.path === item.path);
    if (!entry || before === item.path || (source !== target && target.entries.some((row) => row.path === item.path))) return outline;
    const remove = (node: WikiOutlineNode) => ({
      ...node, entries: node.entries.filter((row) => row !== entry).map((row, order) => ({ ...row, order })),
    });
    const insert = (node: WikiOutlineNode) => {
      const entries = [...node.entries];
      const index = entries.findIndex((row) => row.path === before);
      entries.splice(index < 0 ? entries.length : index, 0, entry);
      return { ...node, entries: entries.map((row, order) => ({ ...row, order })) };
    };
    const topics = mapFolder(mapFolder(outline.topics, source.id, remove), target.id, insert);
    return { ...outline, topics };
  }
  if (source.id === target.id || flatten(source.children).some((node) => node.id === target.id)) return outline;
  const topics = mapFolder(takeFolder(outline.topics, source.id), target.id, (node) => ({
    ...node, children: [...node.children, { ...source, kind: 'section', order: node.children.length }],
  }));
  return { ...outline, topics };
}

export function editableWikiOutline(outline: WikiOutline | null, pages: WikiReaderPage[], defaultTitle: string): WikiOutline {
  if (outline) return outline;
  const entries: WikiOutlineEntry[] = pages.map((page, order) => ({
    path: page.path, title: page.title, order, role: 'article', category: page.category, note: '',
  }));
  return {
    version: 1, overview: '', pageCount: pages.length, coveredCount: pages.length,
    topics: [{ id: 'encyclopedia-articles', kind: 'topic', title: defaultTitle, description: '', order: 0, entries, children: [] }],
  };
}

type Node = WikiOutlineNode;
type Row = { key: string; title: string; isLeaf: boolean; node: Node; parent?: string; path?: string; children?: Row[] };
const orderItems = <T extends {order: number}>(arr: T[]) => arr.map((item, order) => ({ ...item, order }));

export function moveFolder(outline: WikiOutline, id: string, parent?: string, at?: number) {
  const nodes = flatten(outline.topics);
  const source = nodes.find(n => n.id === id);
  if (!source || (parent && (!nodes.some(n => n.id === parent) || flatten([source]).some(n => n.id === parent)))) return outline;
  const insert = (siblings: Node[]) => {
    const old = siblings.findIndex(n => n.id === id);
    const rest = siblings.filter(n => n.id !== id);
    const index = at == null ? rest.length : at - Number(old >= 0 && old < at);
    rest.splice(index, 0, { ...source, kind: parent ? 'section' : 'topic' });
    return orderItems(rest);
  };
  const walk = (siblings: Node[], owner?: string): Node[] => {
    const next = owner === parent ? insert(siblings) : orderItems(siblings.filter(n => n.id !== id));
    return next.map(n => n.id === id ? n : { ...n, children: walk(n.children, n.id) });
  };
  return { ...outline, topics: walk(outline.topics) };
}

// Deleting a folder never drops an article or a descendant. Root articles
// have no direct parent, so they need a stable, explicit destination.
export function dissolveFolder(outline: WikiOutline, id: string, fallbackId: string): WikiOutline {
  const source = flatten(outline.topics).find(n => n.id === id);
  if (!source) return outline;
  const append = (items: WikiOutlineEntry[]) =>
    orderItems([...items, ...source.entries.filter(e => !items.some(x => x.path === e.path))]);
  function walk(nodes: Node[], root: boolean): Node[] {
    return orderItems(nodes.flatMap((node): Node[] => {
      if (node.id === id) return source!.children.map(child => ({ ...child, kind: root ? 'topic' : 'section' }));
      const receives = node.children.some(child => child.id === id);
      return [{ ...node, entries: receives ? append(node.entries) : node.entries, children: walk(node.children, false) }];
    }));
  }
  const topics = walk(outline.topics, true);
  if (outline.topics.includes(source) && source.entries.length) {
    const fallback = topics.find(n => n.kind === 'unclassified');
    if (fallback) return { ...outline, topics: mapFolder(topics, fallback.id, n => ({ ...n, entries: append(n.entries) })) };
    topics.push({ id: fallbackId, title: '未归类', description: '', kind: 'unclassified', order: topics.length, entries: append([]), children: [] });
  }
  return { ...outline, topics };
}

export default function WikiOutlineEditor({ outline, onChange, disabled, onInspect, currentPath, footer }: {
  outline: WikiOutline;
  onChange: (outline: WikiOutline) => void;
  disabled: boolean;
  onInspect?: (path: string) => void;
  currentPath?: string;
  footer?: React.ReactNode;
}) {
  const [query, setQuery] = useState('');
  const [moving, setMoving] = useState<Row[]>([]);
  const [renaming, setRenaming] = useState('');
  const [removing, setRemoving] = useState<Row>();
  const [selected, setSelected] = useState<React.Key[]>([]);
  const [expanded, setExpanded] = useState<React.Key[]>(() => outline.topics.map(n => n.id));
  const undo = useRef<WikiOutline[]>([]);
  const redo = useRef<WikiOutline[]>([]);
  const list = useRef<HTMLDivElement>(null);
  const [height, setHeight] = useState(480);
  useLayoutEffect(() => {
    const el = list.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const resize = new ResizeObserver(() => setHeight(Math.max(120, el.clientHeight)));
    resize.observe(el);
    return () => resize.disconnect();
  }, []);
  const { rows, lookup, folders } = useMemo(() => {
    const lookup = new Map<string, Row>();
    const folders: Row[] = [];
    const add = (r: Row) => { lookup.set(r.key, r); return r; };
    const needle = query.trim().toLowerCase();
    const walk = (nodes: Node[], parent?: string, show = false): Row[] => nodes.flatMap(n => {
      const visible = show || n.title.toLowerCase().includes(needle);
      const row = add({ key: n.id, node: n, parent, isLeaf: false, title: n.title });
      folders.push(row);
      row.children = [
        ...n.entries.filter(e => visible || e.title.toLowerCase().includes(needle)).map(e => add({
          key: JSON.stringify([n.id, e.path]), path: e.path, node: n, parent: n.id, isLeaf: true, title: e.title,
        })),
        ...walk(n.children, n.id, visible),
      ];
      return visible || row.children.length ? [row] : [];
    });
    return { rows: walk(outline.topics), lookup, folders };
  }, [outline, query]);
  const group = (row: Row) => row.path && selected.includes(row.key)
    ? selected.map(k => lookup.get(String(k))).filter((r): r is Row => !!r?.path) : [row];
  // Same three levels as the Wiki outline schema. Measure the whole moved
  // subtree, so a nested folder cannot make an otherwise valid draft unsavable.
  const depth = (key?: string): number => key ? 1 + depth(lookup.get(key)?.parent) : 0;
  const levels = (node: Node): number => 1 + Math.max(0, ...node.children.map(levels));
  const canNest = (folder: Row, parent?: string) => depth(parent) + levels(folder.node) <= 3 &&
    !flatten([folder.node]).some(child => child.id === parent);

  function record(next: WikiOutline) {
    if (disabled || next === outline) return;
    undo.current = [...undo.current.slice(-39), outline];
    redo.current = [];
    onChange(next);
  }
  function travel(back: boolean) {
    const value = (back ? undo : redo).current.pop();
    if (!value) return;
    (back ? redo : undo).current.push(outline);
    setRenaming('');
    onChange(value);
  }
  function addFolder(parent?: string) {
    const id = 'folder-' + newLocalId();
    const folder: Node = { id, title: '新建目录', kind: parent ? 'section' : 'topic', description: '', order: 0, entries: [], children: [] };
    setQuery('');
    setExpanded(keys => [...keys, ...(parent ? [parent] : [])]);
    record({ ...outline, topics: parent ? mapFolder(outline.topics, parent, n => ({ ...n, children: orderItems([folder, ...n.children]) }))
      : orderItems([folder, ...outline.topics]) });
    setRenaming(id);
  }
  function move(items: Row[], to?: string, before?: string) {
    let updated = outline;
    for (const row of items) {
      updated = row.path ? moveOutlineItem(updated, { nodeId: row.node.id, path: row.path }, to!, before)
        : moveFolder(updated, row.key, to);
    }
    if (to) setExpanded(keys => [...new Set([...keys, to])]);
    record(updated);
    setSelected([]);
    setMoving([]);
  }
  function label(row: Row) {
    const folder = !row.path;
    const actions = [
      ...(folder ? [{ key: 'rename', label: '重命名' },
        { key: 'new', label: depth(row.key) < 3 ? '新建子目录' : '已到第三级', disabled: depth(row.key) >= 3 }] : []),
      { key: 'move', label: group(row).length > 1 ? '移动选中的文章…' : '移动到…' },
      ...(folder ? [{ key: 'delete', label: '删除目录…', danger: true }] : []),
    ];
    return <Dropdown trigger={['contextMenu']} disabled={disabled} menu={{ items: actions, onClick: ({ key }) => act(key) }}>
      <div className="wiki-tree-row" data-node={row.key} aria-current={row.path && row.path === currentPath ? 'page' : undefined}>
        {folder ? <FolderOpenOutlined /> : <FileTextOutlined />}
        {renaming === row.key ? <input autoFocus aria-label="目录名称" maxLength={120} defaultValue={row.title}
          onFocus={e => { e.stopPropagation(); e.target.select(); }} onClick={e => e.stopPropagation()}
          onKeyDown={e => {
            e.stopPropagation();
            if (e.nativeEvent.isComposing) return;
            if (e.key === 'Enter') e.currentTarget.blur();
            if (e.key === 'Escape') { e.currentTarget.value = row.title; e.currentTarget.blur(); }
          }} onBlur={e => {
            e.stopPropagation();
            const title = e.target.value.trim();
            if (title && title !== row.title) record({ ...outline, topics: mapFolder(outline.topics, row.key, n => ({ ...n, title })) });
            setRenaming('');
          }} /> :
          <span className="wiki-tree-title" title={row.title} onDoubleClick={() => { if (folder && !disabled) setRenaming(row.key); }}>{row.title}</span>}
        <Dropdown disabled={disabled} trigger={['click']} menu={{ items: actions, onClick: ({ key }) => act(key) }}>
          <button type="button" className="wiki-tree-more" aria-label={'操作 ' + row.title} onClick={e => e.stopPropagation()}><EllipsisOutlined /></button>
        </Dropdown>
      </div>
    </Dropdown>;
    function act(key: string) {
      if (key === 'rename') setRenaming(row.key);
      if (key === 'new') addFolder(row.key);
      if (key === 'move') setMoving(group(row));
      if (key === 'delete') setRemoving(row);
    }
  }
  return <section className="wiki-tree-editor" aria-label="编辑目录" onKeyDown={e => {
    if (disabled || renaming || (e.target as HTMLElement).tagName === 'INPUT') return;
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'z') { e.preventDefault(); travel(!e.shiftKey); }
    const node = lookup.get(String(selected[0]));
    if (e.key === 'F2' && node && !node.path) { e.preventDefault(); setRenaming(node.key); }
  }}>
    <header><strong>编辑目录</strong>
      <Button type="text" title="撤销目录修改" aria-label="撤销目录修改" size="small" icon={<UndoOutlined />} disabled={disabled || !undo.current.length} onClick={() => travel(true)} />
      <Button type="text" title="重做目录修改" aria-label="重做目录修改" size="small" icon={<RedoOutlined />} disabled={disabled || !redo.current.length} onClick={() => travel(false)} />
      <Button type="text" title="新建目录" aria-label="新建目录" size="small" icon={<PlusOutlined />} disabled={disabled} onClick={() => addFolder()} />
    </header>
    {footer}
    <Input allowClear prefix={<SearchOutlined />} aria-label="搜索目录" placeholder="搜索目录与文章" value={query}
      onChange={e => { setSelected([]); setQuery(e.target.value); }} />
    <small>{query ? '清空搜索后可拖动排序' : '双击改名 · 拖动排序 · 右键更多操作'}</small>
    <div ref={list} className="wiki-tree-scroll">
      <Tree<Row> blockNode multiple height={height} treeData={rows} titleRender={label} selectedKeys={selected}
        expandedKeys={query ? folders.map(f => f.key) : expanded} onExpand={setExpanded}
        disabled={disabled} draggable={!disabled && !renaming && !query}
        onSelect={(keys, info) => {
          setSelected(keys);
          if (info.node.path && keys.length === 1 && !info.nativeEvent.metaKey && !info.nativeEvent.ctrlKey) onInspect?.(info.node.path);
        }}
        allowDrop={({dragNode, dropNode, dropPosition}) => dragNode.path ? (!!dropNode.path || dropPosition === 0) :
          !dropNode.path && canNest(dragNode, dropPosition === 0 ? dropNode.key : dropNode.parent)}
        onDrop={({ dragNode, node, dropPosition, dropToGap }) => {
          const position = dropPosition - Number(node.pos.split('-').pop());
          if (!dragNode.path && dropToGap) {
            const siblings = node.parent ? lookup.get(node.parent)!.node.children : outline.topics;
            record(moveFolder(outline, dragNode.key, node.parent, siblings.findIndex(f => f.id === node.key) + Number(position > 0)));
          } else if (node.path) {
            const entries = node.node.entries;
            const before = entries[entries.findIndex(e => e.path === node.path) + Number(position > 0)]?.path;
            move(group(dragNode), node.node.id, before);
          } else move(group(dragNode), node.node.id);
        }} />
    </div>
    <Modal title="移动到" open={!!moving.length} onCancel={() => setMoving([])} footer={null}>
      <Select showSearch={{ optionFilterProp: 'label' }} placeholder="选择目标目录" style={{ width: '100%' }} value={undefined}
        onChange={id => move(moving, id || undefined)}
        options={[...(moving[0]?.path ? [] : [{label: '根目录', value: ''}]),
          ...folders.filter(f => moving.every(r => r.path ? !f.node.entries.some(e => e.path === r.path) :
            canNest(r, f.key))).map(f => ({ label: f.title, value: f.key }))]} />
    </Modal>
    <Modal title={'删除目录「' + (removing?.title || '') + '」？'} open={!!removing} okText="删除目录" cancelText="取消"
      okButtonProps={{danger: true}} onCancel={() => setRemoving(undefined)}
      onOk={() => {
        if (!removing) return;
        const next = dissolveFolder(outline, removing.key, 'unassigned-' + newLocalId());
        const destination = removing.parent || next.topics.find(n => n.kind === 'unclassified')?.id;
        if (destination) setExpanded(keys => [...new Set([...keys, destination])]);
        setSelected([]);
        record(next);
        setRemoving(undefined);
      }}>
      子目录将提升一级，文章移到{removing?.parent ? '上一级目录' : '未归类'}。保留全部文章和原始文件。
    </Modal>
  </section>;
}
