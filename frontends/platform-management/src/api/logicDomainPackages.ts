import apiClient from './request';

/** Platform-level review package: scope and constants (facts come from the KB ontology). */
export interface LogicDomainPackage {
  id: string;
  scope: string;
  /** 领域显示名称（scope 是标识，name 只用于展示；空则回落 scope） */
  name: string;
  packageVersion: number;
  contentHash: string;
  enabled: boolean;
  createdAt?: string | null;
}

export interface LogicDomainPackageDetail extends LogicDomainPackage {
  constants: Record<string, unknown>;
  baseline: LogicProfileBaselineEntry[];
  templateDomainId: string;
}

type Raw = Record<string, unknown>;
const asArray = <T,>(value: unknown): T[] => (Array.isArray(value) ? (value as T[]) : []);
const str = (value: unknown, fallback = ''): string => (typeof value === 'string' ? value : fallback);
const num = (value: unknown, fallback = 0): number => (typeof value === 'number' ? value : fallback);

function mapPackage(raw: Raw | undefined): LogicDomainPackage {
  const data = raw ?? {};
  return {
    id: str(data.id),
    scope: str(data.scope),
    name: str(data.name) || str(data.scope),
    packageVersion: num(data.package_version, 1),
    contentHash: str(data.content_hash),
    enabled: data.enabled !== false,
    createdAt: (data.created_at as string | null) ?? null,
  };
}

export async function listLogicDomainPackages(
  options?: { includeDisabled?: boolean },
): Promise<LogicDomainPackage[]> {
  const data = await apiClient.post<Raw[]>('/logic-engine/list_logic_domain_packages', {
    ...(options?.includeDisabled ? { include_disabled: true } : {}),
  });
  return asArray<Raw>(data).map(mapPackage);
}

export async function createLogicDomainPackage(params: {
  scope: string;
  name?: string;
  constants: Record<string, unknown>;
}): Promise<LogicDomainPackage> {
  const data = await apiClient.post<Raw>('/logic-engine/create_logic_domain_package', {
    scope: params.scope,
    name: params.name || undefined,
    constants: params.constants,
  });
  return mapPackage(data);
}

export async function getLogicDomainPackage(packageId: string): Promise<LogicDomainPackageDetail> {
  const data = await apiClient.post<Raw>('/logic-engine/get_logic_domain_package', {
    package_id: packageId,
  });
  const raw = (data ?? {}) as Raw;
  return {
    ...mapPackage(raw),
    constants: (raw.constants as Record<string, unknown>) ?? {},
    templateDomainId: str(raw.template_domain_id),
    baseline: asArray<Raw>(raw.baseline).map((item) => ({
      id: str(item.id),
      name: str(item.name),
      folder: str(item.folder),
      rulesHash: str(item.rules_hash),
      yamlText: str(item.yaml_text),
    })),
  };
}

export async function importLogicDomainPackage(
  yamlText: string,
  params?: { scope?: string; name?: string },
): Promise<LogicDomainPackage & { autoBumped: boolean }> {
  const data = await apiClient.post<Raw & { auto_bumped?: boolean }>(
    '/logic-engine/import_logic_domain_package',
    {
      yaml_text: yamlText,
      // YAML 里没写 scope/name 时用这两个补（YAML 里写了以 YAML 为准）
      scope: params?.scope || undefined,
      name: params?.name || undefined,
    },
  );
  return { ...mapPackage(data), autoBumped: data?.auto_bumped === true };
}

export async function saveLogicDomainPackageVersion(params: {
  packageId: string;
  constants: Record<string, unknown>;
  scope?: string;
  name?: string;
}): Promise<LogicDomainPackage> {
  const data = await apiClient.post<Raw>('/logic-engine/save_logic_domain_package_version', {
    package_id: params.packageId,
    constants: params.constants,
    scope: params.scope,
    name: params.name || undefined,
  });
  return mapPackage(data);
}

export async function setLogicDomainPackageEnabled(
  packageId: string,
  enabled: boolean,
): Promise<LogicDomainPackage> {
  const data = await apiClient.post<Raw>('/logic-engine/set_logic_domain_package_enabled', {
    package_id: packageId,
    enabled,
  });
  return mapPackage(data);
}

export async function listLogicDomainPackageVersions(scope: string): Promise<LogicDomainPackage[]> {
  const data = await apiClient.post<Raw[]>('/logic-engine/list_logic_domain_package_versions', { scope });
  return asArray<Raw>(data).map(mapPackage);
}

export async function deleteLogicDomainPackage(packageId: string): Promise<boolean> {
  const data = await apiClient.post<{ deleted?: boolean }>('/logic-engine/delete_logic_domain_package', {
    package_id: packageId,
  });
  return data?.deleted === true;
}

/** 审查方案（领域包的改名）：只带 scope + 判定常量，可选关联本体模板。 */
export async function listLogicReviewProfiles(
  options?: { includeDisabled?: boolean },
): Promise<LogicDomainPackage[]> {
  const data = await apiClient.post<Raw[]>('/logic-engine/list_logic_review_profiles', {
    ...(options?.includeDisabled ? { include_disabled: true } : {}),
  });
  return asArray<Raw>(data).map(mapPackage);
}

/** 本体模板候选（平台级）：审查方案可关联其中一个，也可以不关联。 */
export async function listOntologyTemplateDomains(): Promise<{ id: string; name: string }[]> {
  const data = await apiClient.get<{ items: { id: string; name: string }[] }>('/ecosystem/templates/domains', {
    params: { offset: 0, limit: 100 },
  });
  return (data?.items ?? []).map((item) => ({ id: item.id, name: item.name }));
}

/** 方案的基线规则包（定义的一部分）：知识库绑定时拷成草稿规制。 */
export interface LogicProfileBaselineEntry {
  id: string;
  name: string;
  folder: string;
  rulesHash: string;
  yamlText?: string;
}

export async function listLogicReviewProfileRegulations(
  profileId: string,
): Promise<LogicProfileBaselineEntry[]> {
  const data = await apiClient.post<Raw[]>('/logic-engine/list_logic_review_profile_regulations', {
    profile_id: profileId,
  });
  return asArray<Raw>(data).map((item) => ({
    id: str(item.id),
    name: str(item.name),
    folder: str(item.folder),
    rulesHash: str(item.rules_hash),
    yamlText: str(item.yaml_text),
  }));
}

export async function addLogicReviewProfileRegulation(params: {
  profileId: string;
  name: string;
  yamlText: string;
  folder?: string;
}): Promise<void> {
  await apiClient.post('/logic-engine/add_logic_review_profile_regulation', {
    profile_id: params.profileId,
    name: params.name,
    yaml_text: params.yamlText,
    folder: params.folder ?? '',
  });
}

export async function deleteLogicReviewProfileRegulation(entryId: string): Promise<void> {
  await apiClient.post('/logic-engine/delete_logic_review_profile_regulation', {
    entry_id: entryId,
  });
}

/** 关联/取消关联本体模板（只记引用，不复制本体内容）。 */
export async function setLogicReviewProfileTemplate(params: {
  profileId: string;
  templateDomainId?: string;
  templateScenarioId?: string;
}): Promise<void> {
  await apiClient.post('/logic-engine/set_logic_review_profile_template', {
    profile_id: params.profileId,
    template_domain_id: params.templateDomainId ?? '',
    template_scenario_id: params.templateScenarioId ?? '',
  });
}
