import React from 'react';
import { Image, Spin } from 'antd';
import type { KnowledgeReference } from '@/types/knowledgeSearch';
import { getDocumentViewTicket } from '@/api/domainKnowledge';
import { buildDocumentAssetProxyUrl } from '@/utils/documentUrls';

// ── [jonex] §image-refs P3-2: 图片资产（answer 图片条 / 卡片缩略图共用） ──
export interface ImageAsset {
  docId: string;
  imageIdx?: number | null;
  assetId?: string | null;
  usage?: 'illustration' | 'visual_evidence' | null;
  visualReadId?: string | null;
  assetUrl: string;
  /** 资产扩展名（检索侧 `asset_ext`；同源代理 URL 用它派生对象键） */
  assetExt?: string | null;
  pageNo?: number | null;
  description?: string;
}

/** 从引用集合提取图片资产：筛 locations[].type === 'image' 且 asset_url
 *  非空，按 (doc_id, image_idx) 去重；描述文本剥「图片描述：」前缀。
 *  与答案同源（_rag_platform_answer 的 references 与 prompt 同源，见
 *  image-reference-chain-execution-plan.md P3 设计决策）。 */
export function collectImageAssets(references?: KnowledgeReference[] | null): ImageAsset[] {
  const seen = new Set<string>();
  const out: ImageAsset[] = [];
  for (const ref of references || []) {
    for (const loc of ref.locations || []) {
      if (loc.type !== 'image' || !loc.asset_url || !loc.asset_id && loc.image_idx == null) continue;
      const key = `${ref.kb_id}:${ref.doc_id}:` + (loc.asset_id ? `${loc.bundle_sha}:${loc.asset_id}` : String(loc.image_idx));
      if (seen.has(key)) continue;
      seen.add(key);
      out.push({
        docId: ref.doc_id,
        imageIdx: loc.image_idx,
        assetId: loc.asset_id,
        usage: loc.usage,
        visualReadId: loc.visual_read_id,
        assetUrl: loc.asset_url,
        assetExt: loc.asset_ext,
        pageNo: loc.page_no,
        description: (loc.text || '').replace(/^图片描述：/, '').trim(),
      });
    }
  }
  return out;
}

// ── [jonex] §image-refs P3-2: 单张图片资产缩略图（loading 骨架 / 失败降级 / 页码角标） ──
/** 同源代理视图票据缓存（按 doc 去重；票据 300s，提前 30s 过期）。 */
const _viewTokenCache = new Map<string, { token: string; exp: number }>();

async function resolveViewToken(docId: string): Promise<string> {
  const now = Date.now();
  const hit = _viewTokenCache.get(docId);
  if (hit && hit.exp > now) return hit.token;
  const { url, expiresIn } = await getDocumentViewTicket(docId);
  const token = new URL(url, window.location.origin).searchParams.get('token') || '';
  _viewTokenCache.set(docId, {
    token,
    exp: now + Math.max(30, (expiresIn || 300) - 30) * 1000,
  });
  return token;
}

export default function ImageAssetThumb({
  asset,
  compact = false,
  t,
}: {
  asset: ImageAsset;
  compact?: boolean;
  t: (key: string, opts?: any) => string;
}) {
  const [failed, setFailed] = React.useState(false);
  // ⚠️ asset_url 是预签名直链，签的是对象存储的部署内域名（如 minio:9000），
  // 浏览器解析不了 → 相关图片全挂。有短时票据就改走同源代理（2026-10-22 真机）。
  const [src, setSrc] = React.useState(asset.assetUrl);
  React.useEffect(() => {
    let alive = true;
    setFailed(false);
    const imageIdx = asset.imageIdx;
    if (asset.assetId || !asset.docId || imageIdx == null) {
      setSrc(asset.assetUrl);
      return undefined;
    }
    resolveViewToken(asset.docId)
      .then((token) => {
        if (!alive) return;
        setSrc(token
          ? buildDocumentAssetProxyUrl(asset.docId, token, imageIdx, asset.assetExt)
          : asset.assetUrl);
      })
      .catch(() => {
        if (alive) setSrc(asset.assetUrl);
      });
    return () => {
      alive = false;
    };
  }, [asset.docId, asset.imageIdx, asset.assetId, asset.assetExt, asset.assetUrl]);
  const size = compact ? 72 : 96;
  return (
    <div
      style={{
        width: size,
        flexShrink: 0,
        border: '1px solid #e8edf5',
        borderRadius: 8,
        overflow: 'hidden',
        background: '#fff',
      }}
      title={asset.description || undefined}
    >
      <div
        style={{
          width: size,
          height: size,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          position: 'relative',
        }}
      >
        {/* [jonex] 预览走 antd 灯箱（内部就是 <img>），不走 window.open：
            asset_url 是对象存储直链，浏览器可能按 Content-Type 判成下载 */}
        {failed ? (
          <div style={{ fontSize: 11, color: 'var(--yx-text-muted)', textAlign: 'center', padding: '0 6px', lineHeight: 1.5 }}>
            {t('knowledgeSearch.imageLoadFailed')}
          </div>
        ) : (
          <Image
            src={src}
            alt={asset.description || `img_${asset.imageIdx}`}
            width={size}
            height={size}
            style={{ objectFit: 'cover' }}
            placeholder={<Spin size="small" />}
            onError={() => setFailed(true)}
          />
        )}
        {!failed && asset.pageNo != null && (
          <span
            style={{
              position: 'absolute',
              bottom: 3,
              right: 3,
              fontSize: 10,
              color: '#fff',
              background: 'rgba(15,23,42,0.55)',
              borderRadius: 3,
              padding: '0 4px',
              lineHeight: 1.6,
              // 角标压在图上，别把点击从灯箱触发器手里截走
              pointerEvents: 'none',
            }}
          >
            {/* [jonex] 图片引用准确性修复：page_no 全链路 0-based（MinerU page_idx
                原样透传），展示层 +1 对齐用户认知的 PDF 真实页码 */}
            {t('knowledgeSearch.imagePage', { page: asset.pageNo + 1 })}
          </span>
        )}
      </div>
    </div>
  );
}
