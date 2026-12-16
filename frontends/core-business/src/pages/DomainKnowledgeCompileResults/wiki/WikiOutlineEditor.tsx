import { useRef } from 'react';
import { Button, Input, Select, Space } from 'antd';
import { ArrowUpOutlined, HolderOutlined, PlusOutlined, PushpinOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import type { WikiOutline, WikiOutlineEntry, WikiOutlineNode, WikiReaderPage } from '@/types/domainKnowledge';
import { newLocalId } from '@/utils/uid';

type Dragged = { nodeId: string; path?: string };

function mapFolder(nodes: WikiOutlineNode[], target: string, edit: (node: WikiOutlineNode) => WikiOutlineNode): WikiOutlineNode[] {
  return nodes.map((node) => node.id === target ? edit(node) : { ...node, children: mapFolder(node.children, target, edit) });
}

function reorder<T extends { order: number }>(items: T[], index: number, target: number): T[] {
  if (index === target || target < 0) return items;
  const updated = [...items];
  updated.splice(target, 0, ...updated.splice(index, 1));
  return updated.map((item, order) => ({ ...item, order }));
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

export default function WikiOutlineEditor({ outline, onChange, disabled }: {
  outline: WikiOutline;
  onChange: (outline: WikiOutline) => void;
  disabled: boolean;
}) {
  const { t } = useTranslation();
  const dragging = useRef<Dragged | null>(null);
  const folders = flatten(outline.topics);
  const title = (node: WikiOutlineNode) => node.title || t('wikiEditing.untitledFolder');

  function editFolder(id: string, edit: (node: WikiOutlineNode) => WikiOutlineNode) {
    onChange({ ...outline, topics: mapFolder(outline.topics, id, edit) });
  }

  function addFolder(parentId?: string) {
    const folder: WikiOutlineNode = {
      id: `folder-${newLocalId()}`, title: t('wikiEditing.newFolder'), description: '',
      kind: parentId ? 'section' : 'topic', order: outline.topics.length, entries: [], children: [],
    };
    if (parentId) {
      editFolder(parentId, (node) => ({ ...node, children: [...node.children, { ...folder, order: node.children.length }] }));
    } else {
      onChange({ ...outline, topics: [...outline.topics, folder] });
    }
  }

  function dragProps(item: Dragged) {
    return {
      draggable: !disabled,
      onDragStart: (event: React.DragEvent) => {
        dragging.current = item;
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('text/plain', item.path || item.nodeId);
      },
      onDragEnd: () => { dragging.current = null; },
    };
  }

  function dropProps(folder: WikiOutlineNode, before?: string) {
    return {
      onDragOver: (event: React.DragEvent) => {
        if (!disabled && dragging.current) event.preventDefault();
      },
      onDrop: (event: React.DragEvent) => {
        if (disabled || !dragging.current) return;
        event.preventDefault();
        event.stopPropagation();
        onChange(moveOutlineItem(outline, dragging.current, folder.id, before));
        dragging.current = null;
      },
    };
  }

  function renderFolders(nodes: WikiOutlineNode[], parentId?: string) {
    return (
      <ul className="wiki-outline-edit-list">
        {nodes.map((node, index) => (
          <li key={node.id} {...dropProps(node)}>
            <Space size={6} wrap className="wiki-outline-edit-folder">
              <span className="wiki-edit-drag" aria-hidden="true" {...dragProps({ nodeId: node.id })}><HolderOutlined /></span>
              <Input disabled={disabled} aria-label={t('wikiEditing.folderName')} value={node.title} maxLength={160}
                onChange={(event) => editFolder(node.id, (folder) => ({ ...folder, title: event.target.value }))} />
              <Button type="text" size="small" title={t('wikiEditing.pin')} aria-label={t('wikiEditing.pinFolder', { title: title(node) })}
                icon={<PushpinOutlined />} disabled={disabled || index === 0} onClick={() => {
                  const folders = reorder(nodes, index, 0);
                  if (parentId) editFolder(parentId, (parent) => ({ ...parent, children: folders }));
                  else onChange({ ...outline, topics: folders });
                }} />
              <Button size="small" type="text" icon={<PlusOutlined />} disabled={disabled} onClick={() => addFolder(node.id)}>
                {t('wikiEditing.newFolder')}
              </Button>
            </Space>
            {node.entries.length > 0 && (
              <ul className="wiki-outline-edit-entries">
                {node.entries.map((entry, entryIndex) => (
                  <li key={entry.path} className="wiki-outline-edit-entry" {...dropProps(node, entry.path)}>
                    <span className="wiki-edit-drag" aria-hidden="true" {...dragProps({ nodeId: node.id, path: entry.path })}><HolderOutlined /></span>
                    <span>{entry.title}</span>
                    <Button type="text" size="small" title={t('wikiEditing.moveUp')} aria-label={t('wikiEditing.moveUpEntry', { title: entry.title })}
                      icon={<ArrowUpOutlined />} disabled={disabled || entryIndex === 0}
                      onClick={() => editFolder(node.id, (folder) => ({ ...folder, entries: reorder(folder.entries, entryIndex, entryIndex - 1) }))} />
                    <Button type="text" size="small" title={t('wikiEditing.pin')} aria-label={t('wikiEditing.pinEntry', { title: entry.title })}
                      icon={<PushpinOutlined />} disabled={disabled || entryIndex === 0}
                      onClick={() => editFolder(node.id, (folder) => ({ ...folder, entries: reorder(folder.entries, entryIndex, 0) }))} />
                    <Select<string>
                      size="small"
                      aria-label={t('wikiEditing.moveEntry', { title: entry.title })}
                      placeholder={t('wikiEditing.moveTo')}
                      disabled={disabled || folders.length < 2}
                      options={folders.filter((folder) => folder !== node && !folder.entries.some((row) => row.path === entry.path))
                        .map((folder) => ({ value: folder.id, label: title(folder) }))}
                      onChange={(target) => onChange(moveOutlineItem(outline, { nodeId: node.id, path: entry.path }, target))}
                      style={{ minWidth: 110 }}
                    />
                  </li>
                ))}
              </ul>
            )}
            {node.children.length > 0 && renderFolders(node.children, node.id)}
          </li>
        ))}
      </ul>
    );
  }

  return (
    <div className="wiki-outline-edit">
      <Button icon={<PlusOutlined />} disabled={disabled} onClick={() => addFolder()}>{t('wikiEditing.newFolder')}</Button>
      {renderFolders(outline.topics)}
    </div>
  );
}
