import React from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from 'antd';
import {
  DislikeFilled,
  DislikeOutlined,
  LikeFilled,
  LikeOutlined,
  LoadingOutlined,
} from '@ant-design/icons';
import type { SearchFeedbackType } from '@/types/knowledgeSearch';

// ── 反馈按钮组件（三态设计：idle / loading / selected） ─────────

export default function FeedbackButtons({
  activeVote,
  loading,
  onVote,
}: {
  activeVote: SearchFeedbackType | null;
  loading: SearchFeedbackType | null;
  onVote: (type: SearchFeedbackType) => void;
}) {
  const { t } = useTranslation();
  const isLikeLoading = loading === 'like';
  const isDislikeLoading = loading === 'dislike';
  const isLikeSelected = activeVote === 'like';
  const isDislikeSelected = activeVote === 'dislike';

  return (
    <div
      style={{
        marginTop: 14,
        paddingTop: 12,
        borderTop: '1px solid #e8edf5',
        display: 'flex',
        alignItems: 'center',
        gap: 10,
        fontSize: 13,
        color: 'var(--yx-text-muted)',
      }}
    >
      {/* 有帮助：只保留图标，文案交给 title / aria-label */}
      <Button
        disabled={!!loading}
        onClick={() => onVote('like')}
        title={t('knowledgeSearch.helpful')}
        aria-label={t('knowledgeSearch.helpful')}
        style={{
          display: 'inline-flex',
          alignItems: 'center',
          justifyContent: 'center',
          border: 'none',
          width: 28,
          height: 28,
          fontSize: 13,
          borderRadius: '50%',
          padding: 0,
          cursor: loading ? 'default' : 'pointer',
          lineHeight: '22px',
          fontWeight: isLikeSelected ? 600 : 400,
          color: isLikeSelected ? '#fff' : 'var(--yx-text-muted)',
          background: isLikeLoading ? '#bbf7d0' : isLikeSelected ? '#22c55e' : 'var(--yx-bg-muted)',
          boxShadow: isLikeSelected ? '0 1px 4px rgba(34,197,94,0.35)' : 'none',
          transition: 'all 0.25s ease',
          opacity: loading && !isLikeLoading ? 0.5 : 1,
        }}
        onMouseEnter={(e) => {
          if (!loading && !isLikeSelected) {
            e.currentTarget.style.background = '#dcfce7';
            e.currentTarget.style.color = '#16a34a';
          }
        }}
        onMouseLeave={(e) => {
          if (!loading && !isLikeSelected) {
            e.currentTarget.style.background = 'var(--yx-bg-muted)';
            e.currentTarget.style.color = 'var(--yx-text-muted)';
          }
        }}
      >
        {isLikeLoading ? (
          <LoadingOutlined style={{ fontSize: 14, color: '#16a34a' }} />
        ) : isLikeSelected ? (
          <LikeFilled style={{ fontSize: 14 }} />
        ) : (
          <LikeOutlined style={{ fontSize: 14 }} />
        )}
      </Button>

      {/* 无帮助 */}
      <Button
        disabled={!!loading}
        onClick={() => onVote('dislike')}
        title={t('knowledgeSearch.unhelpful')}
        aria-label={t('knowledgeSearch.unhelpful')}
        style={{
          display: 'inline-flex',
          alignItems: 'center',
          justifyContent: 'center',
          border: 'none',
          width: 28,
          height: 28,
          fontSize: 13,
          borderRadius: '50%',
          padding: 0,
          cursor: loading ? 'default' : 'pointer',
          lineHeight: '22px',
          fontWeight: isDislikeSelected ? 600 : 400,
          color: isDislikeSelected ? '#fff' : 'var(--yx-text-muted)',
          background: isDislikeLoading ? '#fecaca' : isDislikeSelected ? '#ef4444' : 'var(--yx-bg-muted)',
          boxShadow: isDislikeSelected ? '0 1px 4px rgba(239,68,68,0.35)' : 'none',
          transition: 'all 0.25s ease',
          opacity: loading && !isDislikeLoading ? 0.5 : 1,
        }}
        onMouseEnter={(e) => {
          if (!loading && !isDislikeSelected) {
            e.currentTarget.style.background = '#ffe4e6';
            e.currentTarget.style.color = '#e11d48';
          }
        }}
        onMouseLeave={(e) => {
          if (!loading && !isDislikeSelected) {
            e.currentTarget.style.background = 'var(--yx-bg-muted)';
            e.currentTarget.style.color = 'var(--yx-text-muted)';
          }
        }}
      >
        {isDislikeLoading ? (
          <LoadingOutlined style={{ fontSize: 14, color: '#e11d48' }} />
        ) : isDislikeSelected ? (
          <DislikeFilled style={{ fontSize: 14 }} />
        ) : (
          <DislikeOutlined style={{ fontSize: 14 }} />
        )}
      </Button>
    </div>
  );
}
