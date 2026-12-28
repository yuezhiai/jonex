import { Modal, message } from 'antd';
import type { TFunction } from 'i18next';
import type { ApiError } from '@jonex/shared-lib';
import { getErrorMessage } from '@jonex/shared-lib';
import type {
  ReasoningRule, RuleIssue, RuleSavePayload, StructuredConclusion, StructuredPremise,
  StructuredRule, ValidationResult,
} from '@/api/reasoningRules';

export interface DictObject {
  code: string;
  name?: string;
  parentCodes?: string[];
}

export interface DictRelation {
  code: string;
  name?: string;
  source_codes?: string[];
  target_codes?: string[];
  inverse_code?: string | null;
  enabled?: boolean;
}

export const RULE_TAB_KEY = 'domainKnowledge.reasoningRules.tab';
const IMPORT_ACTION_KEYS: Record<string, string> = {
  create: 'summary.create',
  update: 'summary.update',
  unchanged: 'summary.unchanged',
  reject: 'summary.reject',
  conflict: 'summary.conflict',
  failed: 'summary.failed',
};

export function validationLabel(result: ValidationResult, t: TFunction): string {
  return t(`${RULE_TAB_KEY}.validation.${result}`);
}

export function originLabel(origin: string, t: TFunction): string {
  return origin === 'platform' || origin === 'studio' || origin === 'imported'
    ? t(`${RULE_TAB_KEY}.origin.${origin}`)
    : (origin || '—');
}

export function importActionLabel(action: string, t: TFunction): string {
  const key = IMPORT_ACTION_KEYS[action];
  return key ? t(`${RULE_TAB_KEY}.${key}`) : action;
}

export function pickItems(res: any): any[] {
  if (Array.isArray(res)) return res;
  if (Array.isArray(res?.items)) return res.items;
  return [];
}

export function collectTreeObjects(res: any): any[] {
  const groups = Array.isArray(res?.groups) ? res.groups : Array.isArray(res) ? res : [];
  const out: any[] = [];
  groups.forEach((group: any) => {
    if (group?.kind === 'business_tree') {
      const walk = (nodes: any[], ancestors: string[] = []) => {
        (nodes || []).forEach((node) => {
          out.push({ ...node, parentCodes: ancestors });
          walk(node.children || [], [...ancestors, node.code]);
        });
      };
      walk(group.nodes || []);
    } else if (group?.kind === 'builtin_object' && group.object) {
      out.push(group.object);
    }
  });
  return out;
}

export function mergeObjects(treeNodes: any[], listItems: any[]): DictObject[] {
  const map = new Map<string, DictObject>();
  const merge = (raw: any) => {
    if (!raw?.code) return;
    const existing = map.get(raw.code);
    const parents = Array.isArray(raw.parentCodes) && raw.parentCodes.length
      ? raw.parentCodes
      : existing?.parentCodes;
    map.set(raw.code, {
      code: raw.code,
      name: raw.name || existing?.name || raw.code,
      parentCodes: parents,
    });
  };
  treeNodes.forEach(merge);
  listItems.forEach(merge);
  return Array.from(map.values());
}

