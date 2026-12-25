import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Drawer, Empty, Input, Pagination, Radio, Space, Spin, Tabs, Typography } from 'antd';
import { ArrowLeftOutlined, AuditOutlined } from '@ant-design/icons';
import {
  listReviews, previewDecision, publishDecision,
  type Decision, type ReviewItem, type ReviewPage, type ReviewPreview, type ReviewRequest, type ReviewState,
} from '@/api/wikiAuthoredEdit';
import './wikiConflictReview.scss';
import WikiGuidePanel from './WikiGuidePanel';

const categories: Record<ReviewState, string> = {
  open: '待处理', deferred: '已暂缓', article: '正文冲突', active: '已生效', history: '记录',
};
const actions: Record<string, string> = {
  source: '采用来源', human: '保留人工更正', replace: '自行更正', defer: '暂缓处理',
  follow: '恢复跟随来源', coexist: '按条件分别适用', independent: '各自独立',
  rule: '持续采用指定值', converged: '来源已追平',
};
const kinds = { sources: '来源差异', edit: '人工与来源', location: '位置或条件变化', article: '正文合并' };
const message = (err: unknown) => err instanceof Error ? err.message : '操作失败，请刷新重试';
const uniqueId = () => 'review_' + Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');

interface Props {
  kbId: string;
  titleFor?: (path: string) => string | undefined;
  revision?: string;
  disabled?: boolean;
  onArticle: (path: string, excerpt?: string) => void;
  onPublished: () => void;
}

