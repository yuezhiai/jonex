/** 新建页基础信息草稿：弹窗「精细化授权」跳转整页时通过路由 state 带入 */
export interface OpenApiKeyBasicDraft {
  name?: string;
  note?: string;
  expiry_type?: string;
  /** 自定义有效期的 ISO 时间字符串 */
  expiry_custom?: string | null;
}
