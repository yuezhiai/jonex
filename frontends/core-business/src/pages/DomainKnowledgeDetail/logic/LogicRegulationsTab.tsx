import { useCallback, useEffect, useState } from 'react';
import {
  Alert, Button, Card, Descriptions, Drawer, Dropdown, Input, InputNumber, List, Modal, Popconfirm, Segmented, Select, Space, Spin, Switch, Table, Tag, Tooltip, Typography, Upload, message,
} from 'antd';
import {
  FileAddOutlined,
  ReloadOutlined,
  SendOutlined,
  FilePdfOutlined,
  FileTextOutlined,
  FileWordOutlined,
  FolderOpenOutlined,
  FolderOutlined,
  DownOutlined,
  RightOutlined,
  PlusOutlined,
  SearchOutlined,
  UploadOutlined,
  CheckCircleOutlined,
  ExperimentOutlined,
} from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import LogicRuleDetailDrawer from './LogicRuleDetailDrawer';
import { ExtractRegulationDrawer, ImportRegulationModal, RegulationWizardModal, RulesDrawer } from './LogicRegulationDialogs';
import {
  deleteLogicRegulation,
  createLogicRule,
  importLogicDomainPackage,
  getLogicRegulationContent,
  listLogicRules,
  cleanLogicRuleEvidence,
  revertLogicRegulationToDraft,
  fillLogicRuleSamples,
  checkLogicRegulationPublishable,
  persistRegulationPreview,
  startRegulationPreview,
  getRegulationPreview,
  retryRegulationPreview,
  type LogicPreviewJob,
  suggestLogicRuleSamples,
  updateLogicRuleSettings,
  deleteLogicRule,
  type LogicRuleSampleSuggestion,
  reExtractLogicRegulation,
  type LogicRegulationContent,
  type LogicRegulationPreview,
  type LogicFlatRule,
  uploadLogicRegulation,
  uploadRegulationFile,
  waitForDocumentReady,
  extractLogicRegulationDraft,
  getLogicDomainBinding,
  getLogicKbRuleset,
  setLogicRegulationFolder,
  setLogicRuleSelection,
  type LogicKbRuleset,
  type LogicRuleConflict,
  getLogicRegulation,
  type LogicDomainBinding,
  importLogicRegulation,
  listLogicRegulations,
  publishLogicRegulation,
  setLogicRuleSamples,
  submitLogicRegulationReview,
  type LogicExtractionResult,
  type LogicRegulation,
  type LogicRuleDetail,
} from '@/api/logicEngine';

interface Props {
  kbId: string;
  canWrite?: boolean;
}

const STATUS_COLOR: Record<string, string> = {
  draft: 'default',
  reviewed: 'processing',
  published: 'success',
};

const errorText = (err: unknown): string => (err instanceof Error ? err.message : String(err));

/** 门禁问题（后端 publishable/发布 dry-run 的 issues 形状） */
type GateIssue = { code: string; ruleId?: string; message: string };

/** 手工填的样例值来自 Input（都是字符串）：能解析成数字/布尔的就转过去，否则留字符串 */
function coerceValue(raw: string): unknown {
  const text = raw.trim();
  if (text === 'true') return true;
  if (text === 'false') return false;
  if (text !== '' && !Number.isNaN(Number(text))) return Number(text);
  return text;
}

