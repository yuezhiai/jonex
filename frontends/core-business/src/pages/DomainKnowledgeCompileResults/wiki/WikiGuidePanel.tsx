import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Input, Popconfirm } from 'antd';
import { ArrowRightOutlined, BookOutlined, CheckOutlined, CloseOutlined, DeleteOutlined, PlusOutlined } from '@ant-design/icons';
import { personalGuides, previewGuide, type Decision, type GuideAnswer, type GuideKind,
  type GuidePreview, type ReviewItem, type SavedGuide } from '@/api/wikiAuthoredEdit';
import './wikiGuide.scss';

interface Props {
  kbId: string;
  revision: string;
  article?: { path: string; markdown: string; selected?: string };
  issue?: ReviewItem;
  state?: 'open' | 'deferred';
  disabled?: boolean;
  onChoose?: (decision: Decision) => void;
  onArticle?: (path: string, excerpt: string) => void;
  onEdit?: (before: string, after: string) => void;
}
const labels = { conflict: '说法冲突', conditional: '条件有别', consistent: '在所引依据中一致', unclear: '证据不足' };
const kinds = { source: '原文', draft: '本篇草稿', article: '百科', issue: '待核对项' };
const actions: Record<string, string> = {
  defer: '暂缓处理', source: '采用来源', human: '保留人工更正', coexist: '按条件分别适用', independent: '各自独立',
};
const messages = {
  review: '例如，老合同仍按签约时的条款执行。帮我找出哪些说法漏了这个例外。',
  question: '输入读者会问的问题，例如，已经签约的客户适用哪一版条款？',
};

function Answer({ answer, title, onArticle }: {
  answer: GuideAnswer; title?: string; onArticle?: Props['onArticle'];
}) {
  const items = answer.evidence.length ? [...answer.evidence] : [...(answer.matches || [])];
  for (const other of answer.related || []) if (!items.some(row => row.id === other.id)) items.push(other);
  return <section className={'wiki-guide-answer is-' + answer.verdict}>
    <header>{title && <b>{title}</b>}<span>{labels[answer.verdict]}</span></header>
    <p>{answer.summary}</p>
    {!!items.length && <details open={!title && !answer.edit && !answer.decision}>
      <summary>{answer.evidence.length ? '查看依据' : '仅为相关片段'} · {items.length} 处
        {items.some(item => item.kind === 'source') &&
          '　' + Array.from(new Set(items.filter(item => item.kind === 'source').map(item => item.title))).join('、')}
      </summary>
      <ol>{items.map(e => <li key={e.id}>
        <div><b>{e.id} · {e.selected ? '所选文字' : e.changed ? '本次修改' :
          (answer.related?.some(row => row.id === e.id) && !answer.evidence.some(row => row.id === e.id)
            ? e.matched ? '相关原句' : '相关核对项' : kinds[e.kind])}</b>
          <span title={e.title}>{e.title}</span>
          {e.kind === 'article' && e.path && onArticle && <Button type="link" size="small"
            onClick={() => onArticle(e.path!, e.excerpt || e.quote)}>打开正文</Button>}
        </div>
        <blockquote>{e.excerpt || e.quote}</blockquote>
        {e.excerpt && e.excerpt !== e.quote && <details><summary>上下文</summary>
          <blockquote>{e.quote}</blockquote></details>}
      </li>)}</ol>
    </details>}
  </section>;
}