export function downloadText(filename: string, text: string) {
  const blob = new Blob([text], { type: 'text/yaml;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

export function isForceError(err: any): boolean {
  return err?.bizCode === 1003 || err?.code === 1003;
}

export function showRuleIssuesError(title: string, err: any, t: TFunction) {
  const issues = ((err as ApiError)?.errorDetails?.issues || []) as RuleIssue[];
  if (issues.length > 0) {
    Modal.error({
      title,
      width: 560,
      content: (
        <ul style={{ margin: 0, paddingLeft: 18 }}>
          {issues.map((issue, index) => (
            <li key={`${issue.code}-${index}`}>
              <code>{issue.code}</code>（{issue.severity}）
              {issue.target?.field ? ` @ ${issue.target.field}` : ''}
              {issue.params?.reason ? ` — ${String(issue.params.reason)}` : ''}
            </li>
          ))}
        </ul>
      ),
    });
    return;
  }
  message.error(getErrorMessage(err, t(`${RULE_TAB_KEY}.error.saveFailed`)));
}

/** 后端变量可能带 `?`；单字母统一展示成 A/B/C/D，多字母保留原样 */
export function cleanVar(value?: string): string {
  return (value || '').replace(/^\?/, '');
}

export const VARIABLE_IDENTIFIER_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;

export function validateVariableName(
  value: string | undefined,
  label: string,
  t: TFunction,
): string | null {
  const name = cleanVar(value).trim();
  if (!name) return t(`${RULE_TAB_KEY}.variable.required`, { label });
  if (name.length > 64 || !VARIABLE_IDENTIFIER_RE.test(name)) {
    return t(`${RULE_TAB_KEY}.variable.invalid`, { label });
  }
  return null;
}

export function toApiVar(value?: string): string {
  const raw = (value || '').trim();
  if (!raw) return '';
  return raw.startsWith('?') ? raw : `?${raw}`;
}

export function deriveValidationResult(rule: Pick<ReasoningRule, 'validation_result' | 'issues'>): ValidationResult {
  if (rule.validation_result) return rule.validation_result;
  const issues = rule.issues || [];
  if (issues.some((issue) => issue.severity === 'Violation')) return 'error';
  if (issues.some((issue) => issue.severity === 'Warning')) return 'warning';
  return 'pass';
}

export function collectIssues(...groups: (RuleIssue[] | undefined)[]): RuleIssue[] {
  const seen = new Set<string>();
  const out: RuleIssue[] = [];
  groups.forEach((group) => {
    (group || []).forEach((issue) => {
      const key = `${issue.code}|${issue.severity}|${issue.target?.field || ''}|${issue.target?.id || ''}`;
      if (seen.has(key)) return;
      seen.add(key);
      out.push(issue);
    });
  });
  return out;
}

export function atomFromApi(atom: any): StructuredPremise {
  if (atom?.kind === 'relation' || atom?.kind === 'rel') {
    return {
      kind: 'relation',
      subject: cleanVar(atom.subject ?? atom.s),
      relation: atom.relation ?? atom.p ?? '',
      object: cleanVar(atom.object ?? atom.o),
    };
  }
  return {
    kind: 'type',
    subject: cleanVar(atom?.subject ?? atom?.s),
    type: atom?.type ?? atom?.cls ?? '',
  };
}

/** 规范化规则为结构化形态：优先 structured_rule，历史行由 AST 派生 */
export function normalizeStructured(rule: ReasoningRule): { premises: StructuredPremise[]; conclusion: StructuredConclusion } | null {
  const sr = rule.structured_rule;
  if (sr && Array.isArray(sr.premises) && sr.premises.length > 0 && sr.conclusion) {
    return {
      premises: sr.premises.map(atomFromApi),
      conclusion: atomFromApi(sr.conclusion),
    };
  }
  if (Array.isArray(rule.premises) && rule.premises.length > 0 && rule.conclusion) {
    return {
      premises: rule.premises.map(atomFromApi),
      conclusion: atomFromApi(rule.conclusion),
    };
  }
  return null;
}

export function structuredToApi(premises: StructuredPremise[], conclusion: StructuredConclusion): StructuredRule {
  const mapAtom = (atom: StructuredPremise): StructuredPremise => (
    atom.kind === 'relation'
      ? {
        kind: 'relation',
        subject: toApiVar(atom.subject),
        relation: atom.relation || '',
        object: toApiVar(atom.object),
      }
      : {
        kind: 'type',
        subject: toApiVar(atom.subject),
        type: atom.type || '',
      }
  );
  return {
    premises: premises.map(mapAtom),
    conclusion: mapAtom(conclusion),
  };
}

export function statementToDsl(atom: StructuredPremise): string {
  if (atom.kind === 'relation') {
    return `${toApiVar(atom.subject)} ${atom.relation || ''} ${toApiVar(atom.object)}`.trim();
  }
  return `${toApiVar(atom.subject)} 是 ${atom.type || ''}`.trim();
}

export function structuredToDsl(premises: StructuredPremise[], conclusion: StructuredConclusion): string {
  const premiseText = premises.map(statementToDsl).filter(Boolean).join(' AND ');
  const conclusionText = statementToDsl(conclusion);
  if (!premiseText && !conclusionText) return '';
  return `IF ${premiseText} THEN ${conclusionText}`.trim();
}

export function defaultPremises(): StructuredPremise[] {
  return [{ kind: 'relation', subject: '', relation: '', object: '' }];
}

export function defaultConclusion(): StructuredConclusion {
  return { kind: 'relation', subject: '', relation: '', object: '' };
}

interface DslToken {
  kind: 'VAR' | 'NAME' | 'KW' | 'EOF';
  value: string;
}

/** 将 DSL v1 文本直接解析为结构化配置（不依赖校验接口） */
export function parseDslToStructured(text: string): {
  premises: StructuredPremise[];
  conclusion: StructuredConclusion;
} | null {
  const tokens: DslToken[] = [];
  let i = 0;
  while (i < text.length) {
    const ch = text[i];
    if (/\s/.test(ch)) {
      i += 1;
      continue;
    }
    if (ch === '?') {
      i += 1;
      const match = /^[A-Za-z_][A-Za-z0-9_]*/.exec(text.slice(i));
      if (!match) return null;
      tokens.push({ kind: 'VAR', value: match[0] });
      i += match[0].length;
      continue;
    }
    if (ch === '"') {
      i += 1;
      let value = '';
      let closed = false;
      while (i < text.length) {
        if (text[i] === '\\' && i + 1 < text.length) {
          value += text[i + 1];
          i += 2;
          continue;
        }
        if (text[i] === '"') {
          i += 1;
          closed = true;
          break;
        }
        value += text[i];
        i += 1;
      }
      if (!closed) return null;
      tokens.push({ kind: 'NAME', value });
      continue;
    }
    let start = i;
    while (i < text.length && !/\s/.test(text[i]) && text[i] !== '?' && text[i] !== '"') i += 1;
    if (i === start) return null;
    const word = text.slice(start, i);
    if (word === 'IF' || word === 'AND' || word === 'THEN') {
      tokens.push({ kind: 'KW', value: word });
    } else {
      tokens.push({ kind: 'NAME', value: word });
    }
  }
  tokens.push({ kind: 'EOF', value: '' });
  let pos = 0;
  const peek = () => tokens[pos];
  const take = () => tokens[pos++];
  const isKw = (value: string) => peek().kind === 'KW' && peek().value === value;
  const isTypeIs = () => peek().kind === 'NAME' && peek().value === '是';
  const takeVar = () => {
    const token = peek();
    if (token.kind !== 'VAR' && token.kind !== 'NAME') return null;
    take();
    return cleanVar(token.value);
  };
  const takeName = () => {
    const token = peek();
    if (token.kind !== 'NAME') return null;
    take();
    return token.value;
  };
  const parseAtom = (): StructuredPremise | null => {
    const subject = takeVar();
    if (!subject) return null;
    if (isTypeIs()) {
      take();
      const cls = takeName();
      if (!cls) return null;
      return { kind: 'type', subject, type: cls };
    }
    const relation = takeName();
    if (!relation) return null;
    const object = takeVar();
    if (!object) return null;
    return { kind: 'relation', subject, relation, object };
  };
  if (!isKw('IF')) return null;
  take();
  const premises: StructuredPremise[] = [];
  const first = parseAtom();
  if (!first) return null;
  premises.push(first);
  while (isKw('AND')) {
    take();
    const atom = parseAtom();
    if (!atom || premises.length >= 4) return null;
    premises.push(atom);
  }
  if (!isKw('THEN')) return null;
  take();
  const conclusion = parseAtom();
  if (!conclusion || peek().kind !== 'EOF') return null;
  return { premises, conclusion };
}