export default function LogicRegulationsTab({ kbId, canWrite = false }: Props) {
  const { t } = useTranslation();
  const [items, setItems] = useState<LogicRegulation[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);

  const [importOpen, setImportOpen] = useState(false);
  const [importName, setImportName] = useState('');
  const [importScope, setImportScope] = useState('');
  const [importYaml, setImportYaml] = useState('');
  const [importing, setImporting] = useState(false);

  const [extractOpen, setExtractOpen] = useState(false);
  const [extractScope, setExtractScope] = useState('');
  const [extractText, setExtractText] = useState('');
  const [extracting, setExtracting] = useState(false);
  const [uploading, setUploading] = useState(false);

  // 领域包：新接一个领域时，第一步是「装包 + 绑定」，以前只能命令行
  const [activeView, setActiveView] = useState<'files' | 'rules'>('files');
  const [kbRuleset, setKbRuleset] = useState<LogicKbRuleset | null>(null);
  // 冲突全部裁决后这张表默认收起：它是「多来源」的事实记录 + 改判入口，不是待办
  const [conflictOpen, setConflictOpen] = useState(false);
  // 「完成态仍可下拉」会被读成「还没完成」，所以裁决列默认只读，点「改判」才可改
  const [conflictEditing, setConflictEditing] = useState(false);
  // 门禁明细：只弹一个「未通过」的 toast 等于没说 —— 把每条规则的问题列出来
  const [gateOpen, setGateOpen] = useState(false);
  const [gateTarget, setGateTarget] = useState<LogicRegulation | null>(null);
  const [gateIssues, setGateIssues] = useState<GateIssue[]>([]);
  const [gateBusy, setGateBusy] = useState(false);

  const handleSelectRuleSource = async (ruleId: string, regulationId: string) => {
    try {
      await setLogicRuleSelection(kbId, ruleId, regulationId);
      message.success(t('logicRegulation.conflictDecided', { rule: ruleId }));
      await loadKbRuleset();
    } catch (err) {
      setError(errorText(err));
    }
  };

  const loadKbRuleset = useCallback(async () => {
    try {
      setKbRuleset(await getLogicKbRuleset(kbId));
    } catch {
      setKbRuleset(null);
    }
  }, [kbId]);
  // 导入向导：选文件 → 预览（persist=false）→ 确认落库（persist=true）
  const [wizardOpen, setWizardOpen] = useState(false);
  const [wizardStep, setWizardStep] = useState(0);
  const [wizardFile, setWizardFile] = useState<File | null>(null);
  const [wizardPreview, setWizardPreview] = useState<LogicRegulationPreview | null>(null);
  const [wizardBusy, setWizardBusy] = useState(false);
  const [wizardToken, setWizardToken] = useState<string>("");
  const [wizardJob, setWizardJob] = useState<LogicPreviewJob | null>(null);

  const startWizard = () => {
    setWizardOpen(true);
    setWizardStep(0);
    setWizardFile(null);
    setWizardPreview(null);
    setWizardToken("");
    setWizardJob(null);
  };

  /** 轮询预览作业直到结束（解析 → 抽取），把进度写进 wizardJob 供界面展示 */
  const pollPreview = async (token: string) => {
    const deadline = Date.now() + 10 * 60 * 1000;
    while (Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 2500));
      const job = await getRegulationPreview(kbId, token);
      setWizardJob(job);
      if (job.status === 'succeeded') {
        setWizardPreview({
          previewToken: job.previewToken,
          ruleCount: job.ruleCount,
          qualityScore: job.qualityScore ?? 0,
          fileName: job.fileName,
          fileSize: job.fileSize,
          contentHash: job.contentHash,
          stats: job.stats,
          issues: job.issues,
        });
        setWizardStep(2);
        return;
      }
      if (job.status === 'failed') return;
    }
  };

  const handleWizardPick = async (file: File) => {
    if (!packageScope) {
      message.warning(t('logicRegulation.packageRequired'));
      return;
    }
    setWizardFile(file);
    setWizardBusy(true);
    setWizardJob(null);
    try {
      const started = await startRegulationPreview({
        knowledgeBaseId: kbId,
        scope: packageScope,
        file,
      });
      setWizardToken(started.previewToken);
      setWizardStep(1);
      await pollPreview(started.previewToken);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setWizardBusy(false);
    }
  };

  const handleWizardRetry = async () => {
    if (!wizardToken) return;
    setWizardBusy(true);
    try {
      await retryRegulationPreview(kbId, wizardToken);
      setWizardJob(null);
      await pollPreview(wizardToken);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setWizardBusy(false);
    }
  };

  const handleWizardConfirm = async () => {
    // 有预览令牌就直接落库（不重跑解析+抽取）；没有才回退到再传一次文件
    if (wizardPreview?.previewToken) {
      setWizardBusy(true);
      try {
        const regulation = await persistRegulationPreview(kbId, wizardPreview.previewToken);
        message.success(t('logicRegulation.regulationUploaded', {
          rules: regulation.ruleCount ?? 0,
          score: regulation.qualityScore ?? 0,
        }));
        setWizardOpen(false);
        await load();
      } catch (err) {
        setError(errorText(err));
      } finally {
        setWizardBusy(false);
      }
      return;
    }
    if (!wizardFile) return;
    setWizardBusy(true);
    try {
      const { regulation } = await uploadLogicRegulation({
        knowledgeBaseId: kbId,
        scope: packageScope,
        file: wizardFile,
        persist: true,
      });
      message.success(t('logicRegulation.regulationUploaded', {
        rules: regulation.ruleCount ?? 0,
        score: regulation.qualityScore ?? 0,
      }));
      setWizardOpen(false);
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setWizardBusy(false);
    }
  };

  const [contentOpen, setContentOpen] = useState(false);
  const [content, setContent] = useState<LogicRegulationContent | null>(null);
  const [detailRulesOpen, setDetailRulesOpen] = useState(false);
  const [detailRules, setDetailRules] = useState<LogicRuleDetail[]>([]);
  // 抽屉里几十条规则，找一条只能靠肉眼扫 —— 关键字（ID/标题）+ 结论两个维度筛
  const [detailRuleKeyword, setDetailRuleKeyword] = useState('');
  const [detailRuleAction, setDetailRuleAction] = useState<string>('');
  const [detailRegulation, setDetailRegulation] = useState<LogicRegulation | null>(null);

  // 手工补样例：一键补不了的规则，列出原因 + 预填建议值让人改
  const [manualOpen, setManualOpen] = useState(false);
  const [manualTarget, setManualTarget] = useState<LogicRegulation | null>(null);
  const [manualPending, setManualPending] = useState<LogicRuleSampleSuggestion[]>([]);
  const [manualDraft, setManualDraft] = useState<Record<string, { expected: string; facts: { path: string; value: string }[] }>>({});
  const [manualBusy, setManualBusy] = useState(false);

  const openManualSamples = async (row: LogicRegulation) => {
    setManualTarget(row);
    setManualOpen(true);
    setManualPending([]);
    setManualDraft({});
    setManualBusy(true);
    try {
      const data = await suggestLogicRuleSamples(row.id);
      setManualPending(data.pending);
      const draft: Record<string, { expected: string; facts: { path: string; value: string }[] }> = {};
      for (const item of data.pending) {
        // 建议值可能为空（这类规则只有 checkFacts）—— 那就按 checkFacts 预填空值行，
        // 让人自己填一组能让规则成立的取值。样例 = 事实取值 + 期望结论。
        const fromSuggestion = item.suggestionFacts.map((fact) => ({
          path: fact.path,
          value: String(fact.value ?? ''),
        }));
        const rows = fromSuggestion.length
          ? fromSuggestion
          : item.checkFacts.map((path) => ({ path, value: '' }));
        draft[item.ruleId] = {
          expected: item.suggestionVerdict === 'pass' ? 'pass' : 'fail',
          facts: rows,
        };
      }
      setManualDraft(draft);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setManualBusy(false);
    }
  };

  const saveManualSamples = async (ruleId: string) => {
    if (!manualTarget) return;
    const draft = manualDraft[ruleId];
    if (!draft) return;
    setManualBusy(true);
    try {
      await setLogicRuleSamples(manualTarget.id, ruleId, [
        {
          expected: draft.expected,
          facts: draft.facts
            .filter((fact) => fact.path)
            .map((fact) => ({ path: fact.path, value: coerceValue(fact.value) })),
        },
      ]);
      message.success(t('logicRegulation.manualSaved', { rule: ruleId }));
      setManualPending((prev) => prev.filter((item) => item.ruleId !== ruleId));
      await load();
    } catch (err) {
      // 求值不一致是这条样例自己的问题，用 toast 报在按钮旁边；
      // 落到页面级 error 会被抽屉挡住，看起来像"点了没反应"。
      message.error(errorText(err));
    } finally {
      setManualBusy(false);
    }
  };

  // 规则局部编辑（草稿）：只改 action / missing_fact / enabled
  const [editRule, setEditRule] = useState<LogicRuleDetail | null>(null);
  // 规则所属规制：抽屉表格与右侧速览表共用同一个编辑弹窗，两处入口都要能定位到规制
  const [editRuleRegulationId, setEditRuleRegulationId] = useState<string>('');
  const [editAction, setEditAction] = useState<string>('pass');
  const [editMissing, setEditMissing] = useState<string>('manual_review');
  const [editEnabled, setEditEnabled] = useState<boolean>(true);
  // 运行时门槛：0 表示不设门槛（历史规则都是 0），新抽取规则默认 0.6
  const [editMinConfidence, setEditMinConfidence] = useState<number>(0);
  const [editBusy, setEditBusy] = useState(false);

  const openEditRule = (rule: LogicRuleDetail, regulationId?: string) => {
    setEditRule(rule);
    setEditRuleRegulationId(regulationId || detailRegulation?.id || '');
    // 三个字段都必须回填库里的值：写死默认值会让"确定"顺手改掉你没碰的字段
    // （事实缺失时被强制成 manual_review、已停用的规则被重新启用）
    setEditAction(rule.action || 'pass');
    setEditMissing(rule.missingFact || 'manual_review');
    setEditEnabled(rule.enabled !== false);
    setEditMinConfidence(rule.minimumConfidence ?? 0);
  };

  const saveEditRule = async () => {
    const regulationId = editRuleRegulationId || detailRegulation?.id || '';
    if (!editRule || !regulationId) return;
    setEditBusy(true);
    try {
      await updateLogicRuleSettings(regulationId, editRule.id, {
        action: editAction,
        missingFact: editMissing,
        enabled: editEnabled,
        minimumConfidence: editMinConfidence,
      });
      message.success(t('logicRegulation.ruleUpdated', { rule: editRule.id }));
      setEditRule(null);
      const detail = await getLogicRegulation(regulationId);
      setDetailRules(detail.rules);
      if (selectedRegulationId === regulationId) setSelectedRules(detail.rules);
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setEditBusy(false);
    }
  };

  const handleDeleteRule = async (regulationId: string, rule: { id: string }) => {
    setEditBusy(true);
    try {
      await deleteLogicRule(regulationId, rule.id);
      message.success(t('logicRegulation.ruleDeleted', { rule: rule.id }));
      const detail = await getLogicRegulation(regulationId);
      setDetailRules(detail.rules);
      if (selectedRegulationId === regulationId) setSelectedRules(detail.rules);
      await load();
    } catch (err) {
      message.error(errorText(err));
    } finally {
      setEditBusy(false);
    }
  };

  // 新增规则（草稿）：只在「全部规则」视图下给入口
  const [createRuleOpen, setCreateRuleOpen] = useState(false);
  const [createRuleRegulationId, setCreateRuleRegulationId] = useState('');
  const [createRuleId, setCreateRuleId] = useState('');
  const [createRuleTitle, setCreateRuleTitle] = useState('');
  const [createRuleAction, setCreateRuleAction] = useState('reject');
  const [createRuleMissing, setCreateRuleMissing] = useState('manual_review');
  const [createRulePredicate, setCreateRulePredicate] = useState('exists');
  const [createRuleFact, setCreateRuleFact] = useState('');
  const [createRuleLiteral, setCreateRuleLiteral] = useState('');
  const [createRuleMinConfidence, setCreateRuleMinConfidence] = useState(0);
  const [createRuleBusy, setCreateRuleBusy] = useState(false);

  const openCreateRuleModal = () => {
    const firstDraft = items.find((item) => item.status === 'draft');
    if (!firstDraft) {
      message.warning(t('logicRegulation.createRuleNoDraft'));
      return;
    }
    setCreateRuleRegulationId(firstDraft.id);
    setCreateRuleId('');
    setCreateRuleTitle('');
    setCreateRuleAction('reject');
    setCreateRuleMissing('manual_review');
    setCreateRulePredicate('exists');
    setCreateRuleFact('');
    setCreateRuleLiteral('');
    setCreateRuleMinConfidence(0);
    setCreateRuleOpen(true);
  };

  const submitCreateRule = async () => {
    const fact = createRuleFact.trim();
    const ruleId = createRuleId.trim();
    if (!createRuleRegulationId || !ruleId || !fact) {
      message.warning(t('logicRegulation.createRuleRequired'));
      return;
    }
    const unary = createRulePredicate === 'exists' || createRulePredicate === 'missing';
    const args: Record<string, unknown>[] = [{ fact }];
    if (!unary) {
      const raw = createRuleLiteral.trim();
      if (!raw) {
        message.warning(t('logicRegulation.createRuleLiteralRequired'));
        return;
      }
      let literal: unknown = raw;
      if (raw === 'true') literal = true;
      else if (raw === 'false') literal = false;
      else if (!Number.isNaN(Number(raw))) literal = Number(raw);
      args.push({ literal });
    }
    setCreateRuleBusy(true);
    try {
      await createLogicRule(createRuleRegulationId, {
        id: ruleId,
        title: createRuleTitle.trim() || ruleId,
        action: createRuleAction,
        missing_fact: createRuleMissing,
        enabled: true,
        minimum_confidence: Number(createRuleMinConfidence) || 0,
        check: { predicate: createRulePredicate, args },
        evidence: [fact],
      });
      message.success(t('logicRegulation.ruleCreated', { rule: ruleId }));
      setCreateRuleOpen(false);
      await load();
      await loadRules(ruleAction);
    } catch (err) {
      message.error(errorText(err));
    } finally {
      setCreateRuleBusy(false);
    }
  };

  // 全部规则表里点规则 ID → 取该规则详情并打开详情抽屉（与右侧表同一个抽屉）
  const openRuleDetailFromFlat = async (row: LogicFlatRule) => {
    try {
      const detail = await getLogicRegulation(row.regulationId);
      const rule = (detail.rules ?? []).find((item) => item.id === row.ruleId);
      if (!rule) {
        message.warning(t('logicRegulation.ruleNotFound', { rule: row.ruleId }));
        return;
      }
      setRuleDetailReg({ name: row.regulationName, status: row.regulationStatus });
      setRuleDetail(rule);
      setRuleDetailOpen(true);
    } catch (err) {
      message.error(errorText(err));
    }
  };

  // 全部规则表里点「编辑」→ 先取规则详情（与详情抽屉/右侧表共用同一个编辑弹窗）
  const openEditRuleFromFlat = async (row: LogicFlatRule) => {
    try {
      const detail = await getLogicRegulation(row.regulationId);
      const rule = (detail.rules ?? []).find((item) => item.id === row.ruleId);
      if (!rule) {
        message.warning(t('logicRegulation.ruleNotFound', { rule: row.ruleId }));
        return;
      }
      openEditRule(rule, row.regulationId);
    } catch (err) {
      message.error(errorText(err));
    }
  };

  const handleRevertToDraft = (row: LogicRegulation) => {
    Modal.confirm({
      title: t('logicRegulation.revertConfirmTitle'),
      content: t('logicRegulation.revertConfirmBody'),
      okText: t('common.ok'),
      cancelText: t('common.cancel'),
      onOk: async () => {
        setBusyId(row.id);
        try {
          await revertLogicRegulationToDraft(row.id);
          message.success(t('logicRegulation.revertDone'));
          await load();
        } catch (err) {
          setError(errorText(err));
        } finally {
          setBusyId(null);
        }
      },
    });
  };

  const handleCleanEvidence = async (row: LogicRegulation) => {
    setBusyId(row.id);
    try {
      const result = await cleanLogicRuleEvidence(row.id);
      if (!result.removed.length) {
        message.info(t('logicRegulation.cleanEvidenceNone'));
      } else {
        message.success(t('logicRegulation.cleanEvidenceDone', { count: result.removed.length }));
      }
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  const handleAutofillSamples = async (row: LogicRegulation) => {
    setBusyId(row.id);
    try {
      const result = await fillLogicRuleSamples(row.id);
      message.success(t('logicRegulation.autofillDone', {
        filled: result.filled.length,
        skipped: result.skipped.length,
      }));
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  const openContent = async (row: LogicRegulation) => {
    setContentOpen(true);
    setContent(null);
    try {
      setContent(await getLogicRegulationContent(row.id));
    } catch (err) {
      setError(errorText(err));
    }
  };

  /** 右侧展示某份规制的规则（点左侧文件触发；再点"全部规制文件"回到文件列表） */
  const selectRegulation = async (row: LogicRegulation | null) => {
    setSelectedRegulationId(row?.id ?? null);
    setSelectedRules([]);
    if (!row) return;
    setSelectedRulesLoading(true);
    try {
      const detail = await getLogicRegulation(row.id);
      setSelectedRules(detail.rules);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSelectedRulesLoading(false);
    }
  };

  const openDetailRules = async (row: LogicRegulation) => {
    setDetailRegulation(row);
    setDetailRulesOpen(true);
    setDetailRules([]);
    setDetailRuleKeyword('');
    setDetailRuleAction('');
    try {
      const detail = await getLogicRegulation(row.id);
      setDetailRules(detail.rules);
    } catch (err) {
      setError(errorText(err));
    }
  };

  /** 触发异步重抽取并轮询状态：一次重抽取要几十秒，同步等必然被前端超时打断 */
  const handleReExtract = async (row: LogicRegulation) => {
    setBusyId(row.id);
    try {
      await reExtractLogicRegulation(row.id);
      message.info(t('logicRegulation.reExtractStarted'));
      // 注意：轮询要走**列表**接口 —— get_logic_regulation 返回的是 {regulation, rules} 嵌套结构，
      // 顶层没有 extract_status，之前直接读它导致永远 undefined、按钮转圈到超时。
      const deadline = Date.now() + 5 * 60 * 1000;
      while (Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, 2500));
        const rows = await listLogicRegulations(kbId);
        const current = rows.find((item) => item.id === row.id);
        const status = current?.extractStatus;
        if (status === 'succeeded') {
          await load();
          message.success(t('logicRegulation.reExtractDone'));
          return;
        }
        if (status === 'failed') {
          setError(current?.extractError || 're-extract failed');
          await load();
          return;
        }
      }
      message.warning(t('logicRegulation.reExtractTimeout'));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };
  const [rulesOpen, setRulesOpen] = useState(false);
  const [rules, setRules] = useState<LogicFlatRule[]>([]);
  const [rulesLoading, setRulesLoading] = useState(false);
  const [ruleAction, setRuleAction] = useState<string>("");

  const loadRules = useCallback(async (action?: string) => {
    setRulesLoading(true);
    try {
      setRules(await listLogicRules(kbId, { action: action || undefined }));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setRulesLoading(false);
    }
  }, [kbId]);
  const [packageScope, setPackageScope] = useState<string>("");
  const [packageBusy, setPackageBusy] = useState(false);
  const [binding, setBinding] = useState<LogicDomainBinding | null>(null);
  // 左栏分组过滤：null = 全部；'' = 未分组；其余 = 该分组名
  const [folderFilter, setFolderFilter] = useState<string | null>(null);
  // 左栏搜索（分组名与文件名都匹配）与分组折叠
  const [folderKeyword, setFolderKeyword] = useState('');
  // 选中某份规制 → 右侧从"文件列表"切成"这份规制的规则列表"（与原型一致）
  const [selectedRegulationId, setSelectedRegulationId] = useState<string | null>(null);
  const [selectedRules, setSelectedRules] = useState<LogicRuleDetail[]>([]);
  const [selectedRulesLoading, setSelectedRulesLoading] = useState(false);
  // 规则详情抽屉（与规则页共用同一个组件）
  const [ruleDetailOpen, setRuleDetailOpen] = useState(false);
  const [ruleDetail, setRuleDetail] = useState<LogicRuleDetail | null>(null);
  // 详情抽屉的规制上下文：右侧表 / 全部规则表两处入口都要带上正确的那份规制
  const [ruleDetailReg, setRuleDetailReg] = useState<{ name: string; status: string } | null>(null);
  const [collapsedGroups, setCollapsedGroups] = useState<string[]>([]);

  const loadPackages = useCallback(async () => {
    // 领域由页头「审查领域」决定，这里只读绑定：没有绑定就说明这个库还没选领域
    try {
      const domain = await getLogicDomainBinding(kbId).catch(() => null);
      setBinding(domain);
      setPackageScope(domain?.bound ? domain.scope ?? "" : "");
    } catch {
      setBinding(null);
    }
  }, []);

  useEffect(() => {
    void loadPackages();
    void loadKbRuleset();
  }, [loadPackages, loadKbRuleset]);

  /** 移动到分组：自由文本，同名即同一组；留空 = 未分组 */
  const openMoveFolder = (row: LogicRegulation) => {
    let next = row.folder || '';
    Modal.confirm({
      title: t('logicRegulation.moveFolderTitle', { name: row.name }),
      content: (
        <Space direction="vertical" style={{ width: '100%' }}>
          <Typography.Text type="secondary">{t('logicRegulation.moveFolderHint')}</Typography.Text>
          <Input
            defaultValue={next}
            placeholder={t('logicRegulation.moveFolderPlaceholder')}
            onChange={(event) => { next = event.target.value; }}
          />
        </Space>
      ),
      okText: t('common.confirm'),
      cancelText: t('common.cancel'),
      onOk: async () => {
        try {
          await setLogicRegulationFolder(row.id, next.trim());
          message.success(t('logicRegulation.moveFolderDone'));
          await load();
        } catch (err) {
          setError(errorText(err));
        }
      },
    });
  };

  const handleUploadRegulation = async (file: File) => {
    if (!packageScope) {
      message.warning(t('logicRegulation.packageRequired'));
      return;
    }
    setPackageBusy(true);
    try {
      const { regulation: created } = await uploadLogicRegulation({
        knowledgeBaseId: kbId,
        scope: packageScope,
        file,
      });
      message.success(t('logicRegulation.regulationUploaded', {
        rules: created.ruleCount ?? 0,
        score: created.qualityScore ?? 0,
      }));
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setPackageBusy(false);
    }
  };



  const handleImportPackage = async (file: File) => {
    setPackageBusy(true);
    try {
      const text = await file.text();
      const imported = await importLogicDomainPackage(text);
      message.success(t('logicRegulation.packageImported', {
        scope: imported.scope,
        version: imported.packageVersion,
      }));
      setPackageScope(imported.scope);
      await loadPackages();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setPackageBusy(false);
    }
  };

  const handleUploadAndExtract = async (file: File) => {
    if (!extractScope.trim()) {
      message.warning(t('logicRegulation.extractRequired'));
      return;
    }
    setUploading(true);
    setExtractResult(null);
    try {
      const uploaded = await uploadRegulationFile(kbId, file);
      message.info(t('logicRegulation.uploadedParsing'));
      await waitForDocumentReady(kbId, uploaded.documentId);
      const result = await extractLogicRegulationDraft({
        knowledgeBaseId: kbId,
        scope: extractScope.trim(),
        sourceText: "",
        documentId: uploaded.documentId,
        name: uploaded.fileName,
      });
      setExtractResult(result);
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setUploading(false);
    }
  };
  const [extractResult, setExtractResult] = useState<LogicExtractionResult | null>(null);

  const [sampleBusy, setSampleBusy] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setItems(await listLogicRegulations(kbId));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading(false);
    }
  }, [kbId]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleImport = async () => {
    if (!importName.trim() || !importScope.trim() || !importYaml.trim()) {
      message.warning(t('logicRegulation.importRequired'));
      return;
    }
    setImporting(true);
    try {
      await importLogicRegulation(kbId, importName.trim(), importScope.trim(), importYaml);
      message.success(t('logicRegulation.imported'));
      setImportOpen(false);
      setImportName('');
      setImportYaml('');
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setImporting(false);
    }
  };

  const handleSubmit = async (row: LogicRegulation) => {
    setBusyId(row.id);
    try {
      const result = await submitLogicRegulationReview(row.id);
      if (result.submitted) {
        message.success(t('logicRegulation.submitted'));
      } else {
        message.error(
          t('logicRegulation.gateBlocked', { count: result.issues.length }) +
            ' ' +
            result.issues
              .slice(0, 3)
              .map((issue) => issue.ruleId || issue.code)
              .join(', '),
        );
      }
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  const openGate = (row: LogicRegulation, issues: GateIssue[]) => {
    setGateTarget(row);
    setGateIssues(issues);
    setGateOpen(true);
  };

  // 门禁 dry-run：不尝试发布也能看到拦在哪
  const handleCheckGate = async (row: LogicRegulation) => {
    setBusyId(row.id);
    try {
      const result = await checkLogicRegulationPublishable(row.id);
      if (result.publishable) {
        message.success(t('logicRegulation.gatePassed', { count: result.ruleCount }));
      } else {
        openGate(row, result.issues);
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  const handlePublish = async (row: LogicRegulation) => {
    setBusyId(row.id);
    try {
      const result = await publishLogicRegulation(row.id);
      if (result.published) {
        message.success(t('logicRegulation.published'));
      } else {
        openGate(row, result.issues);
      }
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  // 从门禁弹窗直接补样例：补完关门 + 刷新，用户再点发布/检查
  const handleGateFixSamples = async () => {
    if (!gateTarget) return;
    setGateBusy(true);
    try {
      const result = await fillLogicRuleSamples(gateTarget.id);
      message.success(
        t('logicRegulation.autofillDone', { filled: result.filled, skipped: result.skipped }),
      );
      setGateOpen(false);
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setGateBusy(false);
    }
  };

  const handleExtract = async () => {
    if (!extractScope.trim() || !extractText.trim()) {
      message.warning(t('logicRegulation.extractRequired'));
      return;
    }
    setExtracting(true);
    setExtractResult(null);
    try {
      const result = await extractLogicRegulationDraft({
        knowledgeBaseId: kbId,
        scope: extractScope.trim(),
        sourceText: extractText,
      });
      setExtractResult(result);
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setExtracting(false);
    }
  };

  const handleDelete = async (row: LogicRegulation) => {
    setBusyId(row.id);
    try {
      await deleteLogicRegulation(row.id);
      message.success(t('logicRegulation.deleted'));
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  // 左栏分组树：按 folder 聚合（'' → 未分组），组内按名称排序
  const folderGroups = Array.from(
    items.reduce((map, item) => {
      const name = item.folder || t('logicRegulation.folderNone');
      const bucket = map.get(name) || [];
      bucket.push(item);
      map.set(name, bucket);
      return map;
    }, new Map<string, LogicRegulation[]>()),
  )
    .map(([name, groupItems]) => ({
      name,
      items: [...groupItems].sort((left, right) => left.name.localeCompare(right.name)),
    }))
    .sort((left, right) => left.name.localeCompare(right.name));

  const matchesFolderKeyword = (group: { name: string; items: LogicRegulation[] }) => {
    const keyword = folderKeyword.trim().toLowerCase();
    if (!keyword) return true;
    if (group.name.toLowerCase().includes(keyword)) return true;
    return group.items.some((item) => (
      (item.name || '').toLowerCase().includes(keyword)
      || (item.fileName || '').toLowerCase().includes(keyword)
    ));
  };

  /** 新建分组：分组由"有文件带这个 folder"而存在，所以这里只把目录切到该名字并提示去上传 */
  const openCreateFolder = () => {
    let next = '';
    Modal.confirm({
      title: t('logicRegulation.folderCreateTitle'),
      content: (
        <Space direction="vertical" style={{ width: '100%' }}>
          <Typography.Text type="secondary">{t('logicRegulation.folderCreateHint')}</Typography.Text>
          <Input
            placeholder={t('logicRegulation.moveFolderPlaceholder')}
            onChange={(event) => { next = event.target.value; }}
          />
        </Space>
      ),
      okText: t('common.confirm'),
      cancelText: t('common.cancel'),
      onOk: () => {
        const name = next.trim();
        if (!name) return;
        setFolderKeyword(name);
        message.info(t('logicRegulation.folderCreatePending', { name }));
      },
    });
  };

  /** 文件类型图标（按扩展名/ mime 猜，猜不到就是普通文件） */
  const fileIconOf = (row: LogicRegulation) => {
    const name = (row.fileName || row.name || '').toLowerCase();
    const mime = (row as { mimeType?: string }).mimeType || '';
    if (mime.includes('pdf') || name.endsWith('.pdf')) {
      return <FilePdfOutlined style={{ color: '#e5484d' }} />;
    }
    if (name.endsWith('.docx') || name.endsWith('.doc') || mime.includes('word')) {
      return <FileWordOutlined style={{ color: '#2f6fed' }} />;
    }
    if (name.endsWith('.md') || name.endsWith('.txt') || mime.startsWith('text/')) {
      return <FileTextOutlined style={{ color: 'var(--yx-text-muted)' }} />;
    }
    return <FileTextOutlined style={{ color: 'var(--yx-text-muted)' }} />;
  };

  const columns = [
    {
      title: t('logicRegulation.column.name'),
      dataIndex: 'name',
      key: 'name',
      width: 260,
      render: (_: unknown, row: LogicRegulation) => (
        <Space size={6} align="start">
          {/* 文件类型图标：与原型一致，扫一眼就知道是 PDF 还是 Word */}
          <span style={{ fontSize: 16, lineHeight: '22px' }}>{fileIconOf(row)}</span>
          <Space size={0} direction="vertical">
            <Typography.Link onClick={() => void openContent(row)}>{row.name}</Typography.Link>
            {row.fileName ? (
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                {row.fileName.slice(0, 32)} · {Math.max(1, Math.round((row.fileSize ?? 0) / 1024))} KB
              </Typography.Text>
            ) : null}
          </Space>
        </Space>
      ),
    },
    {
      title: t('logicRegulation.column.folder'),
      key: 'folder',
      width: 140,
      render: (_: unknown, row: LogicRegulation) =>
        row.folder
          ? <Tag>{row.folder}</Tag>
          : <Typography.Text type="secondary">{t('logicRegulation.folderNone')}</Typography.Text>,
    },
    {
      title: t('logicRegulation.column.updatedAt'),
      key: 'updatedAt',
      width: 160,
      render: (_: unknown, row: LogicRegulation) =>
        row.updatedAt ? row.updatedAt.replace('T', ' ').slice(0, 16) : '-',
    },
    {
      title: t('logicRegulation.column.status'),
      dataIndex: 'status',
      key: 'status',
      width: 120,
      render: (value: string) => (
        <Tag color={STATUS_COLOR[value] ?? 'default'}>
          {t(`logicRegulation.status.${value}`, { defaultValue: value })}
        </Tag>
      ),
    },
    {
      title: t('logicRegulation.column.ruleCount'),
      key: 'ruleCount',
      width: 90,
      render: (_: unknown, row: LogicRegulation) => row.ruleCount ?? '-',
    },
    {
      title: t('logicRegulation.column.quality'),
      key: 'quality',
      width: 90,
      render: (_: unknown, row: LogicRegulation) =>
        typeof row.qualityScore === 'number' ? <Tag color="blue">Q{row.qualityScore}</Tag> : '-',
    },
    {
      title: t('logicRegulation.column.actions'),
      key: 'actions',
      width: 220,
      render: (_: unknown, row: LogicRegulation) => (
        <Space size={4}>
          <Dropdown
            menu={{
              items: [
                { key: 'content', label: t('logicRegulation.viewContent') },
                { key: 'rules', label: t('logicRegulation.viewRuleList') },
                { key: 'move', label: t('logicRegulation.moveFolder'), disabled: !canWrite },
                { key: 'reextract', label: t('logicRegulation.reExtract'), disabled: row.status !== 'draft' || !canWrite },
                { key: 'gate', label: t('logicRegulation.gateCheck'), disabled: row.status === 'published' || !canWrite },
                { key: 'autofill', label: t('logicRegulation.autofillSamples'), disabled: row.status !== 'draft' || !canWrite },
                { key: 'manual', label: t('logicRegulation.manualSamples'), disabled: row.status !== 'draft' || !canWrite },
                { key: 'cleanEvidence', label: t('logicRegulation.cleanEvidence'), disabled: row.status !== 'draft' || !canWrite },
                { key: 'revert', label: t('logicRegulation.revertToDraft'), disabled: row.status === 'draft' || !canWrite },
              ],
              onClick: ({ key }) => {
                if (key === 'content') void openContent(row);
                else if (key === 'rules') void openDetailRules(row);
                else if (key === 'move') openMoveFolder(row);
                else if (key === 'reextract') void handleReExtract(row);
                else if (key === 'gate') void handleCheckGate(row);
                else if (key === 'autofill') void handleAutofillSamples(row);
                else if (key === 'manual') void openManualSamples(row);
                else if (key === 'cleanEvidence') void handleCleanEvidence(row);
                else if (key === 'revert') void handleRevertToDraft(row);
              },
            }}
          >
            <Button size="small">⋯</Button>
          </Dropdown>
          {/* 一步到位：门禁在发布里跑，通过即 published，不通过就列问题 */}
          {row.status !== 'published' ? (
            <Button
              size="small"
              type="primary"
              icon={<CheckCircleOutlined />}
              disabled={!canWrite}
              loading={busyId === row.id}
              onClick={() => void handlePublish(row)}
            >
              {t('logicRegulation.publish')}
            </Button>
          ) : null}
          <Popconfirm
            title={t('logicRegulation.deleteConfirm')}
            onConfirm={() => void handleDelete(row)}
            okText={t('common.ok')}
            cancelText={t('common.cancel')}
          >
            <Button size="small" danger disabled={!canWrite || row.status !== 'draft'}>
              {t('logicRegulation.delete')}
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  // 门禁问题分两类：缺样例（按钮点得动）与规则本身的语义问题（补样例解决不了）
  const gateSampleIssueCount = gateIssues.filter((item) => item.code === 'samples_incomplete').length;
  const gateOtherIssueCount = gateIssues.length - gateSampleIssueCount;

  // 规则文件页的统计：文件数 / 规则数 / 已发布 / 质量均值（有抽取分或导入分的规制才计入均值）
  const regulationStats = (() => {
    const total = items.length;
    const rules = items.reduce((sum, item) => sum + (item.ruleCount ?? 0), 0);
    const published = items.filter((item) => item.status === 'published').length;
    const scores = items.map((item) => item.qualityScore).filter((v): v is number => typeof v === 'number');
    const avg = scores.length ? Math.round(scores.reduce((a, b) => a + b, 0) / scores.length) : null;
    return [
      { key: 'files', label: t('logicRegulation.statFilesLabel'), value: total },
      { key: 'rules', label: t('logicRegulation.statRulesLabel'), value: rules },
      { key: 'published', label: t('logicRegulation.statPublishedLabel'), value: published },
      { key: 'quality', label: t('logicRegulation.statQualityLabel'), value: avg ?? '—' },
    ];
  })();

  // 规则抽屉的过滤结果：关键字命中 规则 ID 或 标题，再叠加结论筛选
  const detailRuleKeywordNorm = detailRuleKeyword.trim().toLowerCase();
  const filteredDetailRules = detailRules.filter((rule) => {
    if (detailRuleAction && rule.action !== detailRuleAction) return false;
    if (!detailRuleKeywordNorm) return true;
    return (
      rule.id.toLowerCase().includes(detailRuleKeywordNorm) ||
      (rule.title || '').toLowerCase().includes(detailRuleKeywordNorm)
    );
  });

  return (
    <div className="yx-logic-regulations">
      <Segmented
        style={{ marginBottom: 12 }}
        value={activeView}
        onChange={(value) => {
          const next = value as 'files' | 'rules';
          setActiveView(next);
          if (next === 'rules') void loadRules(ruleAction);
        }}
        options={[
          { label: t('logicRegulation.viewFiles'), value: 'files' },
          { label: t('logicRegulation.viewRules'), value: 'rules' },
        ]}
      />

      <div hidden={activeView !== 'files'}>
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 12,
          flexWrap: 'wrap',
          marginBottom: 12,
        }}
      >
        <Button icon={<FileAddOutlined />} disabled={!canWrite} onClick={() => setImportOpen(true)}>
          {t('logicRegulation.importYaml')}
        </Button>
        {/* 统计条：标签在上、数值在下，分格显示（之前一串纯文本挤在一起看不出层次） */}
        <Space
          size={0}
          style={{
            border: '1px solid rgba(0,0,0,0.06)',
            borderRadius: 8,
            background: 'rgba(0,0,0,0.02)',
            padding: '4px 0',
          }}
        >
          {regulationStats.map((stat, index) => {
            const cell = (
              <div style={{ padding: '0 14px', minWidth: 72 }}>
                <div style={{ fontSize: 12, color: 'rgba(0,0,0,0.45)', lineHeight: '16px' }}>{stat.label}</div>
                <div style={{ fontSize: 16, fontWeight: 600, lineHeight: '22px' }}>{stat.value}</div>
              </div>
            );
            return (
              <div
                key={stat.key}
                style={{ borderLeft: index === 0 ? undefined : '1px solid rgba(0,0,0,0.08)' }}
              >
                {stat.key === 'quality' ? <Tooltip title={t('logicRegulation.statQualityHint')}>{cell}</Tooltip> : cell}
              </div>
            );
          })}
        </Space>
      </div>

      {error ? (
        <Alert
          type="error"
          showIcon
          message={t('logicRegulation.loadFailed')}
          description={error}
          style={{ marginBottom: 12 }}
        />
      ) : null}

      {kbRuleset && kbRuleset.conflicts.length ? (
        <Card
          size="small"
          style={{ marginBottom: 12 }}
          title={t('logicRegulation.conflictTitle', { count: kbRuleset.conflicts.length })}
        >
          {(() => {
            const unresolved = kbRuleset.unresolved.length;
            // 生效来源以 source_summary 为准（合并结果），不拿"裁决下拉值"反推：
            // 单来源规则没有裁决行，只有它说清每条规则最终落在哪份规制。
            const nameOf = (regulationId: string) =>
              items.find((item) => item.id === regulationId)?.name || regulationId;
            const effective = kbRuleset.sourceSummary
              .map((source) => [nameOf(source.regulationId), source.ruleCount] as const)
              .map(([name, count]) => t('logicRegulation.conflictSourceCount', { name, count }))
              .join(' / ');
            const showTable = unresolved > 0 || conflictOpen;
            return (
              <Space direction="vertical" style={{ width: '100%' }} size={8}>
                {unresolved ? (
                  <Alert
                    type="error"
                    showIcon
                    message={t('logicRegulation.conflictBlocked', { count: unresolved })}
                    description={t('logicRegulation.conflictBlockedHint')}
                  />
                ) : (
                  <Space align="center" style={{ width: '100%', justifyContent: 'space-between' }} wrap>
                    <Space size={8} wrap>
                      <Typography.Text type="success">
                        <CheckCircleOutlined /> {t('logicRegulation.conflictResolved')}
                      </Typography.Text>
                      {effective ? (
                        <Typography.Text type="secondary">
                          {t('logicRegulation.conflictEffectiveNow', {
                            count: kbRuleset.ruleCount,
                            sources: effective,
                          })}
                        </Typography.Text>
                      ) : null}
                    </Space>
                    <Space size={4}>
                      {conflictEditing ? (
                        <Button type="link" size="small" onClick={() => setConflictEditing(false)}>
                          {t('logicRegulation.conflictFinishEdit')}
                        </Button>
                      ) : conflictOpen ? (
                        <Button type="link" size="small" onClick={() => setConflictEditing(true)}>
                          {t('logicRegulation.conflictEditDecision')}
                        </Button>
                      ) : null}
                      <Button type="link" size="small" onClick={() => setConflictOpen((prev) => !prev)}>
                        {conflictOpen
                          ? t('logicRegulation.conflictCollapse')
                          : t('logicRegulation.conflictReview')}
                      </Button>
                    </Space>
                  </Space>
                )}
                {showTable ? (
                  <Table<LogicRuleConflict>
                    size="small"
                    rowKey="ruleId"
                    pagination={false}
                    dataSource={kbRuleset.conflicts}
                    columns={[
                      { title: t('logicRegulation.column.ruleId'), dataIndex: 'ruleId', key: 'ruleId', width: 170 },
                      { title: t('logicRegulation.column.title'), dataIndex: 'title', key: 'title' },
                      {
                        title: t('logicRegulation.conflictCandidates'),
                        key: 'candidates',
                        render: (_: unknown, row: LogicRuleConflict) => (
                          <Space size={4} wrap>
                            {row.candidates.map((candidate) => (
                              <Tag key={candidate.regulationId}>
                                {candidate.regulationName.slice(0, 16)} · {candidate.action} · {candidate.predicate}
                              </Tag>
                            ))}
                          </Space>
                        ),
                      },
                      {
                        title: t('logicRegulation.conflictDecision'),
                        key: 'decision',
                        width: 260,
                        render: (_: unknown, row: LogicRuleConflict) => {
                          if (!row.resolved && row.staleReason) {
                            return <Typography.Text type="danger">{row.staleReason}</Typography.Text>;
                          }
                          const decidedName =
                            row.candidates.find((c) => c.regulationId === row.selectedRegulationId)
                              ?.regulationName || row.selectedRegulationId;
                          // 全部裁决完 → 只读展示「生效中 + 用的是哪份」，要改得先点「改判」
                          if (unresolved === 0 && !conflictEditing) {
                            return (
                              <Space size={6}>
                                <Tag color="success">{t('logicRegulation.conflictEffective')}</Tag>
                                <Typography.Text>{decidedName || '-'}</Typography.Text>
                              </Space>
                            );
                          }
                          return (
                            <Select
                              style={{ width: 240 }}
                              placeholder={t('logicRegulation.conflictPick')}
                              value={row.selectedRegulationId || undefined}
                              disabled={!canWrite}
                              onChange={(value) => void handleSelectRuleSource(row.ruleId, value as string)}
                              options={row.candidates.map((candidate) => ({
                                value: candidate.regulationId,
                                label: candidate.regulationName.slice(0, 24),
                              }))}
                            />
                          );
                        },
                      },
                    ]}
                  />
                ) : null}
              </Space>
            );
          })()}
        </Card>
      ) : null}

      <div style={{ display: 'flex', gap: 16, alignItems: 'flex-start' }}>
        {/* 左：分组目录（自由文本 folder，同名即同一组，不做层级）—— 样式对齐原型：
            卡片 + 上传按钮 + 搜索 + 可折叠分组树 + 底部统计 */}
        <aside
          style={{
            width: 240,
            flex: '0 0 240px',
            paddingRight: 12,
            // 与文档库页的目录栏同一种分隔方式：一条竖线，不套卡片边框
            borderRight: '1px solid rgba(0,0,0,0.06)',
          }}
        >
          <Space style={{ width: '100%', justifyContent: 'space-between', marginBottom: 8 }}>
            <Space size={6}>
              <FolderOpenOutlined style={{ color: 'var(--yx-accent)' }} />
              <Typography.Text strong>{t('logicRegulation.folderTitle')}</Typography.Text>
            </Space>
            <Tooltip title={t('logicRegulation.folderCreate')}>
              <Button
                type="text"
                size="small"
                icon={<PlusOutlined />}
                disabled={!canWrite}
                onClick={openCreateFolder}
              />
            </Tooltip>
          </Space>
          <Button
            type="primary"
            block
            icon={<UploadOutlined />}
            disabled={!canWrite}
            onClick={startWizard}
            style={{ marginBottom: 8 }}
          >
            {t('logicRegulation.uploadRegulation')}
          </Button>
          <Input
            allowClear
            prefix={<SearchOutlined />}
            placeholder={t('logicRegulation.folderSearch')}
            value={folderKeyword}
            onChange={(event) => setFolderKeyword(event.target.value)}
            style={{ marginBottom: 8 }}
          />

          <Space
            onClick={() => { setFolderFilter(null); void selectRegulation(null); }}
            style={{
              width: '100%', cursor: 'pointer', padding: '6px 8px', borderRadius: 6,
              background: folderFilter === null && !selectedRegulationId ? '#e6f4ff' : undefined,
            }}
          >
            <FolderOpenOutlined style={{ color: 'var(--yx-accent)' }} />
            <Typography.Text
              strong={folderFilter === null && !selectedRegulationId}
              style={{ flex: 1 }}
            >
              {t('logicRegulation.folderAll')}
            </Typography.Text>
            <Typography.Text type="secondary">{items.length}</Typography.Text>
          </Space>

          <div style={{ marginTop: 4 }}>
            {folderGroups
              .filter((group) => matchesFolderKeyword(group))
              .map((group) => {
                const collapsed = collapsedGroups.includes(group.name);
                return (
                  <div key={group.name}>
                    <Space
                      onClick={() => { setFolderFilter(group.name); void selectRegulation(null); }}
                      style={{
                        width: '100%', cursor: 'pointer', padding: '6px 8px', borderRadius: 6,
                        background: folderFilter === group.name && !selectedRegulationId ? '#e6f4ff' : undefined,
                      }}
                    >
                      <span
                        onClick={(event) => {
                          event.stopPropagation();
                          setCollapsedGroups((prev) => (
                            prev.includes(group.name)
                              ? prev.filter((name) => name !== group.name)
                              : [...prev, group.name]
                          ));
                        }}
                        style={{ cursor: 'pointer', width: 12 }}
                      >
                        {collapsed ? <RightOutlined /> : <DownOutlined />}
                      </span>
                      <FolderOutlined />
                      <Typography.Text strong={folderFilter === group.name} style={{ flex: 1 }}>
                        {group.name}
                      </Typography.Text>
                      <Typography.Text type="secondary">{group.items.length}</Typography.Text>
                    </Space>
                    {collapsed
                      ? null
                      : group.items.map((item) => (
                        <Space
                          key={item.id}
                          onClick={() => void selectRegulation(item)}
                          style={{
                            width: '100%', cursor: 'pointer', padding: '4px 8px 4px 28px',
                            borderRadius: 6,
                            background: selectedRegulationId === item.id ? '#e6f4ff' : undefined,
                          }}
                        >
                          {fileIconOf(item)}
                          <Typography.Text
                            ellipsis
                            style={{ maxWidth: 150, fontSize: 12 }}
                            type={item.status === 'published' ? undefined : 'secondary'}
                          >
                            {item.fileName || item.name}
                          </Typography.Text>
                        </Space>
                      ))}
                  </div>
                );
              })}
            {folderGroups.filter((group) => matchesFolderKeyword(group)).length === 0 ? (
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                {t('logicRegulation.folderEmpty')}
              </Typography.Text>
            ) : null}
          </div>

          <div style={{ marginTop: 12, display: 'flex', justifyContent: 'space-between' }}>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {t('logicRegulation.folderSummary', {
                groups: folderGroups.length, files: items.length,
              })}
            </Typography.Text>
            <Button type="link" size="small" onClick={() => void load()}>
              {t('logicRegulation.refresh')}
            </Button>
          </div>
        </aside>

        <div style={{ flex: 1, minWidth: 0 }}>
          {selectedRegulationId ? (
            <Space direction="vertical" size={12} style={{ width: '100%' }}>
              <Space style={{ width: '100%', justifyContent: 'space-between' }} wrap>
                <Space size={8}>
                  <Typography.Text strong style={{ fontSize: 16 }}>
                    {items.find((item) => item.id === selectedRegulationId)?.name || ''}
                  </Typography.Text>
                  {(() => {
                    const current = items.find((item) => item.id === selectedRegulationId);
                    return current ? (
                      <Tag color={STATUS_COLOR[current.status] ?? 'default'}>
                        {t(`logicRegulation.status.${current.status}`, { defaultValue: current.status })}
                      </Tag>
                    ) : null;
                  })()}
                </Space>
                <Space size={4}>
                  {(() => {
                    const current = items.find((item) => item.id === selectedRegulationId);
                    if (!current) return null;
                    return (
                      <>
                        <Button size="small" disabled={!canWrite || current.status !== 'draft'} onClick={() => void handleReExtract(current)}>
                          {t('logicRegulation.reExtract')}
                        </Button>
                        <Button size="small" disabled={!canWrite || current.status === 'published'} onClick={() => void handleCheckGate(current)}>
                          {t('logicRegulation.gateCheck')}
                        </Button>
                        {current.status !== 'published' ? (
                          <Button
                            size="small"
                            type="primary"
                            disabled={!canWrite}
                            loading={busyId === current.id}
                            onClick={() => void handlePublish(current)}
                          >
                            {t('logicRegulation.publish')}
                          </Button>
                        ) : null}
                        <Button size="small" onClick={() => void openContent(current)}>
                          {t('logicRegulation.viewContent')}
                        </Button>
                      </>
                    );
                  })()}
                </Space>
              </Space>

              {(() => {
                const current = items.find((item) => item.id === selectedRegulationId);
                const total = selectedRules.length;
                const reject = selectedRules.filter((rule) => rule.action === 'reject').length;
                const manual = selectedRules.filter((rule) => rule.action === 'manual_review').length;
                const pass = selectedRules.filter((rule) => rule.action === 'pass').length;
                return (
                  <Space wrap size={16}>
                    <Typography.Text type="secondary">
                      {t('logicRegulation.qualityScoreLabel')}
                      {typeof current?.qualityScore === 'number' ? ` ${current.qualityScore}` : ' -'}
                    </Typography.Text>
                    <Tag>{t('logicRegulation.ruleTotal', { count: total })}</Tag>
                    <Tag color="error">{t('logicRegulation.ruleReject', { count: reject })}</Tag>
                    <Tag color="warning">{t('logicRegulation.ruleManual', { count: manual })}</Tag>
                    <Tag color="success">{t('logicRegulation.rulePass', { count: pass })}</Tag>
                  </Space>
                );
              })()}

              <Table<LogicRuleDetail>
                size="small"
                rowKey="id"
                loading={selectedRulesLoading}
                dataSource={selectedRules}
                pagination={{ pageSize: 20, hideOnSinglePage: true }}
                locale={{ emptyText: t('logicRegulation.noRules') }}
                // 右侧面板窄：给定最小宽度横向滚动，避免标题被挤成竖排
                scroll={{ x: 1000 }}
                columns={[
                  {
                    title: t('logicRegulation.column.ruleId'),
                    dataIndex: 'id',
                    key: 'id',
                    width: 120,
                    render: (_: unknown, rule: LogicRuleDetail) => (
                      <Typography.Link onClick={() => {
                        const reg = items.find((item) => item.id === selectedRegulationId);
                        setRuleDetailReg({ name: reg?.name ?? '', status: reg?.status ?? '' });
                        setRuleDetail(rule);
                        setRuleDetailOpen(true);
                      }}>
                        {rule.id}
                      </Typography.Link>
                    ),
                  },
                  {
                    title: t('logicRegulation.column.ruleTitle'),
                    dataIndex: 'title',
                    key: 'title',
                    width: 220,
                    render: (value: string) => (
                      <Typography.Text ellipsis={{ tooltip: value }} style={{ maxWidth: 200 }}>
                        {value}
                      </Typography.Text>
                    ),
                  },
                  {
                    title: t('logicRegulation.column.confidence'),
                    key: 'confidence',
                    width: 100,
                    render: (_: unknown, rule: LogicRuleDetail) =>
                      typeof rule.metadata?.extractionConfidence === 'number'
                        ? `${Math.round(rule.metadata.extractionConfidence * 100)}%`
                        : '-',
                  },
                  {
                    title: t('logicRegulation.column.ruleKind'),
                    key: 'kind',
                    width: 140,
                    render: (_: unknown, rule: LogicRuleDetail) =>
                      (rule.metadata?.ruleKinds ?? []).map((kind) => <Tag key={kind}>{kind}</Tag>),
                  },
                  {
                    title: t('logicRegulation.column.action'),
                    dataIndex: 'action',
                    key: 'action',
                    width: 110,
                    render: (value: string) => (
                      <Tag color={value === 'reject' ? 'error' : value === 'manual_review' ? 'warning' : 'success'}>
                        {t(`logicRegulation.ruleAction.${value}`, { defaultValue: value })}
                      </Tag>
                    ),
                  },
                  {
                    title: t('logicRegulation.column.sourceClause'),
                    key: 'sourceClause',
                    width: 300,
                    render: (_: unknown, rule: LogicRuleDetail) => {
                      const quote = rule.ruleSource?.quote || '';
                      if (!quote) {
                        return (
                          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                            {t('logicRegulation.sourceClauseMissing')}
                          </Typography.Text>
                        );
                      }
                      return (
                        <Tooltip title={rule.ruleSource?.locator ? t('logicRegulation.sourceClauseLocator', { locator: rule.ruleSource.locator }) : undefined}>
                          <Typography.Text ellipsis style={{ maxWidth: 420 }}>
                            {quote}
                          </Typography.Text>
                        </Tooltip>
                      );
                    },
                  },
                  {
                    title: t('logicRegulation.column.enabled'),
                    key: 'enabled',
                    width: 90,
                    render: (_: unknown, rule: LogicRuleDetail) => (
                      <Tag color={rule.enabled ? 'success' : 'default'}>
                        {rule.enabled ? t('logicRules.enabled') : t('logicRules.disabled')}
                      </Tag>
                    ),
                  },
                  {
                    title: t('logicRegulation.column.actions'),
                    key: 'actions',
                    width: 150,
                    render: (_: unknown, rule: LogicRuleDetail) => {
                      const draft = items.find((item) => item.id === selectedRegulationId)?.status === 'draft';
                      const disabled = !canWrite || !draft;
                      return (
                        <Space size={4}>
                          <Tooltip title={disabled ? t('logicRegulation.editRuleHint') : undefined}>
                            <Button
                              size="small"
                              disabled={disabled}
                              onClick={() => openEditRule(rule, selectedRegulationId || undefined)}
                            >
                              {t('logicRegulation.editRule')}
                            </Button>
                          </Tooltip>
                          <Popconfirm
                            title={t('logicRegulation.deleteRuleConfirm', { rule: rule.id })}
                            okText={t('common.ok')}
                            cancelText={t('common.cancel')}
                            onConfirm={() => void handleDeleteRule(selectedRegulationId || '', rule)}
                          >
                            <Button size="small" danger disabled={disabled}>
                              {t('logicRegulation.deleteRule')}
                            </Button>
                          </Popconfirm>
                        </Space>
                      );
                    },
                  },
                ]}
              />
            </Space>
          ) : (
          <Table<LogicRegulation>
            size="small"
            rowKey="id"
            loading={loading}
            dataSource={
              folderFilter === null
                ? items
                : items.filter((item) => (item.folder || '') === folderFilter)
            }
            columns={columns}
            pagination={false}
            locale={{ emptyText: t('logicRegulation.empty') }}
          />
          )}
        </div>
      </div>
      </div>

      {activeView === 'rules' ? (
        <div>
          <Space style={{ marginBottom: 12 }} wrap>
            <Select
              style={{ width: 180 }}
              allowClear
              placeholder={t('logicRegulation.filterAction')}
              value={ruleAction || undefined}
              onChange={(value) => {
                const next = (value as string) || "";
                setRuleAction(next);
                void loadRules(next);
              }}
              options={["pass", "reject", "manual_review", "not_applicable"].map((value) => ({ value, label: value }))}
            />
            <Button loading={rulesLoading} onClick={() => void loadRules(ruleAction)}>
              {t('logicRegulation.refresh')}
            </Button>
            <Button type="primary" icon={<PlusOutlined />} disabled={!canWrite} onClick={openCreateRuleModal}>
              {t('logicRegulation.createRule')}
            </Button>
          </Space>
          <Table<LogicFlatRule>
            size="small"
            rowKey={(row) => row.regulationId + ":" + row.ruleId}
            loading={rulesLoading}
            dataSource={rules}
            pagination={{ pageSize: 20, showSizeChanger: false }}
            locale={{ emptyText: t('logicRegulation.noRules') }}
            columns={[
              {
                title: t('logicRegulation.column.ruleId'),
                dataIndex: 'ruleId',
                key: 'ruleId',
                width: 130,
                render: (_: unknown, row: LogicFlatRule) => (
                  <Typography.Link onClick={() => void openRuleDetailFromFlat(row)}>{row.ruleId}</Typography.Link>
                ),
              },
              { title: t('logicRegulation.column.title'), dataIndex: 'title', key: 'title' },
              {
                title: t('logicRegulation.column.action'),
                dataIndex: 'action',
                key: 'action',
                width: 130,
                render: (value: string) => (
                  <Tag color={value === 'reject' ? 'error' : value === 'pass' ? 'success' : 'warning'}>
                    {t(`logicRegulation.ruleAction.${value}`, { defaultValue: value })}
                  </Tag>
                ),
              },
              { title: t('logicRegulation.column.predicate'), dataIndex: 'predicate', key: 'predicate', width: 110 },
              {
                title: t('logicRegulation.column.ruleKinds'),
                key: 'ruleKinds',
                width: 150,
                render: (_: unknown, row: LogicFlatRule) =>
                  row.metadata?.ruleKinds?.length ? (
                    <Space size={4} wrap>
                      {row.metadata.ruleKinds.map((kind) => (
                        <Tag key={kind}>{kind}</Tag>
                      ))}
                    </Space>
                  ) : (
                    '-'
                  ),
              },
              {
                title: t('logicRegulation.column.extractionQuality'),
                key: 'extractionQuality',
                width: 150,
                render: (_: unknown, row: LogicFlatRule) => {
                  const meta = row.metadata;
                  if (!meta || (meta.extractionConfidence === null && !meta.reviewFlags.length)) return '-';
                  return (
                    <Space size={4} wrap>
                      {meta.extractionConfidence !== null ? (
                        <Typography.Text>{meta.extractionConfidence.toFixed(2)}</Typography.Text>
                      ) : null}
                      {meta.reviewFlags.map((flag) => (
                        <Tag key={flag} color="warning">{flag}</Tag>
                      ))}
                    </Space>
                  );
                },
              },
              { title: t('logicRegulation.column.regulation'), dataIndex: 'regulationName', key: 'regulationName', width: 180 },
              {
                title: t('logicRegulation.column.published'),
                dataIndex: 'published',
                key: 'published',
                width: 100,
                render: (value: boolean) => (
                  <Tag color={value ? 'green' : 'default'}>
                    {value
                      ? t('logicRegulation.status.published', { defaultValue: 'published' })
                      : t('logicRegulation.status.draft', { defaultValue: 'draft' })}
                  </Tag>
                ),
              },
              { title: t('logicRegulation.column.samples'), dataIndex: 'samples', key: 'samples', width: 90 },
              {
                title: t('logicRegulation.column.actions'),
                key: 'actions',
                width: 150,
                render: (_: unknown, row: LogicFlatRule) => {
                  const disabled = !canWrite || row.regulationStatus !== 'draft';
                  return (
                    <Space size={4}>
                      <Button size="small" disabled={disabled} onClick={() => void openEditRuleFromFlat(row)}>
                        {t('logicRegulation.editRule')}
                      </Button>
                      <Popconfirm
                        title={t('logicRegulation.deleteRuleConfirm', { rule: row.ruleId })}
                        okText={t('common.ok')}
                        cancelText={t('common.cancel')}
                        onConfirm={() => void handleDeleteRule(row.regulationId, { id: row.ruleId })}
                      >
                        <Button size="small" danger disabled={disabled}>
                          {t('logicRegulation.deleteRule')}
                        </Button>
                      </Popconfirm>
                    </Space>
                  );
                },
              },
            ]}
          />
        </div>
      ) : null}

      <RulesDrawer
        open={rulesOpen}
        onClose={() => setRulesOpen(false)}
        rules={rules}
        loading={rulesLoading}
        ruleAction={ruleAction}
        onRuleActionChange={(value) => {
          setRuleAction(value);
          void loadRules(value);
        }}
        onRefresh={() => void loadRules(ruleAction)}
      />
      <ImportRegulationModal
        open={importOpen}
        loading={importing}
        name={importName}
        scope={importScope}
        yaml={importYaml}
        onNameChange={setImportName}
        onScopeChange={setImportScope}
        onYamlChange={setImportYaml}
        onCancel={() => setImportOpen(false)}
        onOk={() => void handleImport()}
      />
      <ExtractRegulationDrawer
        open={extractOpen}
        onClose={() => setExtractOpen(false)}
        scope={extractScope}
        text={extractText}
        uploading={uploading}
        extracting={extracting}
        result={extractResult}
        onScopeChange={setExtractScope}
        onTextChange={setExtractText}
        onUpload={(file) => void handleUploadAndExtract(file)}
        onExtract={() => void handleExtract()}
      />
      <RegulationWizardModal
        open={wizardOpen}
        step={wizardStep}
        busy={wizardBusy}
        preview={wizardPreview}
        job={wizardJob}
        onClose={() => setWizardOpen(false)}
        onPick={(file) => void handleWizardPick(file)}
        onRetry={() => void handleWizardRetry()}
        onConfirm={() => void handleWizardConfirm()}
        onBackReset={() => {
          setWizardStep(0);
          setWizardPreview(null);
          setWizardFile(null);
        }}
        onBackToStep0={() => setWizardStep(0)}
      />

      <Modal
        open={createRuleOpen}
        onCancel={() => { if (!createRuleBusy) setCreateRuleOpen(false); }}
        title={t('logicRegulation.createRuleTitle')}
        onOk={() => void submitCreateRule()}
        okText={t('common.ok')}
        cancelText={t('common.cancel')}
        confirmLoading={createRuleBusy}
        width={560}
      >
        <Space direction="vertical" style={{ width: '100%' }} size={12}>
          <Alert type="info" showIcon message={t('logicRegulation.createRuleHint')} />
          <Space>
            <Typography.Text style={{ width: 96, display: 'inline-block' }}>
              {t('logicRegulation.createRuleRegulation')}
            </Typography.Text>
            <Select
              style={{ width: 320 }}
              value={createRuleRegulationId || undefined}
              onChange={(value) => setCreateRuleRegulationId(value as string)}
              options={items.filter((item) => item.status === 'draft').map((item) => ({ value: item.id, label: item.name }))}
            />
          </Space>
          <Space>
            <Typography.Text style={{ width: 96, display: 'inline-block' }}>
              {t('logicRegulation.column.ruleId')}
            </Typography.Text>
            <Input
              style={{ width: 320 }}
              value={createRuleId}
              onChange={(event) => setCreateRuleId(event.target.value)}
              placeholder="RULE-1"
            />
          </Space>
          <Space>
            <Typography.Text style={{ width: 96, display: 'inline-block' }}>
              {t('logicRegulation.column.title')}
            </Typography.Text>
            <Input
              style={{ width: 320 }}
              value={createRuleTitle}
              onChange={(event) => setCreateRuleTitle(event.target.value)}
            />
          </Space>
          <Space>
            <Typography.Text style={{ width: 96, display: 'inline-block' }}>
              {t('logicRegulation.ruleFieldAction')}
            </Typography.Text>
            <Select
              style={{ width: 180 }}
              value={createRuleAction}
              onChange={(value) => setCreateRuleAction(value as string)}
              options={['pass', 'reject', 'manual_review'].map((value) => ({
                value,
                label: t(`logicRegulation.ruleAction.${value}`),
              }))}
            />
          </Space>
          <Space>
            <Typography.Text style={{ width: 96, display: 'inline-block' }}>
              {t('logicRegulation.ruleFieldMissingFact')}
            </Typography.Text>
            <Select
              style={{ width: 180 }}
              value={createRuleMissing}
              onChange={(value) => setCreateRuleMissing(value as string)}
              options={['manual_review', 'pass', 'fail'].map((value) => ({
                value,
                label: t(`logicRegulation.ruleMissingFact.${value}`, { defaultValue: value }),
              }))}
            />
          </Space>
          <Space>
            <Typography.Text style={{ width: 96, display: 'inline-block' }}>
              {t('logicRegulation.column.predicate')}
            </Typography.Text>
            <Select
              style={{ width: 180 }}
              value={createRulePredicate}
              onChange={(value) => setCreateRulePredicate(value as string)}
              options={['exists', 'missing', 'equals', 'not_equals', 'contains', 'gt', 'gte', 'lt', 'lte', 'boolean'].map((value) => ({ value, label: value }))}
            />
          </Space>
          <Space>
            <Typography.Text style={{ width: 96, display: 'inline-block' }}>
              {t('logicRegulation.createRuleFact')}
            </Typography.Text>
            <Input
              style={{ width: 320 }}
              value={createRuleFact}
              onChange={(event) => setCreateRuleFact(event.target.value)}
              placeholder="entity.Organization.legal_name"
            />
          </Space>
          {createRulePredicate !== 'exists' && createRulePredicate !== 'missing' ? (
            <Space>
              <Typography.Text style={{ width: 96, display: 'inline-block' }}>
                {t('logicRegulation.createRuleLiteral')}
              </Typography.Text>
              <Input
                style={{ width: 320 }}
                value={createRuleLiteral}
                onChange={(event) => setCreateRuleLiteral(event.target.value)}
                placeholder="true / 0 / 文本"
              />
            </Space>
          ) : null}
          <Space>
            <Typography.Text style={{ width: 96, display: 'inline-block' }}>
              {t('logicRegulation.ruleFieldMinimumConfidence')}
            </Typography.Text>
            <InputNumber
              min={0}
              max={1}
              step={0.1}
              value={createRuleMinConfidence}
              onChange={(value) => setCreateRuleMinConfidence(typeof value === 'number' ? value : 0)}
            />
          </Space>
        </Space>
      </Modal>

      <Modal
        open={editRule !== null}
        onCancel={() => setEditRule(null)}
        title={editRule ? t('logicRegulation.editRuleTitle', { rule: editRule.id }) : ''}
        onOk={() => void saveEditRule()}
        okText={t('common.ok')}
        cancelText={t('common.cancel')}
        confirmLoading={editBusy}
        width={520}
      >
        <Space direction="vertical" style={{ width: '100%' }} size={12}>
          <Alert
            type="info"
            showIcon
            message={t('logicRegulation.editRuleHint')}
          />
          <Descriptions size="small" column={1} bordered>
            <Descriptions.Item label={t('logicRegulation.column.title')}>
              {editRule?.title ?? '-'}
            </Descriptions.Item>
            <Descriptions.Item label={t('logicRegulation.column.predicate')}>
              {editRule?.predicate ?? '-'}
            </Descriptions.Item>
          </Descriptions>
          <Alert type="warning" showIcon message={t('logicRegulation.rulePolicyHint')} />
          <Space>
            <Typography.Text style={{ width: 96, display: 'inline-block' }}>
              {t('logicRegulation.ruleFieldAction')}
            </Typography.Text>
            <Select
              style={{ width: 180 }}
              value={editAction}
              onChange={(value) => setEditAction(value as string)}
              options={['pass', 'reject', 'manual_review'].map((value) => ({
                value,
                label: t(`logicRegulation.ruleAction.${value}`),
              }))}
            />
          </Space>
          <Space>
            <Typography.Text style={{ width: 96, display: 'inline-block' }}>
              {t('logicRegulation.ruleFieldMissingFact')}
            </Typography.Text>
            <Select
              style={{ width: 180 }}
              value={editMissing}
              onChange={(value) => setEditMissing(value as string)}
              options={['manual_review', 'pass', 'fail'].map((value) => ({
                value,
                label: t(`logicRegulation.ruleMissingFact.${value}`),
              }))}
            />
          </Space>
          <Space>
            <Typography.Text style={{ width: 96, display: 'inline-block' }}>
              {t('logicRegulation.ruleFieldMinimumConfidence')}
            </Typography.Text>
            <InputNumber
              min={0}
              max={1}
              step={0.05}
              style={{ width: 180 }}
              value={editMinConfidence}
              onChange={(value) => setEditMinConfidence(typeof value === 'number' ? value : 0)}
            />
            <Typography.Text type="secondary">
              {t('logicRegulation.ruleFieldMinimumConfidenceHint')}
            </Typography.Text>
          </Space>
          <Space>
            <Typography.Text style={{ width: 96, display: 'inline-block' }}>
              {t('logicRegulation.ruleFieldEnabled')}
            </Typography.Text>
            <Switch checked={editEnabled} onChange={(value) => setEditEnabled(value)} />
          </Space>
        </Space>
      </Modal>

      <Drawer
        open={manualOpen}
        onClose={() => setManualOpen(false)}
        title={t('logicRegulation.manualTitle', { count: manualPending.length })}
        width={860}
      >
        {manualBusy && !manualPending.length ? <Spin /> : null}
        {!manualBusy && !manualPending.length ? (
          <Alert type="success" showIcon message={t('logicRegulation.manualEmpty')} />
        ) : null}
        <Space direction="vertical" style={{ width: '100%' }} size={16}>
          {manualPending.map((item) => (
            <Card key={item.ruleId} size="small">
              <Space direction="vertical" style={{ width: '100%' }} size={8}>
                <Space wrap>
                  <Typography.Text strong>{item.ruleId}</Typography.Text>
                  <Tag>{item.predicate}</Tag>
                  <Tag color="orange">
                    {t('logicRegulation.manualMissing')}:{' '}
                    {item.missing
                      .map((code) =>
                        code === 'sample'
                          ? t('logicRegulation.manualMissingSample')
                          : code,
                      )
                      .join(' / ')}
                  </Tag>
                </Space>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {item.title}
                </Typography.Text>
                <Alert type="warning" showIcon message={item.reason} />
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {t('logicRegulation.manualHowto')}
                </Typography.Text>
                <Table
                  size="small"
                  pagination={false}
                  rowKey={(row) => item.ruleId + row.path}
                  dataSource={manualDraft[item.ruleId]?.facts ?? []}
                  columns={[
                    {
                      title: t('logicRegulation.manualFact'),
                      dataIndex: 'path',
                      key: 'path',
                      width: 320,
                      render: (_: unknown, row: { path: string; value: string }, index: number) => (
                        <Input
                          value={row.path}
                          placeholder="label.nutrition.energy_kj"
                          onChange={(event) => {
                            const next = event.target.value.trim();
                            setManualDraft((prev) => {
                              const current = prev[item.ruleId];
                              if (!current) return prev;
                              const facts = current.facts.map((fact, i) =>
                                i === index ? { ...fact, path: next } : fact,
                              );
                              return { ...prev, [item.ruleId]: { ...current, facts } };
                            });
                          }}
                        />
                      ),
                    },
                    {
                      title: t('logicRegulation.manualValue'),
                      key: 'value',
                      render: (_: unknown, row: { path: string; value: string }, index: number) => (
                        <Input
                          value={row.value}
                          onChange={(event) => {
                            const next = event.target.value;
                            setManualDraft((prev) => {
                              const current = prev[item.ruleId];
                              if (!current) return prev;
                              const facts = current.facts.map((fact, i) =>
                                i === index ? { ...fact, value: next } : fact,
                              );
                              return { ...prev, [item.ruleId]: { ...current, facts } };
                            });
                          }}
                        />
                      ),
                    },
                  ]}
                />
                <Space>
                  <Button
                    size="small"
                    onClick={() =>
                      setManualDraft((prev) => {
                        const current = prev[item.ruleId];
                        if (!current) return prev;
                        return {
                          ...prev,
                          [item.ruleId]: {
                            ...current,
                            facts: [...current.facts, { path: '', value: '' }],
                          },
                        };
                      })
                    }
                  >
                    {t('logicRegulation.manualAddFact')}
                  </Button>
                  <Typography.Text>{t('logicRegulation.manualExpected')}</Typography.Text>
                  <Select
                    style={{ width: 160 }}
                    value={manualDraft[item.ruleId]?.expected ?? 'fail'}
                    onChange={(value) => {
                      setManualDraft((prev) => ({
                        ...prev,
                        [item.ruleId]: { ...prev[item.ruleId], expected: value as string },
                      }));
                    }}
                    options={['pass', 'fail', 'manual_review', 'unknown'].map((value) => ({
                      value,
                      label: value,
                    }))}
                  />
                  <Button type="primary" loading={manualBusy} onClick={() => void saveManualSamples(item.ruleId)}>
                    {t('logicRegulation.manualSave')}
                  </Button>
                </Space>
              </Space>
            </Card>
          ))}
        </Space>
      </Drawer>

      <Modal
        open={gateOpen}
        onCancel={() => setGateOpen(false)}
        title={
          gateTarget
            ? t('logicRegulation.gateTitleFor', { name: gateTarget.name, count: gateIssues.length })
            : ''
        }
        footer={
          <Space>
            <Button onClick={() => setGateOpen(false)}>{t('common.cancel')}</Button>
            {/* 没有 samples_incomplete 时补样例按钮点了也没用，干脆不给（否则像"补了还报"） */}
            {gateSampleIssueCount > 0 ? (
              <Button type="primary" loading={gateBusy} onClick={() => void handleGateFixSamples()}>
                {t('logicRegulation.gateFixSamples')}
                {`（${gateSampleIssueCount}）`}
              </Button>
            ) : null}
          </Space>
        }
        width={720}
      >
        <Space direction="vertical" style={{ width: '100%' }} size={12}>
          <Alert type="warning" showIcon message={t('logicRegulation.gateHint')} />
          {gateOtherIssueCount > 0 ? (
            <Alert
              type="info"
              showIcon
              message={t('logicRegulation.gateNonSampleHint', { count: gateOtherIssueCount })}
            />
          ) : null}
          <Table<GateIssue>
            size="small"
            rowKey={(row) => `${row.code}-${row.ruleId ?? row.message}`}
            pagination={{
              // 用 defaultPageSize 而不是 pageSize：受控的 pageSize 没有 onChange，
              // 选「每页 N 条」会被立刻打回原值 —— 下拉像点了没反应（真机反馈过）
              defaultPageSize: 8,
              pageSizeOptions: [8, 20, 50, 100],
              showSizeChanger: true,
              size: 'small',
            }}
            dataSource={gateIssues}
            columns={[
              {
                title: t('logicRegulation.column.ruleId'),
                dataIndex: 'ruleId',
                key: 'ruleId',
                width: 150,
                render: (value?: string) => value || '-',
              },
              {
                title: t('logicRegulation.gateIssue'),
                dataIndex: 'message',
                key: 'message',
                render: (value: string, row: GateIssue) => (
                  <Space size={6} wrap>
                    <Tag>{row.code}</Tag>
                    <Typography.Text>{value}</Typography.Text>
                  </Space>
                ),
              },
            ]}
          />
        </Space>
      </Modal>

      <Drawer
        open={contentOpen}
        onClose={() => setContentOpen(false)}
        title={t('logicRegulation.contentTitle')}
        width={720}
      >
        {content ? (
          <Space direction="vertical" style={{ width: '100%' }} size={12}>
            <Descriptions size="small" column={2} bordered>
              <Descriptions.Item label={t('logicRegulation.column.file')}>
                {content.fileName || '-'}
              </Descriptions.Item>
              <Descriptions.Item label={t('logicRegulation.contentSize')}>
                {Math.max(1, Math.round((content.fileSize ?? 0) / 1024))} KB
              </Descriptions.Item>
              <Descriptions.Item label={t('logicRegulation.contentMime')}>
                {content.mimeType || '-'}
              </Descriptions.Item>
              <Descriptions.Item label={t('logicRegulation.contentHash')}>
                <Typography.Text code>{(content.contentHash || '').slice(0, 16) || '-'}</Typography.Text>
              </Descriptions.Item>
              <Descriptions.Item label={t('logicRegulation.contentChars')}>
                {content.charCount}
              </Descriptions.Item>
              <Descriptions.Item label={t('logicRegulation.contentTruncatedLabel')}>
                {content.truncated ? t('logicRegulation.contentTruncated') : '-'}
              </Descriptions.Item>
            </Descriptions>
            <pre style={{ whiteSpace: 'pre-wrap', maxHeight: 480, overflow: 'auto', background: '#fafafa', padding: 12 }}>
              {content.text || t('logicRegulation.noContent')}
            </pre>
          </Space>
        ) : (
          <Spin />
        )}
      </Drawer>

      <Drawer
        open={detailRulesOpen}
        onClose={() => setDetailRulesOpen(false)}
        title={detailRegulation ? t('logicRegulation.rulesOf', { name: detailRegulation.name }) : ''}
        width={960}
      >
        <Space style={{ marginBottom: 12 }} wrap>
          <Input
            allowClear
            style={{ width: 260 }}
            placeholder={t('logicRegulation.ruleSearchPlaceholder')}
            value={detailRuleKeyword}
            onChange={(event) => setDetailRuleKeyword(event.target.value)}
          />
          <Select
            allowClear
            style={{ width: 160 }}
            placeholder={t('logicRegulation.column.action')}
            value={detailRuleAction || undefined}
            onChange={(value) => setDetailRuleAction((value as string) || '')}
            options={['pass', 'reject', 'manual_review'].map((value) => ({
              value,
              label: t(`logicRegulation.ruleAction.${value}`),
            }))}
          />
          <Typography.Text type="secondary">
            {t('logicRegulation.ruleSearchCount', {
              matched: filteredDetailRules.length,
              total: detailRules.length,
            })}
          </Typography.Text>
        </Space>
        <Table<LogicRuleDetail>
          size="small"
          rowKey="id"
          dataSource={filteredDetailRules}
          locale={{ emptyText: t('logicRegulation.ruleSearchEmpty') }}
          pagination={{ defaultPageSize: 20, pageSizeOptions: [20, 50, 100], showSizeChanger: true }}
          columns={[
            { title: t('logicRegulation.column.ruleId'), dataIndex: 'id', key: 'id', width: 130 },
            { title: t('logicRegulation.column.title'), dataIndex: 'title', key: 'title' },
            {
              title: t('logicRegulation.column.action'),
              dataIndex: 'action',
              key: 'action',
              width: 130,
              render: (value: string) => (
                <Tag color={value === 'reject' ? 'error' : value === 'pass' ? 'success' : 'warning'}>
                  {t(`logicRegulation.ruleAction.${value}`, { defaultValue: value })}
                </Tag>
              ),
            },
            { title: t('logicRegulation.column.predicate'), dataIndex: 'predicate', key: 'predicate', width: 110 },
            {
              title: t('logicRegulation.column.ruleKinds'),
              key: 'ruleKinds',
              width: 150,
              render: (_: unknown, row: LogicRuleDetail) =>
                row.metadata.ruleKinds.length ? (
                  <Space size={4} wrap>
                    {row.metadata.ruleKinds.map((kind) => (
                      <Tag key={kind}>{kind}</Tag>
                    ))}
                  </Space>
                ) : (
                  '-'
                ),
            },
            {
              title: t('logicRegulation.column.extractionQuality'),
              key: 'extractionQuality',
              width: 120,
              render: (_: unknown, row: LogicRuleDetail) => {
                const meta = row.metadata;
                if (!meta.extractionConfidence && !meta.reviewFlags.length) return '-';
                return (
                  <Space size={4} wrap>
                    {meta.extractionConfidence !== null ? (
                      <Typography.Text>{meta.extractionConfidence.toFixed(2)}</Typography.Text>
                    ) : null}
                    {meta.reviewFlags.map((flag) => (
                      <Tag key={flag} color="warning">
                        {flag}
                      </Tag>
                    ))}
                  </Space>
                );
              },
            },
            {
              title: t('logicRegulation.column.samples'),
              key: 'samples',
              width: 90,
              render: (_: unknown, row: LogicRuleDetail) => row.samples.length,
            },
            {
              title: t('logicRegulation.column.actions'),
              key: 'actions',
              width: 150,
              render: (_: unknown, row: LogicRuleDetail) => {
                const disabled = !canWrite || detailRegulation?.status !== 'draft';
                return (
                  <Space size={4}>
                    <Button size="small" disabled={disabled} onClick={() => openEditRule(row, detailRegulation?.id)}>
                      {t('logicRegulation.editRule')}
                    </Button>
                    <Popconfirm
                      title={t('logicRegulation.deleteRuleConfirm', { rule: row.id })}
                      okText={t('common.ok')}
                      cancelText={t('common.cancel')}
                      onConfirm={() => void handleDeleteRule(detailRegulation?.id || '', row)}
                    >
                      <Button size="small" danger disabled={disabled}>
                        {t('logicRegulation.deleteRule')}
                      </Button>
                    </Popconfirm>
                  </Space>
                );
              },
            },
          ]}
        />
      </Drawer>

      <LogicRuleDetailDrawer
        open={ruleDetailOpen}
        onClose={() => setRuleDetailOpen(false)}
        rule={ruleDetail}
        regulationName={ruleDetailReg?.name ?? (selectedRegulationId ? (items.find((item) => item.id === selectedRegulationId)?.name ?? '') : '')}
        regulationStatus={ruleDetailReg?.status ?? (selectedRegulationId ? (items.find((item) => item.id === selectedRegulationId)?.status ?? '') : '')}
      />
    </div>
  );
}
