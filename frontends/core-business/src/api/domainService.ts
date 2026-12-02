import { request, getData } from './request';
import type {
  DomainServiceItem,
  DomainServiceListResult,
  DomainServiceFormData,
} from '../types/domainService';

/** 获取领域服务列表 */
export async function listServices(space_id?: string, offset = 0, limit = 100): Promise<DomainServiceListResult> {
  const params: Record<string, string | number> = { offset, limit };
  if (space_id) params.space_id = space_id;
  return getData<DomainServiceListResult>(request.get('/knowledge-base/services', { params }));
}

/** 创建领域服务 */
export async function createService(data: DomainServiceFormData): Promise<DomainServiceItem> {
  return getData<DomainServiceItem>(request.post('/knowledge-base/services', data));
}

/** 获取领域服务详情 */
export async function getService(serviceId: string): Promise<DomainServiceItem> {
  return getData<DomainServiceItem>(request.get(`/knowledge-base/services/${serviceId}`));
}

/** 更新领域服务 */
export async function updateService(
  serviceId: string,
  data: Partial<DomainServiceFormData>,
): Promise<DomainServiceItem> {
  return getData<DomainServiceItem>(request.patch(`/knowledge-base/services/${serviceId}`, data));
}

/** 删除领域服务 */
export async function deleteService(serviceId: string): Promise<boolean> {
  await getData(request.delete(`/knowledge-base/services/${serviceId}`));
  return true;
}
