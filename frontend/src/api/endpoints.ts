import { api } from './client';
import type {
  ApproveOut, GiftBrief, GiftRequestDetail, LoginOut, MeOut, Product, Proposal, RequestList, RequestStatus, UserOut,
} from './types';

const enc = encodeURIComponent;

export const Auth = {
  login: (username: string, password: string) =>
    api<LoginOut>('/v1/auth/login', { method: 'POST', json: { username, password }, auth: false }),
  signup: (username: string, password: string, company: string) =>
    api<UserOut>('/v1/auth/signup', { method: 'POST', json: { username, password, company }, auth: false }),
  me: () => api<MeOut>('/v1/auth/me'),
  logout: () => api<{ status: string }>('/v1/auth/logout', { method: 'POST' }),
};

export const Requests = {
  list: (q: { status?: RequestStatus; limit?: number; offset?: number } = {}) => {
    const p = new URLSearchParams();
    if (q.status) p.set('status', q.status);
    p.set('limit', String(q.limit ?? 20));
    p.set('offset', String(q.offset ?? 0));
    return api<RequestList>(`/v1/requests?${p}`);
  },
  create: (brief: GiftBrief) => api<GiftRequestDetail>('/v1/requests', { method: 'POST', json: brief }),
  get: (id: string) => api<GiftRequestDetail>(`/v1/requests/${enc(id)}`),
  proposals: (id: string) => api<Proposal[]>(`/v1/requests/${enc(id)}/proposals`),
  message: (id: string, text: string) =>
    api<GiftRequestDetail>(`/v1/requests/${enc(id)}/messages`, { method: 'POST', json: { text } }),
  swap: (id: string, proposalId: string, remove: string, add: string) =>
    api<Proposal>(`/v1/requests/${enc(id)}/proposals/${enc(proposalId)}/swap`, { method: 'POST', json: { remove, add } }),
  approve: (id: string, proposalId: string) =>
    api<ApproveOut>(`/v1/requests/${enc(id)}/approve`, { method: 'POST', json: { proposal_id: proposalId } }),
  cancel: (id: string) => api<GiftRequestDetail>(`/v1/requests/${enc(id)}/cancel`, { method: 'POST' }),
};

export const Catalogue = {
  products: () => api<Product[]>('/v1/products'),
};
