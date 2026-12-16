import { redirect } from 'react-router-dom';
import { isEmbedded } from '@jonex/shell-sdk';
import { ErrorPage, NotFound, loadableComponent } from '@jonex/shared-lib';

const BasicLayout = loadableComponent(() => import('@/components/BasicLayout'));
const HostedLayout = loadableComponent(() => import('@/components/HostedLayout'));
const Home = loadableComponent(() => import('@/pages/Home'));
const AdapterManagement = loadableComponent(() => import('@/pages/AdapterManagement'));
const BusinessMarketplace = loadableComponent(() => import('@/pages/BusinessMarketplace'));
const Skills = loadableComponent(() => import('@/pages/Skills'));
const TemplateDomains = loadableComponent(() => import('@/pages/TemplateDomains'));
const McpServiceDirectory = loadableComponent(() => import('@/pages/McpServiceDirectory'));
const OpenApiKeys = loadableComponent(() => import('@/pages/OpenApiKeys'));
const OpenApiKeyEditor = loadableComponent(() => import('@/pages/OpenApiKeys/editor'));
const OpenApiKeyDetail = loadableComponent(() => import('@/pages/OpenApiKeys/detail'));
const OpenApiDocs = loadableComponent(() => import('@/pages/OpenApiKeys/apiDocs'));
const TemplateScenarios = loadableComponent(() => import('@/pages/TemplateScenarios'));
const TemplateObjects = loadableComponent(() => import('@/pages/TemplateObjects'));
const TemplateRelations = loadableComponent(() => import('@/pages/TemplateRelations'));
const PromptTemplates = loadableComponent(() => import('@/pages/PromptTemplates'));

export function getRoutes(mode: 'standalone' | 'hosted' = 'standalone') {
  const inIframe = typeof window !== 'undefined' && window.parent !== window;
  const Layout = mode === 'hosted' || (isEmbedded() && inIframe) ? HostedLayout : BasicLayout;
  return [
    { path: '/', loader: () => redirect('/adapter-management') },
    {
      path: '',
      element: Layout,
      children: [
        { path: 'home', element: Home, title: 'navigation.ecosystemManagement' },
        {
          path: 'adapter-management',
          element: AdapterManagement,
          title: 'navigation.adapterManagement',
          menu: { icon: 'BlockOutlined', order: 1, permissionCode: 'adapter:read' },
        },
        {
          path: 'mcp-service-directory',
          element: McpServiceDirectory,
          title: 'navigation.mcpServiceDirectory',
          // MCP 相关端点后端已收严为仅管理员可调（2026-08-17 决策），菜单按 permissionCode 过滤避免无权用户看到入口后 403
          menu: { icon: 'ClusterOutlined', order: 2, permissionCode: 'mcp:service:view' },
        },
        {
          path: 'open-api-keys',
          element: OpenApiKeys,
          title: 'navigation.openApiKeys',
          menu: { icon: 'ApiOutlined', order: 3, permissionCode: 'openapi:key:view' },
        },
        // 创建/编辑与接入文档走整页，不进菜单；权限在页面内再校验一次
        {
          path: 'open-api-keys/new',
          element: OpenApiKeyEditor,
          title: 'navigation.openApiKeys',
        },
        {
          path: 'open-api-keys/api-docs',
          element: OpenApiDocs,
          title: 'navigation.openApiKeys',
        },
        {
          path: 'open-api-keys/:keyId',
          element: OpenApiKeyDetail,
          title: 'navigation.openApiKeys',
        },
        {
          path: 'open-api-keys/:keyId/edit',
          element: OpenApiKeyEditor,
          title: 'navigation.openApiKeys',
        },
        {
          path: 'business-marketplace',
          element: BusinessMarketplace,
          title: 'navigation.businessMarketplace',
          menu: { icon: 'ShopOutlined', order: 4 },
        },
        {
          path: 'skills',
          element: Skills,
          title: 'navigation.skills',
          menu: { icon: 'ThunderboltOutlined', order: 5, permissionCode: 'skill:read' },
        },
        {
          path: 'template-domains',
          element: TemplateDomains,
          title: 'navigation.templateDomains',
          menu: { icon: 'CopyOutlined', order: 6, permissionCode: 'template:read' },
        },
        // 领域模板场景不进侧栏（改由「领域模板」卡片进入）；路由保留，路由级 403 守卫随之取消
        { path: 'template-scenarios', element: TemplateScenarios, title: 'navigation.templateScenarios' },
        { path: 'template-objects', element: TemplateObjects, title: 'navigation.templateObjects' },
        { path: 'template-relations', element: TemplateRelations, title: 'navigation.templateRelations' },
        {
          path: 'prompt-templates',
          element: PromptTemplates,
          title: 'navigation.promptTemplates',
          menu: { icon: 'FileTextOutlined', order: 7, permissionCode: 'prompt:read' },
        },
      ],
    },
    // 权限守卫 redirect 目标：?page=403 显示 403（顶层无布局壳，与 404 视觉统一）
    { path: 'error', element: ErrorPage, title: 'error.403' },
    { path: '*', element: NotFound, title: '404' },
  ];
}
export default getRoutes('standalone');
