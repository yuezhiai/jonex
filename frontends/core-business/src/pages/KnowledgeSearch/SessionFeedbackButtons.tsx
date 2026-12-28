import React from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Input, Popconfirm, Radio } from 'antd';
import {
  DislikeFilled,
  DislikeOutlined,
  LikeFilled,
  LikeOutlined,
  LoadingOutlined,
} from '@ant-design/icons';
import type { FeedbackReason, SearchFeedbackType } from '@/types/knowledgeSearch';
import TokenUsage from './TokenUsage';

// ── 反馈按钮 ──
const FEEDBACK_REASONS: FeedbackReason[] = [
  'inaccurate',
  'not_answered',
  'incomplete',
  'wrong_reference',
  'missing_knowledge',
  'other',
];

export default function FeedbackButtons({
  activeVote,
  loading,
  onVote,
  dislikeOpen,
  voteReason,
  voteComment,
  onDislikeOpenChange,
  onVoteReasonChange,
  onVoteCommentChange,
  onDislikeConfirm,
  totalTokens,
}: {
  activeVote: SearchFeedbackType | null;
  loading: SearchFeedbackType | null;
  onVote: (type: SearchFeedbackType) => void;
  dislikeOpen: boolean;
  voteReason: FeedbackReason | null;
  voteComment: string;
  onDislikeOpenChange: (open: boolean) => void;
  onVoteReasonChange: (reason: FeedbackReason) => void;
  onVoteCommentChange: (comment: string) => void;
  onDislikeConfirm: () => void;
  /** 本次检索 Token 用量；与按钮同一行展示，无值时不渲染 */
  totalTokens?: number | null;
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

      {/* 无帮助：点踩原因 + 备注走 Popconfirm（按钮下方弹出） */}
      <Popconfirm
        open={dislikeOpen}
        onOpenChange={onDislikeOpenChange}
        placement="bottom"
        icon={null}
        title={t('knowledgeSearch.feedbackReasonTitle')}
        description={
          <div style={{ width: 300 }}>
            <div style={{ marginBottom: 8, fontSize: 13, fontWeight: 600, color: 'var(--yx-text-body)' }}>
              {t('knowledgeSearch.feedbackReasonLabel')}
            </div>
            <Radio.Group
              value={voteReason}
              onChange={(e) => onVoteReasonChange(e.target.value)}
              style={{ display: 'grid', gridTemplateColumns: 'repeat(2, 1fr)', gap: 8 }}
            >
              {FEEDBACK_REASONS.map((reason) => (
                <Radio key={reason} value={reason} style={{ fontSize: 13, color: '#475569' }}>
                  {t(`knowledgeSearch.feedbackReason_${reason}`)}
                </Radio>
              ))}
            </Radio.Group>
            <div style={{ marginTop: 14, marginBottom: 6, fontSize: 13, fontWeight: 600, color: 'var(--yx-text-body)' }}>
              {t('knowledgeSearch.feedbackCommentLabel')}
            </div>
            <Input.TextArea
              value={voteComment}
              onChange={(e) => onVoteCommentChange(e.target.value)}
              maxLength={300}
              rows={3}
              placeholder={t('knowledgeSearch.feedbackCommentPlaceholder')}
            />
          </div>
        }
        okText={t('knowledgeSearch.feedbackSubmit')}
        cancelText={t('common.cancel')}
        okButtonProps={{ loading: isDislikeLoading }}
        onConfirm={onDislikeConfirm}
      >
        <Button
          disabled={!!loading}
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
      </Popconfirm>
      {/* 本次检索 Token 用量：与有帮助 / 无帮助并列同一行；无值时不渲染 */}
      <TokenUsage totalTokens={totalTokens} />
    </div>
  );
}