export default function WikiConflictReview({ kbId, revision, disabled, onArticle, onPublished, titleFor }: Props) {
  const [open, setOpen] = useState(false);
  const [category, setCategory] = useState<ReviewState>('open');
  const [offset, setOffset] = useState(0);
  const [page, setPage] = useState<ReviewPage>();
  const [item, setItem] = useState<ReviewItem>();
  const [choice, setChoice] = useState<Decision>();
  const [checked, setChecked] = useState<{ request: ReviewRequest; preview: ReviewPreview }>();
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [refresh, setRefresh] = useState(0);
  const requestSequence = useRef(0);
  const impact = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (checked) impact.current?.scrollIntoView?.({ block: 'center' });
  }, [checked]);

  function reset(next?: ReviewItem) {
    setChoice(undefined);
    setChecked(undefined);
    setItem(next);
    setError('');
  }
  useEffect(() => {
    const n = ++requestSequence.current;
    reset();
    setLoading(true);
    listReviews(kbId, category, offset).then(data => {
      if (n !== requestSequence.current) return;
      setPage(data);
      if (offset && !data.items.length) setOffset(Math.max(0, offset - 20));
    }).catch(err => {
      if (n === requestSequence.current) { setPage(undefined); setError(message(err)); }
    }).finally(() => { if (n === requestSequence.current) setLoading(false); });
    return () => { ++requestSequence.current; };
  }, [kbId, revision, category, refresh, offset]);

  const status = page?.semantic_review;
  const pending = status?.state === 'checking';
  const incomplete = !!status?.truncated || !!status?.unchecked_rows?.length || status?.state === 'partial';
  const progress = pending ? '正在核对相关来源' : status?.state === 'unavailable' ? '暂时无法完成核对' :
    incomplete ? '仅完成部分核对' : status?.state === 'ready' ? '本轮核对完成' : '尚无深入核对记录';
  useEffect(() => {
    // Never replace a comparison while the editor is making a decision.
    if (!pending || item || loading || error || disabled) return;
    const timer = window.setTimeout(() => setRefresh(v => v + 1), open ? 2600 : 6000);
    return () => window.clearTimeout(timer);
  }, [pending, item, loading, error, disabled, open, refresh]);

  function choose(action: string, fields: Partial<Decision> = {}) {
    if (!item || busy) return;
    setChoice({ id: item.id, digest: item.digest, action, reason: choice?.reason, ...fields });
    setChecked(undefined);
    setError('');
  }
  const multiple = item?.kind === 'sources';
  const sourceCounter = item?.id.startsWith('semantic_') && item.evidence.some(e => e.manual === false);
  const bound = item?.evidence.some(e => e.bound);
  const historical = item?.evidence.some(e => e.historical);
  const hasManual = item?.evidence.some(e => typeof e.manual === 'string') && item.current !== '〔待核对〕';
  const valid = choice && (!['replace', 'rule'].includes(choice.action) || !!choice.value?.trim()) &&
    (choice.action !== 'coexist' || item?.evidence.every(e => choice.conditions?.[e.id!]?.trim()));
  async function confirm(proposal?: Decision) {
    const target = proposal || choice;
    if (!page || !item || !target || busy || (!proposal && !valid) ||
        item.id !== target.id || item.digest !== target.digest) return;
    if (proposal) {
      setChecked(undefined);
      setChoice(proposal);
    }
    const sequence = requestSequence.current;
    setBusy(true);
    setError('');
    try {
      if (!checked || proposal) {
        const request = { request_id: uniqueId(), base_revision: page.bundle_sha, decision: target };
        const preview = await previewDecision(kbId, request);
        if (sequence === requestSequence.current) {
          if (preview.bundle_sha !== page.bundle_sha) throw new Error('版本已变化，请刷新核对列表');
          setChecked({ request, preview });
        }
      } else {
        await publishDecision(kbId, checked.request);
        reset();
        setRefresh(x => x + 1);
        onPublished();
      }
    } catch (err) {
      setError(message(err));
    } finally { setBusy(false); }
  }

  const count = (page?.counts.open || 0) + (page?.counts.article || 0);
  return <>
    <Button size="small" icon={<AuditOutlined />} disabled={disabled}
      onClick={() => { setOpen(true); setRefresh(n => n + 1); }}>
      {count > 0 ? '待核对 ' + count : pending ? '核对中…' : status?.state === 'unavailable' || error ? '核对异常' : incomplete ? '部分核对' : '核对知识'}
    </Button>
    <Drawer open={open} title="知识核对" size="min(720px, 100vw)" closable={!busy} maskClosable={!busy}
      onClose={() => { if (!busy) { setOpen(false); reset(); } }} className="wiki-review">
      {error && <Alert showIcon type="error" title={error}
        action={<Button onClick={() => setRefresh(n => n + 1)}>刷新列表</Button>} />}
      {!item && open && page && <WikiGuidePanel key={kbId} kbId={kbId} revision={page.bundle_sha}
        disabled={busy || disabled} onArticle={(path, excerpt) => { setOpen(false); reset(); onArticle(path, excerpt); }} />}
      {!item && page && <div role="status" className="wiki-review-state">
        <span>{pending && <Spin size="small" />} {progress}</span>
        <Button type="link" size="small" disabled={loading} onClick={() => setRefresh(x => x + 1)}>刷新</Button>
      </div>}
      {loading && !page ? <Spin /> : !item ? <>
        <Tabs activeKey={category} onChange={key => { setCategory(key as ReviewState); setOffset(0); }}
          items={Object.entries(categories).map(([key, label]) => ({
            key, label: label + ' ' + (page?.counts[key as ReviewState] || 0),
          }))} />
        {page?.items.map((row, i) => <button type="button" className="wiki-review-row"
          key={row.id + i} onClick={() => reset(row)}>
          <span>{row.kind ? kinds[row.kind] : actions[row.action || ''] || row.action} · {row.actor ||
            (row.evidence.length + ' 处依据')}</span>
          <strong>{row.title}</strong>
          {row.time && <span>{new Date(row.time).toLocaleString()}</span>}
        </button>)}
        {page && !page.total && <Empty description={pending ? '核对仍在进行，稍后会自动刷新' :
          category === 'open' && (incomplete || status?.state === 'unavailable')
            ? '还不能确定所有说法是否一致。问答可能暂缓给出结论，建议对照来源补充适用对象、条件或时间。' : '本栏暂无记录'} />}
        {page && page.total > 20 && <Pagination current={offset / 20 + 1} total={page.total} pageSize={20}
          showSizeChanger={false} onChange={n => setOffset((n - 1) * 20)} />}
      </> : checked ? <div className="wiki-review-detail wiki-impact" ref={impact} role="status">
        <Button icon={<ArrowLeftOutlined />} disabled={busy} onClick={() => setChecked(undefined)}>返回修改</Button>
        <div>
          <small>发布前确认</small>
          <Typography.Title level={4}>{actions[checked.request.decision.action]} · {checked.preview.total} 处变动</Typography.Title>
          {checked.request.decision.reason && <p>{checked.request.decision.reason}</p>}
        </div>
        {checked.preview.changes.map((e, i) => <section key={i}>
          <b>{titleFor?.(e.path) || (e.path?.startsWith('sources/') ? '关联原文 · 有效内容' : '关联内容')}
            {e.coordinate && '　' + e.coordinate}</b>
          <del>{e.before || '空'}</del>
          <ins>{e.path?.startsWith('sources/') && /^[.!?。！？]$/.test(e.after) && e.before.startsWith(e.after)
            ? '移除追加内容，恢复原段落的句末标点' : e.after || '删除'}</ins>
        </section>)}
        {checked.preview.total > checked.preview.changes.length && <small>仅展示前 100 处</small>}
        <div>涉及 {checked.preview.articles.length} 篇正文。其他草稿和上传的原件保持不变。</div>
        <Button type="primary" loading={busy} disabled={!valid} onClick={() => void confirm()}>确认发布</Button>
      </div> : <div className="wiki-review-detail">
        <Button icon={<ArrowLeftOutlined />} disabled={busy} onClick={() => reset()}>返回列表</Button>
        <Typography.Title level={4}>{item.title}</Typography.Title>
        {page && !checked && (category === 'open' || category === 'deferred') &&
          <WikiGuidePanel key={kbId + '/' + item.id} kbId={kbId} revision={page.bundle_sha} disabled={busy || disabled}
            issue={item} state={category} onChoose={next => void confirm(next)} />}
        {category === 'active' && multiple && item.current && <p>当前生效　<strong>{item.current}</strong></p>}
        {item.actor && <span>操作人 {item.actor} · {actions[item.action || ''] || item.action}</span>}
        {item.reason && <p>{item.reason}</p>}
        {item.value && <p>决定内容　{item.value}</p>}
        {item.message && <Alert type="warning" title={item.message} />}
        {bound && <Alert type="warning" title="请先在已生效中核对关联更正。" />}
        {item.basis !== undefined && <dl>
          <dt>原依据</dt><dd>{item.basis || '空'}</dd>
          <dt>人工修改</dt><dd>{item.current || '删除'}</dd>
          <dt>本次来源</dt><dd>{item.incoming ?? '无法唯一定位'}</dd>
        </dl>}
        {multiple && category !== 'active' && <Alert type="info" title="未采用的争议值暂不用于回答。请核对适用时间、单位和对象。" />}
        {item.evidence.map((e, i) => <div className="wiki-review-proof" key={i}>
          <small>来源 {i + 1}　{e.historical ? '上一版 · ' : ''}
            {e.manual === true ? titleFor?.(e.source_path || '') || '人工修改' : e.source_name || e.document_id}
            　{e.sheet_name} {e.coordinate || (e.start != null ? '位置 ' + e.start : '')}</small>
          <p>{e.left?.split('\n').pop()}<mark>{e.original}</mark>{e.right?.split('\n')[0]}</p>
          {typeof e.manual === 'string' && <p>人工更正　<strong>{e.manual}</strong></p>}
          {e.manual === true && e.source_path && <Button size="small" type="link" onClick={() => {
            setOpen(false); reset(); onArticle(e.source_path!);
          }}>在正文补充条件</Button>}
          {multiple && !bound && category !== 'active' && <Radio checked={choice?.evidence_id === e.id}
            disabled={busy} onChange={() => choose('source', { evidence_id: e.id })}>{e.manual === true ? '采用人工说法' : '采用来源'} {i + 1}</Radio>}
          {choice?.action === 'coexist' && <Input aria-label={'来源条件 ' + (i + 1)} maxLength={160}
            disabled={busy} placeholder="填写该来源的适用条件" value={choice.conditions?.[e.id!]}
            onChange={ev => choose('coexist', { conditions: { ...choice.conditions, [e.id!]: ev.target.value } })} />}
        </div>)}
        {category === 'article' && <Button type="primary" onClick={() => {
          setOpen(false); reset(); onArticle(item.path!);
        }}>打开正文核对</Button>}
        {category !== 'history' && category !== 'article' && <>
          <Radio.Group value={choice?.evidence_id ? '' : choice?.action} disabled={busy}
            onChange={e => choose(e.target.value)}>
            <Space orientation="vertical">
              {(category === 'active' ? ['follow'] : bound ? ['defer'] :
                item.kind === 'location' ? ['follow', 'defer'] :
                historical ? ['replace','defer'] :
                multiple ? [...(hasManual ? ['human'] : []),'replace',...(sourceCounter ? [] : ['coexist']),'independent','defer'] :
                  ['human','source','replace','rule','defer']).map(a =>
                <Radio key={a} value={a}>{multiple && a === 'follow' ? '撤销本次决定，重新核对' : actions[a]}</Radio>)}
            </Space>
          </Radio.Group>
          {choice && ['replace','rule'].includes(choice.action) && <Input.TextArea disabled={busy} maxLength={32768}
            placeholder="填写完整的更正值，保留必要单位" value={choice.value}
            onChange={e => choose(choice.action, { ...choice, value: e.target.value })} />}
          {choice && <Input.TextArea placeholder="处理理由（可选）" disabled={busy} maxLength={1000}
            value={choice.reason} onChange={e => choose(choice.action, { ...choice, reason: e.target.value })} />}
          <Button type="primary" loading={busy} disabled={!valid} onClick={() => void confirm()}>
            预览影响
          </Button>
        </>}
      </div>}
    </Drawer>
  </>;
}
