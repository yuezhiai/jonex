import type { WikiCompositionItem, WikiCompositionPlan, WikiContentComposition } from '@/types/domainKnowledge';

export type Draft = WikiContentComposition & { plan: WikiCompositionPlan };
export const splitLabels = (text: string) => text.split(/[\n、,，;；]+/).map(s => s.trim()).filter(Boolean);

export function asDraft(saved?: WikiContentComposition | null): Draft {
  return {
    directory: saved?.directory || 'auto', articles: saved?.articles || 'auto',
    reader: saved?.reader || '', columns: saved?.columns || [],
    plan: {
      field: '', secondary: 'none', secondary_field: '', object_field: '', cross_source: false,
      layout: 'auto', sections: [], multiple: true, rules: {}, pins: {}, ...saved?.plan,
    },
  };
}

export function changeColumns(draft: Draft, columns: string[], rename?: [string, string]): Draft {
  const update = (key: string) => rename && rename[0] === key ? rename[1] : key;
  const rules = Object.fromEntries(Object.entries(draft.plan.rules)
    .map(([name, rule]) => [update(name), rule] as const).filter(([name]) => columns.includes(name)));
  const pins = Object.fromEntries(Object.entries(draft.plan.pins).map(([path, names]) =>
    [path, names.map(update).filter(name => columns.includes(name)).slice(0, draft.plan.multiple ? 12 : 1)] as const)
    .filter(([, names]) => names.length));
  return { ...draft, columns, plan: { ...draft.plan, rules, pins } };
}

export function normalizeDraft(draft: Draft): Draft {
  const { directory, articles } = draft;
  const { plan, columns } = changeColumns(draft, directory === 'custom' ? draft.columns : []);
  return {
    directory, articles, columns, reader: draft.reader.trim(),
    plan: {
      ...plan, field: directory === 'field' ? plan.field.trim() : '',
      secondary_field: plan.secondary === 'field' ? plan.secondary_field.trim() : '',
      object_field: articles === 'object' ? plan.object_field.trim() : '',
      cross_source: articles === 'object' && plan.cross_source,
      sections: plan.layout === 'custom' ? plan.sections : [],
    },
  };
}

export function checkDraft({ columns, plan, directory, articles }: Draft) {
  const invalid = (values: string[], max: number) => !values.length || values.length > max
    || new Set(values).size !== values.length || values.some(v => !v.trim() || v.length > 40);
  if (directory === 'custom' && (invalid(columns, 12) || columns.includes('待归类'))) return 'columnRule';
  if ((directory === 'field' && !plan.field) || (plan.secondary === 'field' && !plan.secondary_field)
    || (articles === 'object' && !plan.object_field)) return 'fieldRequired';
  if (directory === plan.secondary && plan.field === plan.secondary_field) return 'sameAxis';
  if (plan.layout === 'custom' && invalid(plan.sections, 16)) return 'sectionRule';
  if (Object.values(plan.rules).some(rule => [rule.include, rule.exclude].some(
    values => values.length > 20 || values.some(v => v.length > 40)))) return 'invalidTerms';
  return '';
}

export function previewGroups(items: WikiCompositionItem[], columns: string[]) {
  const groups = new Map<string, Map<string, WikiCompositionItem[]>>();
  columns.forEach(name => groups.set(name, new Map()));
  for (const item of items) {
    for (const { primary, secondary } of item.routes) {
      const children = groups.get(primary) || new Map<string, WikiCompositionItem[]>();
      const members = children.get(secondary) || [];
      members.push(item);
      children.set(secondary, members);
      groups.set(primary, children);
    }
  }
  return groups;
}