export default function WikiGuidePanel({ kbId, revision, article, issue, state, disabled, onEdit, onArticle, onChoose }: Props) {
  const [kind, setKind] = useState<GuideKind>('review');
  const [prompts, setPrompts] = useState({ question: '', review: '' });
  const [useSelection, setUseSelection] = useState(true);
  const [busy, setBusy] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [preview, setPreview] = useState<GuidePreview>();
  const [library, setLibrary] = useState(false);
  const [saved, setSaved] = useState<SavedGuide[]>([]);
  const request = useRef(0);
  const prompt = prompts[kind];
  const text = prompt.trim();
  const selected = kind === 'review' && useSelection ? article?.selected : undefined;
  const long = useSelection && (article?.selected?.length || 0) > 1200;
  const alreadySaved = saved.some(s => s.kind === kind && s.prompt === text);
  const ready = !!text && !busy && !disabled && (kind === 'question' || !long);
  const question = kind === 'question';
  const reset = () => { ++request.current; setBusy(false); setPreview(undefined); setError(''); };
  useEffect(() => {
    reset();
    return () => { ++request.current; };
  }, [kbId, revision, article?.path, article?.markdown, article?.selected, issue?.digest]);

  async function manage(operation: 'list' | 'delete' | 'save', guideId?: string) {
    if (saving) return;
    setSaving(true);
    setError('');
    try {
      const response = await personalGuides(kbId, operation === 'save'
        ? { operation, kind, prompt: text } : { operation, guide_id: guideId });
      setSaved(response.items);
      if (operation === 'list') setLibrary(true);
    } catch (err) { setError(err instanceof Error ? err.message : '无法更新常用提示'); }
    finally { setSaving(false); }
  }

  async function run(targetKind: GuideKind = kind, target: string = text) {
    if (!target || disabled || busy || (long && targetKind === 'review')) return;
    const seq = ++request.current;
    setBusy(true);
    setLibrary(false);
    setPreview(undefined);
    setError('');
    try {
      const data = await previewGuide(kbId, {
        base_revision: revision, kind: targetKind, prompt: target,
        ...(article && { draft: article.markdown, path: article.path,
          selection: targetKind === 'review' && useSelection ? article.selected : undefined }),
        ...(issue && { issue_id: issue.id, digest: issue.digest, state }),
      });
      if (seq !== request.current) return;
      if (data.bundle_sha !== revision) throw new Error('百科已更新，请刷新后重试');
      setPreview(data);
    } catch (err) {
      if (seq === request.current) setError(err instanceof Error ? err.message : '核对失败，请重试');
    } finally { if (seq === request.current) setBusy(false); }
  }

  const scope = article ? (question ? '单独试读本篇草稿，其他文章沿用已发布版' : '本篇草稿与全库已发布内容')
    : issue ? '当前核对项与全库已发布内容' : '全库已发布内容';
  const policy = preview?.policy;
  const edit = preview?.result.edit;
  const decision = preview?.result.decision;
  const chosenSource = decision?.evidence_id && issue?.evidence.find(e => e.id === decision.evidence_id);
  const sample = issue ? '先区分各自适用的条件，再建议如何处理；证据不足就暂缓。' :
    selected ? '找出与选中文字冲突的依据，核实例外，必要时给出改写。' :
      '找出新旧版本对同一事项的不同说法，区分适用对象和例外。';
  const pinned = saved.filter(s => !issue || s.kind === 'review');

  return <div className="wiki-guide">
    <header>
      {issue ? <strong>说说你想怎么处理</strong> : <div className="wiki-guide-tabs">
        {(['review', 'question'] as const).map(k => <button type="button" aria-pressed={kind === k}
          key={k} onClick={() => { if (kind !== k) { reset(); setKind(k); } setLibrary(false); }}>
          {k === 'review' ? '查冲突' : '试问'}</button>)}
      </div>}
      <Button type="text" size="small" aria-label={library ? '收起常用' : '常用'} icon={<BookOutlined />} onClick={() => {
        if (library) setLibrary(false); else void manage('list');
      }} aria-expanded={library} disabled={saving || busy}>{library ? '收起常用' : '常用'}</Button>
    </header>
    {library && <div className="wiki-guide-library">
      <small>仅自己可见 · 在这个库里按需运行</small>
      {!pinned.length && <p>查完冲突或试问后，可把常用规则和问题存在这里。</p>}
      {pinned.map(item => <div key={item.guide_id}>
        <button type="button" onClick={() => {
          reset(); setPrompts(prev => ({ ...prev, [item.kind]: item.prompt })); setKind(item.kind); setLibrary(false);
        }}><small>{item.kind === 'question' ? '问题' : '规则'}</small> {item.prompt}</button>
        <Button size="small" aria-label="运行" disabled={disabled || (long && item.kind === 'review')}
          onClick={() => {
            setKind(item.kind); setPrompts(prev => ({ ...prev, [item.kind]: item.prompt }));
            void run(item.kind, item.prompt);
          }}>运行</Button>
        <Popconfirm title="移除这条常用提示？" okText="移除" cancelText="取消"
          onConfirm={() => manage('delete', item.guide_id)}>
          <Button type="text" aria-label="移除常用提示" size="small" icon={<DeleteOutlined />} />
        </Popconfirm>
      </div>)}
    </div>}
    {!library && <>
      {selected && <div className="wiki-guide-selected">
        <blockquote>{long ? '选区超过 1200 字，请缩小选区或取消引用。' : selected}</blockquote>
        <Button size="small" type="text" aria-label="取消引用" icon={<CloseOutlined />}
          onClick={() => { reset(); setUseSelection(false); }} />
      </div>}
      <div className="wiki-guide-prompt">
        <Input.TextArea aria-label={question ? '验证问题' : '核对要求'} value={prompt} maxLength={1000}
          autoSize={{ minRows: 2, maxRows: 7 }} variant="borderless" placeholder={issue || selected ? sample : messages[kind]}
          onChange={e => { reset(); setPrompts({ ...prompts, [kind]: e.target.value }); }}
          onKeyDown={e => {
            if (e.key === 'Enter' && (e.metaKey || e.ctrlKey) && !e.nativeEvent.isComposing && ready) {
              e.preventDefault(); void run();
            }
          }} />
        <footer><small>{scope}</small><Button type="primary" disabled={!ready} loading={busy}
          aria-label={question ? article ? '对比答案' : '试问' : '开始核对'} onClick={() => void run()}
          icon={!busy && <ArrowRightOutlined />} iconPlacement="end">
          {question ? article ? '对比答案' : '试问' : '开始核对'}</Button></footer>
      </div>
      {!text && !question && <button className="wiki-guide-example" type="button"
        onClick={() => setPrompts({ ...prompts, review: sample })}><PlusOutlined /> {sample}</button>}
      {busy && <p className="wiki-guide-busy" role="status">{question ? '正在按版本分别查证…' : '正在对照原文、版本和例外…'}</p>}
    </>}
    {error && <Alert showIcon type="error" title={error} />}
    {!library && preview && policy && <div className="wiki-guide-result" aria-live="polite">
      {!question && <div className="wiki-guide-policy">
        <b>本次按以下条件核对</b>
        <p>{policy.scope || '未限定对象'}
          {policy.relation === 'parallel' ? ' · 分别适用' : policy.relation === 'supersedes' ? ' · 按版本替代关系核对' : ''}
        </p>
        {policy.exceptions && <p>例外　{policy.exceptions}</p>}
        {(policy.from || policy.until) && <p>有效期　{policy.from || '不限'} 至 {policy.until || '不限'}</p>}
        {!policy.applicable && <Alert type="warning" title={'规则在 ' + policy.as_of + ' 不适用，请检查日期。本次仅供查看。'} />}
      </div>}
      {preview.published && <Answer answer={preview.published} title="已发布" />}
      <Answer answer={preview.result} title={preview.published ? '使用本篇草稿' : undefined} onArticle={onArticle} />
      {!!edit && onEdit && selected === edit.before && policy.applicable && <div className="wiki-guide-change">
        <b>建议改写 · 仅此一处</b>
        <del>{edit.before}</del><ins>{edit.after}</ins>
        <Button disabled={disabled} onClick={() => onEdit(edit.before, edit.after)}>应用到草稿</Button>
      </div>}
      {decision && onChoose && policy.applicable && <Button type="primary" disabled={disabled}
        onClick={() => onChoose(decision)}>预览影响 · {actions[decision.action]}
        {chosenSource && ' ' + (chosenSource.source_name || (chosenSource.manual ? '人工修改' : chosenSource.document_id))}</Button>}
      <footer>
        <details>
          <summary>检索范围 {preview.coverage.scanned} / {preview.coverage.available} 篇</summary>
          <p>检索正文和原文中的相关段落。未逐句审核全库。</p>
          <p>{preview.terms.join(' · ')}</p>
          <small>{preview.usage.model} · {preview.usage.tokens.toLocaleString()} tokens</small>
        </details>
        <Button size="small" type="text" icon={alreadySaved ? <CheckOutlined /> : <PlusOutlined />}
          aria-label={alreadySaved ? '已保存到常用' : question ? '保存验证问题' : '保存核对规则'}
          disabled={alreadySaved || saving} onClick={() => void manage('save')}>
          {alreadySaved ? '已保存到常用' : question ? '保存验证问题' : '保存核对规则'}
        </Button>
      </footer>
      <small>仅在点击运行时核对。保存提示不会修改百科或影响线上问答。</small>
    </div>}
  </div>;
}
